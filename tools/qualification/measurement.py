"""Offline PRE-010 comparisons of independently reviewed foreground parents.

Input is a normalized, frozen register, never a list of jobs. Each request has
one immutable first disposition. Caller retains raw receipts, attempted work,
admission, exposure and incident evidence. No sampling or workflow actions.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from math import inf
from random import Random


SHARES = {  # Numerators over six, keyed by the original cells.csv class codes.
    "Inventory": {"O": 2, "C": 2, "D": 1, "B": 1},
    "Print": {"O": 2, "I": 2, "D": 1, "B": 1},
    "Sync": {"O": 3, "K": 3},
}
LIMITS = {  # Median and p95 seconds by pilot and original load intent.
    ("Inventory", "normal"): (300, 390), ("Inventory", "peak"): (330, 450),
    ("Print", "normal"): (165, 220), ("Print", "peak"): (200, 280),
    ("Sync", "normal"): (150, 215), ("Sync", "peak"): (200, 305),
}
ARMS = ("A", "B", "C", "D")  # Reference, selection, infrastructure, both.
SEED = 30122026  # Frozen joint block sequence.
DRAWS = 10_000  # Pointwise interval denominator.
CUTOFF = 14_400  # Seconds on one uninterrupted observer.


@dataclass(frozen=True)
class Request:
    request_id: str  # Unique foreground submission.
    paired_id: str  # Same independently needed parent across arms, blank if unmatched.
    arm: str  # Analysis arm, unrelated to project stage.
    pilot: str  # Frozen primary owner.
    primary: str  # Class assigned before intake.
    load: str  # Original load intent, retained even if contaminated.
    submission: datetime  # UTC submission mark.
    incidents: tuple[str, ...]  # Shared incident identifiers.
    match: str  # Reviewed parent, diff, environment, cache and demand identity.
    bundle: str  # Independently frozen required coverage and downstream work.
    owner: str  # Submitter.
    reviewer: str  # Independent reviewer.
    population: str  # Keep controlled and real cohorts distinct.


@dataclass(frozen=True)
class Result:
    request_id: str  # Link to exactly one request.
    journal: str  # Unique evidence reference including original receipts and attempts.
    outcome: str  # success, failure or incomplete.
    clock: str  # Common observer identity for submission and last confirmed mark.
    frequency: int  # Monotonic ticks per second.
    start: int  # Submission after atomic publication.
    end: int | None  # First actionable receipt, absent if incomplete.
    verified_load: bool  # Independently confirmed exposure through retirement.
    evidence: str  # Review index including failure details or non-delivery reason.
    coverage: str  # Verified bundle for successful delivery.
    admitted: bool  # Admission recorded.
    started: bool  # Execution began.
    last_wait: int | None = None  # Last confirmed waiting tick.
    bracket: tuple[int, int] | None = None  # Reviewed lower and upper elapsed ticks.
    end_clock: str = ""  # Endpoint observer, mandatory with an end tick.


def _text(value):
    return type(value) is str and bool(value) and value.strip() == value


def _tick(value):
    return type(value) is int and value >= 0


def bounds(result):
    """Return exact seconds. Never write a sensitivity value into the register."""
    if not (_text(result.clock) and _tick(result.start) and _tick(result.frequency) and result.frequency):
        raise ValueError("invalid submission clock")
    rate = result.frequency
    limit = rate * CUTOFF
    wait = result.start if result.last_wait is None else result.last_wait
    if not _tick(wait) or not result.start <= wait <= result.start + limit:
        raise ValueError("invalid waiting mark")
    if result.outcome == "incomplete":
        if result.end is not None or result.end_clock or result.bracket is not None:
            raise ValueError("unobserved endpoint must remain empty")
        return Fraction(wait - result.start, rate), inf
    if (result.outcome not in ("success", "failure") or result.end_clock != result.clock
            or not _tick(result.end) or not wait <= result.end <= result.start + limit):
        raise ValueError("incomplete, late or mixed clock")
    elapsed = result.end - result.start
    if result.bracket is None:
        return (Fraction(elapsed, rate),) * 2
    if type(result.bracket) is not tuple or len(result.bracket) != 2:
        raise ValueError("invalid bracket")
    low, high = result.bracket
    if not _tick(low) or not _tick(high) or not wait - result.start <= low <= elapsed <= high:
        raise ValueError("inconsistent timing bracket")
    return Fraction(low, rate), Fraction(high, rate)


def _check_request(row):
    if (not all(_text(v) for v in (row.request_id, row.match, row.bundle, row.owner,
                                   row.reviewer, row.population))
            or row.owner.casefold() == row.reviewer.casefold()
            or row.arm not in ARMS or (row.pilot, row.load) not in LIMITS
            or row.primary not in SHARES[row.pilot]
            or (row.paired_id != "" and not _text(row.paired_id))
            or type(row.incidents) is not tuple
            or not all(v == "" or _text(v) for v in row.incidents)
            or not isinstance(row.submission, datetime) or row.submission.utcoffset() != timezone.utc.utcoffset(None)):
        raise ValueError("invalid enrollment")


def validate(requests, results):
    """Join against intake. Require explicit incomplete records for every outage."""
    by_id = {}
    seen = set()
    for row in requests:
        _check_request(row)
        key = row.paired_id, row.arm
        if row.request_id in by_id or (row.paired_id and key in seen):
            raise ValueError("duplicate parent")
        by_id[row.request_id] = row
        seen.add(key)
    if not by_id:
        raise ValueError("empty intake")
    journals = set()
    joined = {}
    for result in results:
        row = by_id.get(result.request_id)
        if (row is None or result.request_id in joined or not _text(result.journal)
                or result.journal in journals or not _text(result.evidence)
                or any(type(v) is not bool for v in (result.verified_load, result.started, result.admitted))
                or (result.started and not result.admitted)
                or (result.outcome == "success" and (not result.started or result.coverage != row.bundle))):
            raise ValueError("duplicate, unknown or unsupported result")
        bounds(result)
        journals.add(result.journal)
        joined[row.request_id] = result
    if joined.keys() != by_id.keys():
        raise ValueError("missing disposition")
    return joined


def blocks(requests):
    """Global connected components in stable request-ID order, before filtering."""
    parent = {}
    links = {}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for row in requests:
        key = row.request_id
        if key in parent:
            raise ValueError("duplicate request")
        parent[key] = key
        tags = [("date", row.submission.date()), ("pair", row.paired_id)]
        tags.extend(("incident", name) for name in row.incidents)
        for tag in tags:
            if tag[1]:
                parent[root(key)] = root(links.setdefault(tag, key))
    groups = defaultdict(list)
    for key in sorted(parent):
        groups[root(key)].append(key)
    return tuple(sorted(tuple(group) for group in groups.values()))


def draws(size):
    """Replayable Python Random.randrange indices. Keep every draw including gaps."""
    if type(size) is not int or size < 1:
        raise ValueError("no blocks")
    rng = Random(SEED)
    for _ in range(DRAWS):
        yield tuple(rng.randrange(size) for _ in range(size))


def _quantiles(weighted):
    cumulative = Fraction()
    ordered = sorted(weighted)
    median = None
    for i, (value, weight) in enumerate(ordered):
        cumulative += weight
        if median is None and cumulative >= Fraction(1, 2):
            median = (value + ordered[i + 1][0]) / 2 if cumulative == Fraction(1, 2) else value
        if cumulative >= Fraction(19, 20):
            return median, value
    raise ValueError("incomplete mass")


def ranks(pilot, cells):
    """Class to observations in exact seconds. Missing strata have no point rank."""
    shares = SHARES[pilot]
    if set(cells) != set(shares) or not all(cells.values()):
        return None
    weighted = []
    for name, values in cells.items():
        weight = Fraction(shares[name], 6 * len(values))
        for value in values:
            if (type(value) not in (Fraction, int) and value != inf) or value < 0:
                raise ValueError("expected exact nonnegative seconds")
            weighted.append((Fraction(value) if value != inf else inf, weight))
    return _quantiles(weighted)


def _paired(rows, results):
    groups = defaultdict(list)
    for row in rows:
        if row.paired_id:
            groups[row.paired_id].append(row)
    matched = set()
    successful = set()
    for group in groups.values():
        signatures = {(r.pilot, r.primary, r.load, r.population, r.match, r.bundle) for r in group}
        if len(signatures) == 1 and {r.arm for r in group} == set(ARMS):
            matched.update(r.request_id for r in group)
            if all(results[r.request_id].outcome == "success" for r in group):
                successful.update(r.request_id for r in group)
    return matched, successful


def _sample(rows, pilot, multiplicity, endpoint):
    cells = {arm: defaultdict(list) for arm in ARMS}
    for row in rows:
        count = multiplicity[row.request_id]
        if count:
            cells[row.arm][row.primary].extend([endpoint[row.request_id]] * count)
    return {arm: ranks(pilot, data) for arm, data in cells.items()}


def _limits(sample):
    """Unfavorable treatment minus A, followed by D absolute values."""
    output = {}
    complete = all(sample.values())
    for arm in ARMS[1:]:
        for index, metric in enumerate(("median", "p95")):
            base, treatment = sample["A"], sample[arm]
            output[arm, metric] = (treatment[index] - base[index]
                                   if complete and base[index] != inf else inf)
            if arm == "D":
                output["absolute", metric] = treatment[index] if complete else inf
    return output


def _support(rows, pilot, membership):
    counts = Counter((r.arm, r.primary) for r in rows)
    weights = {arm: Counter() for arm in ARMS}
    for row in rows:
        block = membership[row.request_id]
        weights[row.arm][block] += Fraction(SHARES[pilot][row.primary], 6 * counts[row.arm, row.primary])
    return weights


def _tail_support(rows, membership, points, lower, upper, observed, low, high, pilot):
    """Only delivered parents witness tails. Check mixed endpoint choices too."""
    def contributors(values, estimates):
        return {arm: {membership[r.request_id] for r in rows if r.arm == arm
                      and r.request_id in points and estimates[arm]
                      and values[r.request_id] >= estimates[arm][1]} for arm in ARMS}

    tails = {"observed": contributors(points, observed),
             "lower": contributors(lower, low), "upper": contributors(upper, high)}
    single = {arm: set() for arm in ARMS}
    counts = Counter((r.arm, r.primary) for r in rows)
    for arm in ARMS:
        if not observed[arm]:
            continue
        cohort = [r for r in rows if r.arm == arm]
        # Maximize each block against the other blocks at their lower bounds.
        # Exactly 5% strictly above all other blocks leaves p95 outside that block.
        for block in {membership[r.request_id] for r in cohort}:
            outside = max((lower[r.request_id] for r in cohort
                           if membership[r.request_id] != block), default=-1)
            mass = sum(Fraction(SHARES[pilot][r.primary], 6 * counts[arm, r.primary])
                       for r in cohort if membership[r.request_id] == block
                       and upper[r.request_id] > outside)
            if mass > Fraction(1, 20):
                single[arm].add(block)
    return tails, single


def _contrasts(observed):
    """Treatment minus reference at matching ranks, separate from paired deltas."""
    seconds, percent = {}, {}
    for arm in ARMS[1:]:
        if observed["A"] and observed[arm]:
            for i, metric in enumerate(("median", "p95")):
                base = observed["A"][i]
                delta = observed[arm][i] - base
                seconds[arm, metric] = delta
                if base:
                    percent[arm, metric] = 100 * delta / base
    return seconds, percent


def compare(requests, results, pilot, load, population, *, subset="all", verified=False):
    """One prespecified cell mix. Call for all, successful and successful_pairs,
    under original intent and verified load. Never infer readiness from one view.
    """
    requests = tuple(requests)
    joined = validate(requests, results)
    groups = blocks(requests)
    membership = {key: index for index, group in enumerate(groups) for key in group}
    matched, successful = _paired(requests, joined)
    if type(verified) is not bool or not _text(population):
        raise ValueError("invalid view")
    if subset not in ("all", "successful", "successful_pairs") or (pilot, load) not in LIMITS:
        raise ValueError("unknown comparison")
    enrolled = [r for r in requests if (r.pilot, r.load, r.population) == (pilot, load, population)]
    contaminated = {r.paired_id for r in enrolled if not joined[r.request_id].verified_load}
    rows = [r for r in enrolled if (not verified or (joined[r.request_id].verified_load
            and (subset != "successful_pairs" or r.paired_id not in contaminated)))
            and (subset == "all" or joined[r.request_id].outcome == "success")
            and (subset != "successful_pairs" or r.request_id in successful)]
    lower = {}
    upper = {}
    for row in rows:
        lower[row.request_id], upper[row.request_id] = bounds(joined[row.request_id])
    adverse = {r.request_id: (lower if r.arm == "A" else upper)[r.request_id] for r in rows}
    once = Counter(membership.keys())
    low = _sample(rows, pilot, once, lower)
    high = _sample(rows, pilot, once, upper)
    points = {r.request_id: Fraction(joined[r.request_id].end - joined[r.request_id].start,
                                     joined[r.request_id].frequency)
              for r in rows if joined[r.request_id].end is not None}
    raw = defaultdict(list)
    by_pair = {}
    for row in rows:
        value = points.get(row.request_id)
        raw[row.arm, row.primary].append((row.request_id, value))
        if row.request_id in matched and value is not None:
            by_pair[row.paired_id, row.arm] = value
    differences = {(pair, arm): value - by_pair[pair, "A"]
                   for (pair, arm), value in by_pair.items() if arm != "A" and (pair, "A") in by_pair}
    observed = {arm: ranks(pilot, {code: [v for _, v in items]
                                   for (a, code), items in raw.items() if a == arm})
                if all(key in points for (a, _), items in raw.items() if a == arm for key, _ in items)
                else None for arm in ARMS}
    weights = _support(rows, pilot, membership)
    effective = {arm: 1 / sum(w*w for w in mass.values()) for arm, mass in weights.items()
                 if sum(mass.values()) == 1}
    tails, single = _tail_support(rows, membership, points, lower, upper, observed, low, high, pilot)
    observed_seconds, observed_percent = _contrasts(observed)

    def replicate(indices):
        freq = Counter(indices)
        mult = Counter({r.request_id: freq[membership[r.request_id]] for r in rows})
        return _limits(_sample(rows, pilot, mult, adverse))

    # The full connected register determines draws even for a small subset.
    baseline = replicate(range(len(groups)))
    leave_out = [replicate(j for j in range(len(groups)) if j != i) for i in range(len(groups))]
    intervals = {}
    indices = tuple(draws(len(groups)))
    estimates = defaultdict(list)
    cache = {}
    for draw in indices:
        keyset = tuple(sorted(draw)) if len(groups) <= 10 else None
        if keyset is None or keyset not in cache:
            cache[keyset] = replicate(draw)
        for key, value in cache[keyset].items():
            estimates[key].append(value)
    for key, values in estimates.items():
        values.sort()
        intervals[key] = values[249], values[9749]
    ceilings = dict(zip(("median", "p95"), LIMITS[pilot, load]))

    def meets(values):
        return all(v <= ceilings[metric] if arm == "absolute" else v < 0
                   for (arm, metric), v in values.items())

    # No single sensitivity view is a gate decision.
    supported = (all(len(ids) > 1 for view in tails.values() for ids in view.values())
                 and not any(single.values()) and meets(baseline)
                 and all(meets(v) for v in leave_out)
                 and meets({k: interval[1] for k, interval in intervals.items()})
                 and all(r.request_id in matched for r in enrolled)
                 and all(joined[r.request_id].verified_load for r in enrolled))
    denominators = defaultdict(Counter)
    for row in enrolled:
        item = joined[row.request_id]
        totals = denominators[row.arm, row.primary]
        totals.update(("submitted", item.outcome))
        totals["admitted"] += item.admitted
        totals["started"] += item.started
        totals["delivered"] += item.end is not None
        totals["unverified"] += not item.verified_load
    percentages = {(arm, metric): 100 * baseline[arm, metric] / low["A"][index]
                   for arm in ARMS[1:] for index, metric in enumerate(("median", "p95"))
                   if low["A"] and low["A"][index] not in (0, inf) and baseline[arm, metric] != inf}
    return dict(raw=dict(raw), observed=observed, differences=differences,
                lower=low, upper=high, adverse=baseline, intervals=intervals, blocks=groups,
                draws=indices, percent=percentages, denominators=dict(denominators), weights=weights,
                effective=effective, tail=tails["observed"], tails=tails, possible_single=single,
                observed_seconds=observed_seconds, observed_percent=observed_percent,
                adverse_percent=percentages,
                leave_out=leave_out, supported=supported,
                counts=Counter((r.arm, r.primary, joined[r.request_id].outcome) for r in rows),
                unmatched=tuple(r.request_id for r in enrolled if r.request_id not in matched))


def assess(requests, results, pilot, load, population, *, independent_clearance=False):
    """Require all sensitivity views, plus external review of calendar and anomaly risks."""
    requests, results = tuple(requests), tuple(results)
    views = {(subset, verified): compare(requests, results, pilot, load, population,
                                         subset=subset, verified=verified)
             for subset in ("all", "successful", "successful_pairs") for verified in (False, True)}
    passed = independent_clearance is True and all(view["supported"] for view in views.values())
    return ("supported" if passed else "unresolved"), views
