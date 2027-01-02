"""Exercise offline placement and replay, without dispatching real jobs.

1. Model an arrival with fixed costs and its original timestamp.
2. Check the admitted set and every hard constraint across release events.
"""

from collections import Counter

import pytest

from tools.qualification.admission import Host, Request, plan_admission


LINUX = "testbox-linux"  # Linux leg in the recorded workflow matrix
WINDOWS = "testbox-windows"  # independent Windows runner pool


def make_job(name, workers=1, *, queue="short", arrival=0, duration=1, needs=()):
    return Request(name, queue, {LINUX: workers}, arrival, duration, needs)


def make_pair():
    return Request("sync", "integration", {LINUX: 2, WINDOWS: 2}, 0, 60, sync=True)


def decide(pending, *, running=(), succeeded=(), now=0, hosts=None, **options):
    if hosts is None:
        hosts = {LINUX: Host(4, 3), WINDOWS: Host(2, 1)}
    shares = options.pop("shares", {})
    return plan_admission(hosts, running, pending, succeeded, shares,
                          now=now, age_seconds=5, **options)


def placed(decisions):
    return [item.name for item in decisions if item.placement]


def test_isolated_and_preserved_order():
    long = make_job("full", 4, queue="qualification", duration=120)
    short = make_job("focused")
    assert placed(decide([long])) == ["full"]
    assert placed(decide([long, short], preserve_order=True)) == ["full"]
    assert placed(decide([long, short])) == ["focused"]
    assert placed(decide([make_job("focused", arrival=5), long], now=5)) == ["full"]


def test_share_before_borrower_and_no_preemption():
    grants = {"integration": {LINUX: 3}, "short": {LINUX: 1}}
    owner = make_job("owner", 3, queue="integration", duration=30)
    borrower = make_job("loan", 2)
    assert placed(decide([borrower, owner], shares=grants)) == ["owner"]
    loan, = decide([borrower], shares=grants)
    assert loan.borrowed == {LINUX: 1}
    loan.placement.clear()
    assert borrower.demand == {LINUX: 2}
    result, = decide([owner], running=[borrower], now=20, shares=grants)
    assert not result.placement and result.reason == "busy: testbox-linux"
    assert placed(decide([owner], now=21, shares=grants)) == ["owner"]


def test_running_workers_and_runner_slots_are_separate():
    active = [make_job(str(index)) for index in range(3)]
    assert not placed(decide([make_job("extra")], running=active))
    assert not placed(decide([make_job("extra")], running=[make_job("full", 4)]))
    decision, = decide([make_job("next", 2)], running=active[:1],
                       shares={"short": {LINUX: 2}})
    assert decision.borrowed == {LINUX: 1}


@pytest.mark.parametrize("queue", ["integration", "qualification"])
def test_sustained_short_arrivals_drain_for_oldest(queue):
    long = make_job("large", 4, queue=queue, duration=100)
    for tick in range(7):
        incoming = make_job(f"short-{tick}", arrival=tick)
        active = [make_job("resident", 2)] if tick < 6 else []
        decisions = decide([incoming, long], now=tick, running=active)
        expected = [incoming.name] if tick < 5 else ([] if tick == 5 else ["large"])
        assert placed(decisions) == expected


def test_sync_drains_both_legs_but_lends_surplus():
    busy = Request("occupied", "other", {WINDOWS: 1}, 0, 10)
    pair = make_pair()
    full = make_job("full", 4, arrival=5)
    half = make_job("half", 2, arrival=5)
    decisions = decide([full, pair, half], running=[busy], now=5)
    assert placed(decisions) == ["half"]
    assert not decisions[0].placement
    released = decide([pair, full], running=[half], now=6)
    assert released[0].placement == {LINUX: 2, WINDOWS: 2}
    assert placed(released) == ["sync"]


