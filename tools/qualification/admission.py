"""Plan one admission snapshot without dispatching or mutating a queue.

1. Describe a new workflow with fixed host costs and successful predecessors.
2. Add a contention replay before changing its resource or priority rules.
"""

from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class Host:
    workers: int  # hard worker budget including running jobs
    runners: int  # simultaneous job slots, one per resident leg
    online: bool = True  # a lost host keeps its existing reservations


@dataclass(frozen=True)
class Request:
    name: str  # unique across pending, running and completed jobs
    queue: str  # owner of the soft worker entitlement
    demand: dict[str, int]  # immutable for this decision, workers per required host
    arrival: int  # original arrival in seconds on the scheduler clock
    duration: int  # estimated seconds, used only to rank young jobs
    needs: tuple[str, ...] = ()  # every predecessor must have succeeded
    sync: bool = False  # paired PC Sync requires both named legs


@dataclass(frozen=True)
class Decision:
    name: str  # stable input identity
    placement: dict[str, int]  # all required hosts or empty when deferred
    reason: str  # admission priority or the first blocking condition
    borrowed: dict[str, int]  # incremental workers above this queue's share


def _check_count(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("invalid resource count or time")


def _check_name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing identity")


def _check_limits(hosts, shares, limits):
    for name, host in hosts.items():
        _check_name(name)
        _check_count(host.workers)
        _check_count(host.runners)
        if type(host.online) is not bool:
            raise ValueError("unknown host status")
    totals = Counter()
    for queue, grants in shares.items():
        _check_name(queue)
        for name, count in grants.items():
            _check_count(count)
            totals[name] += count
            if name not in hosts or totals[name] > hosts[name].workers:
                raise ValueError("invalid host entitlement")
    for queue, limit in limits.items():
        _check_name(queue)
        _check_count(limit)


def _check_requests(requests, succeeded):
    seen = set()
    for name in succeeded:
        _check_name(name)
        seen.add(name)
    for job in requests:
        _check_name(job.name)
        _check_name(job.queue)
        if job.name in seen or not job.demand:
            raise ValueError("duplicate identity or empty placement")
        seen.add(job.name)
        _check_count(job.arrival)
        _check_count(job.duration, 1)
        paired = job.sync or job.queue == "pc-sync"
        if type(job.sync) is not bool or (paired and set(job.demand) != {
            "testbox-linux", "testbox-windows"
        }):
            raise ValueError("invalid Sync pair")
        for name, count in job.demand.items():
            _check_name(name)
            _check_count(count, 1)
        if not isinstance(job.needs, tuple) or job.name in job.needs:
            raise ValueError("invalid dependencies")
        for name in job.needs:
            _check_name(name)


class _Budget:
    """Keep soft queue shares separate from hard, non-preemptible allocations."""

    def __init__(self, hosts, shares, limits, running):
        self.hosts = hosts
        self.shares = shares
        self.limits = limits
        self.free = {name: host.workers for name, host in hosts.items()}
        self.slots = {name: host.runners for name, host in hosts.items()}
        self.usage = Counter()
        self.active = Counter()
        self.protected = set()
        self.released = {}
        for job in running:
            if not job.demand.keys() <= hosts.keys():
                raise ValueError("unknown reservation host")
            self.reserve(job)
        if any(value < 0 for value in (*self.free.values(), *self.slots.values())):
            raise ValueError("overbooked snapshot")

    def reserve(self, job):
        self.active[job.queue] += 1
        # Only the intersection is guaranteed when any one resident ends.
        if job.queue in self.limits:
            demand = Counter(job.demand)
            if job.queue in self.released:
                demand &= self.released[job.queue]
            self.released[job.queue] = demand
        for name, count in job.demand.items():
            self.free[name] -= count
            self.slots[name] -= 1
            self.usage[job.queue, name] += count

    def loans(self, job):
        result = {}
        for name, count in job.demand.items():
            grant = self.shares.get(job.queue, {}).get(name, 0)
            remaining = max(0, grant - self.usage[job.queue, name])
            if count > remaining:
                result[name] = count - remaining
        return result

    def blocker(self, job):
        for name, count in job.demand.items():
            host = self.hosts.get(name)
            if not host or not host.online:
                return f"unavailable: {name}"
            if count > host.workers or not host.runners:
                return f"exceeds capacity: {name}"
        if self.limits.get(job.queue) == 0:
            return "queue limit"
        return ""

    def protect(self, job):
        """Drain for the oldest blocked elder without charging its followers."""
        queue = job.queue
        credit = {}
        if queue in self.limits:
            if queue in self.protected:
                return
            self.protected.add(queue)
            if self.active[queue] >= self.limits[queue]:
                # A replacement cannot start before a slot turns over. Reuse
                # the workers and runner that every possible departure frees.
                credit = self.released[queue]
        for leg, workers in job.demand.items():
            extra = max(0, workers - credit.get(leg, 0))
            self.free[leg] = max(0, self.free[leg] - extra)
            if leg not in credit:
                self.slots[leg] = max(0, self.slots[leg] - 1)

    def consider(self, job, priority):
        blocked = self.blocker(job)
        if blocked:
            return Decision(job.name, {}, blocked, {})
        occupied = self.active[job.queue] + int(job.queue in self.protected)
        if job.queue in self.limits and occupied >= self.limits[job.queue]:
            blocked = "queue limit"
        for name, count in job.demand.items():
            if self.free[name] < count or not self.slots[name]:
                blocked = blocked or f"busy: {name}"
        if blocked:
            if priority == "aged":
                self.protect(job)
            return Decision(job.name, {}, blocked, {})
        borrowed = self.loans(job)
        self.reserve(job)
        return Decision(job.name, dict(job.demand), priority, borrowed)


def plan_admission(hosts, running, pending, succeeded, shares, *, now,
                   age_seconds, limits=None, preserve_order=False):
    """Return decisions in consideration order for a trusted point-in-time snapshot.

    Use original arrivals across snapshots. Only successful completion unlocks
    dependencies. Queue limits count concurrent requests, even for two-leg jobs.
    Unassigned workers form a common pool. Set preserve_order for input-order
    backfill without aging or share preference. No wall-clock wait is inferred.
    """
    _check_count(now)
    _check_count(age_seconds, 1)
    limits = {} if limits is None else limits
    running, pending = tuple(running), tuple(pending)
    if isinstance(succeeded, str) or type(preserve_order) is not bool:
        raise ValueError("invalid completion set or mode")
    succeeded = frozenset(succeeded)
    _check_limits(hosts, shares, limits)
    _check_requests(running + pending, succeeded)
    budget = _Budget(hosts, shares, limits, running)
    decisions, ready = [], []
    for job in pending:
        missing = [name for name in job.needs if name not in succeeded]
        if job.arrival > now:
            decisions.append(Decision(job.name, {}, "not arrived", {}))
        elif missing:
            decisions.append(Decision(job.name, {}, "needs: " + ", ".join(missing), {}))
        else:
            ready.append(job)
    if preserve_order:
        return decisions + [budget.consider(job, "input order") for job in ready]

    aged = [job for job in ready if now - job.arrival >= age_seconds]
    for job in sorted(aged, key=lambda item: (item.arrival, item.name)):
        decisions.append(budget.consider(job, "aged"))
    young = [job for job in ready if now - job.arrival < age_seconds]
    waiting = []
    for job in sorted(young, key=lambda item: (item.duration, item.arrival, item.name)):
        if budget.loans(job):
            waiting.append(job)
        else:
            decisions.append(budget.consider(job, "within share"))
    for job in waiting:
        decisions.append(budget.consider(job, "spare capacity"))
    return decisions