def test_aged_job_protects_queue_slot_while_waiting_for_capacity():
    resident = make_job("resident", 3, queue="other")
    later = Request("later", "integration", {WINDOWS: 1}, 6, 1)
    options = {"limits": {"integration": 1}, "now": 6}
    assert not placed(decide([make_pair(), later], running=[resident], **options))
    assert placed(decide([make_pair(), later], **options)) == ["sync"]


def test_saturated_queue_drains_host_for_aged_work():
    resident = Request("resident", "integration", {WINDOWS: 1}, 0, 10)
    long = make_job("long", 4, queue="integration")
    young = make_job("young", arrival=6)
    options = {"limits": {"integration": 1}, "now": 6}
    assert not placed(decide([long, young], running=[resident], **options))
    assert placed(decide([long, young], **options)) == ["long"]


@pytest.mark.parametrize("shares", [{}, {"integration": {LINUX: 1}, "short": {LINUX: 1}}])
def test_capped_followers_leave_all_reusable_capacity_free(shares):
    queue = [make_job(name, queue="integration") for name in "abcd"]
    short = [make_job(f"small-{i}", arrival=5) for i in range(3)]
    result = decide(queue + short, hosts={LINUX: Host(4, 4)}, now=5,
                    shares=shares, limits={"integration": 1})
    assert placed(result) == ["a", "small-0", "small-1", "small-2"]
    assert all(item.reason == "queue limit" and not item.borrowed for item in result[1:4])
    assert result[4].borrowed == ({} if shares else {LINUX: 1})
    assert [item.borrowed for item in result[5:]] == [{LINUX: 1}, {LINUX: 1}]


def test_larger_successor_drains_only_extra_workers_and_reuses_runner():
    resident = make_job("resident", 1, queue="integration", duration=7)
    elder = make_job("elder", 3, queue="integration")
    follower = make_job("follower", 4, queue="integration", arrival=1)
    small = make_job("small", arrival=6, duration=2)
    big = make_job("big", 2, arrival=6)
    options = {"limits": {"integration": 1}, "hosts": {LINUX: Host(4, 2)}}
    waiting = decide([elder, follower, small, big], running=[resident], now=6, **options)
    assert placed(waiting) == ["small"]
    assert placed(decide([elder, follower, big], running=[small], now=7,
                         succeeded=["resident"], **options)) == ["elder"]


def test_mixed_host_backlog_preserves_pair_and_lends_until_release():
    resident = Request("resident", "integration", {WINDOWS: 1}, 0, 9)
    pair = make_pair()
    backlog = [make_job(f"later-{i}", 4, queue="integration", arrival=1) for i in range(6)]
    options = {"limits": {"integration": 1}, "shares": {"short": {LINUX: 1}}}
    completed = set()
    extra = make_job("extra", queue="other", arrival=6, duration=2)
    for tick in range(6, 9):
        small = make_job(f"short-{tick}", 2, arrival=tick)
        result = decide([*backlog, pair, small, extra], now=tick, running=[resident],
                        succeeded=completed, **options)
        assert placed(result) == [small.name]
        assert result[0].name == "sync" and result[0].reason == "queue limit"
        assert [item.borrowed for item in result if item.borrowed] == [{LINUX: 1}]
        completed.add(small.name)
    completed.add(resident.name)
    released = decide([*backlog, pair, extra], now=9,
                      succeeded=completed, **options)
    assert placed(released) == ["sync"]
    assert released[0].placement == {LINUX: 2, WINDOWS: 2}
    assert released[0].borrowed == released[0].placement
    completed.add(pair.name)
    assert placed(decide([*backlog, extra], now=69, succeeded=completed, **options)) == ["later-0"]


@pytest.mark.parametrize("first", ["linux", "windows"])
def test_either_resident_can_release_first(first):
    hosts = {LINUX: Host(4, 3), WINDOWS: Host(3, 2)}
    residents = {"linux": make_job("linux", queue="integration", duration=9),
                 "windows": Request("windows", "integration", {WINDOWS: 1}, 0, 9)}
    options = {"hosts": hosts, "limits": {"integration": 2}}
    short = make_job("short", arrival=6, duration=5)
    extra = make_job("extra", arrival=6, duration=6)
    pair = make_pair()
    pending = [pair, short, extra, make_job("later", 4, queue="integration", arrival=1)]
    assert placed(decide(pending, now=6, running=residents.values(), **options)) == ["short"]
    del residents[first]
    result = decide([pair, extra], now=9, running=[*residents.values(), short],
                    succeeded=[first], **options)
    assert result[0].placement == pair.demand


@pytest.mark.parametrize("lost", [None, Host(2, 1, False), Host(1, 1), Host(2, 0)])
def test_impossible_pair_never_strands_linux(lost):
    hosts = {LINUX: Host(4, 1)}
    if lost is not None:
        hosts[WINDOWS] = lost
    result = decide([make_pair(), make_job("free", 4, arrival=8)], now=8, hosts=hosts)
    assert placed(result) == ["free"]
    assert WINDOWS in result[0].reason


def test_server_join_requires_all_successes_including_architecture():
    needs = ("server-shard", "server-audit", "other-suites", "architecture")
    join = make_job("test", needs=needs)
    for omitted in needs:
        complete = set(needs) - {omitted}
        result = decide([join, make_job(omitted)], succeeded=complete, now=10)
        assert placed(result) == [omitted]
        assert result[0].reason == f"needs: {omitted}"
    assert placed(decide([join], succeeded=needs)) == ["test"]


def test_cycles_unknowns_future_and_disabled_queues_do_not_claim_capacity():
    jobs = [make_job("left", needs=("right",)), make_job("right", needs=("left",)),
            make_job("missing", needs=("unknown",)), make_job("future", arrival=20),
            make_job("disabled", queue="closed"), make_job("ready", 4, arrival=10)]
    results = decide(jobs, now=10, limits={"closed": 0})
    assert len(results) == len(jobs)
    assert placed(results) == ["ready"]


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "1"])
def test_reject_invalid_demand(bad):
    with pytest.raises(ValueError):
        decide([make_job("bad", bad)])


@pytest.mark.parametrize("options", [
    {"running": [make_job("over", 5)]},
    {"running": [make_job("same")]},
    {"succeeded": ["same"]},
    {"shares": {"left": {LINUX: 3}, "right": {LINUX: 2}}},
    {"shares": {"unknown": {"absent": 1}}},
    {"limits": {"short": -1}},
    {"hosts": {LINUX: Host(4, -1)}},
])
def test_reject_inconsistent_snapshots(options):
    with pytest.raises(ValueError):
        decide([make_job("same")], **options)


def test_reject_single_sync_leg():
    with pytest.raises(ValueError):
        decide([make_job("partial", queue="pc-sync")])
    with pytest.raises(ValueError):
        decide([Request("bad", "integration", {LINUX: 2}, 0, 1, sync=True)])


# Recorded peak in creation order. Each tuple preserves job ID, family and
# observed run seconds. These durations are replay inputs, never speed claims.
BURST = (
    ("163065763982", "pc-sync", 567),
    ("163065764335", "pc-sync", 775),
    ("163065764388", "other-suites", 743),
    ("163065764441", "android", 308),
    ("163065764740", "server-audit", 712),
    ("163065764787", "server-audit", 558),
    ("163065764816", "server-audit", 547),
    ("163065764826", "server-shard", 668),
    ("163065764860", "server-audit", 513),
    ("163065764892", "server-shard", 559),
    ("163065764909", "server-audit", 589),
    ("163065764924", "server-audit", 468),
    ("163065764927", "server-audit", 663),
    ("163065764929", "server-audit", 520),
    ("163065764981", "server-audit", 447),
    ("163065765005", "server-audit", 445),
    ("163065765030", "server-audit", 451),
    ("163065765057", "server-shard", 522),
    ("163065765060", "server-shard", 483),
    ("163065765063", "server-shard", 415),
    ("163065765090", "server-shard", 516),
    ("163065765098", "server-shard", 483),
    ("163065765107", "server-audit", 595),
    ("163065765116", "server-shard", 419),
    ("163065765165", "server-shard", 548),
    ("163065765166", "server-shard", 446),
    ("163065765169", "server-shard", 670),
    ("163065765193", "server-shard", 602),
    ("163065765208", "server-shard", 636),
    ("163065765219", "server-shard", 540),
    ("163065765274", "server-shard", 498),
    ("163065765278", "server-shard", 682),
    ("163065767042", "server-shard", 504),
    ("163065767047", "server-shard", 408),
    ("163065767079", "server-shard", 484),
    ("163065767120", "server-shard", 375),
    ("163065767152", "server-shard", 481),
    ("163065767228", "server-shard", 486),
    ("163065767241", "server-shard", 438),
    ("163065767244", "server-shard", 578),
    ("163065767306", "server-shard", 422),
    ("163065767316", "server-shard", 454),
    ("163065768657", "server-shard", 467),
    ("163065768714", "server-shard", 537),
    ("163065768776", "server-shard", 540),
    ("163065768876", "server-shard", 534),
    ("163065768966", "server-shard", 421),
    ("163065769685", "server-shard", 440),
    ("163087555146", "test", 3),
)


def recorded_requests():
    # The two Sync legs hold their capacity until joint completion.
    pair = BURST[:2]
    jobs = [Request("+".join(row[0] for row in pair), "pc-sync",
                    {LINUX: 16, WINDOWS: 16}, 1, max(row[2] for row in pair), sync=True)]
    costs = {"server-shard": 4, "server-audit": 3, "other-suites": 8, "android": 24}
    for name, family, duration in BURST[2:-1]:
        jobs.append(make_job(name, costs[family], queue=family, arrival=1, duration=duration))
    # This older capture predates the separate architecture prerequisite.
    needs = tuple(job.name for job in jobs if job.queue not in ("pc-sync", "android"))
    name, family, duration = BURST[-1]
    jobs.append(make_job(name, queue=family, arrival=2965, duration=duration, needs=needs))
    return jobs


def check_capacity(hosts, limits, running):
    counts = Counter(job.queue for job, _ in running.values())
    for queue, cap in limits.items():
        assert counts[queue] <= cap
    for name, host in hosts.items():
        costs = [job.demand[name] for job, _ in running.values() if name in job.demand]
        assert len(costs) <= host.runners
        assert sum(costs) <= host.workers


def replay(preserve_order):
    hosts = {LINUX: Host(64, 16), WINDOWS: Host(64, 4)}
    limits = {"server-shard": 6, "server-audit": 6}
    pending = {job.name: job for job in recorded_requests()}
    running, succeeded, starts = {}, set(), {}
    now = 1
    while pending or running:
        active = [job for job, _ in running.values()]
        decisions = plan_admission(hosts, active, pending.values(), succeeded, {},
                                   now=now, age_seconds=300, limits=limits,
                                   preserve_order=preserve_order)
        assert Counter(item.name for item in decisions) == Counter(pending.keys())
        for item in decisions:
            assert item.reason
            if item.placement:
                job = pending.pop(item.name)
                assert item.placement == job.demand
                assert job.arrival <= now and set(job.needs) <= succeeded
                starts[item.name] = now
                running[item.name] = (job, now + job.duration)
        check_capacity(hosts, limits, running)
        events = [end for _, end in running.values()]
        events.extend(job.arrival for job in pending.values() if job.arrival > now)
        assert events, "no progress"
        now = min(events)
        for name, (_, end) in list(running.items()):
            if end == now:
                succeeded.add(name)
                del running[name]
    assert set(starts) == succeeded and len(succeeded) == 48
    return starts


def test_recorded_burst_comparison():
    original = replay(True)
    candidate = replay(False)
    assert next(iter(original)) == recorded_requests()[0].name
    assert next(iter(candidate)) == BURST[3][0]
    assert original.keys() == candidate.keys()
    assert original != candidate
    print("request,original_start_s,candidate_start_s")
    for name, start in original.items():
        print(f"{name},{start},{candidate[name]}")
