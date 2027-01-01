"""Shadow qualification only. Never changes collection or grants publication.

The caller supplies an independently frozen full roster, per-scope obligations,
and authenticated review records, separately from the selector. Use one identity
per platform and invocation context. Keep every original attempt until a new
independent review resolves the incident. Missing inputs confer no eligibility.
"""
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter


BEHAVIORS = frozenset({  # Required proof categories for every scope.
    "success", "failure", "disabled", "compatibility", "isolation", "recovery",
})


@dataclass(frozen=True)
class Scope:
    """Independent expected facts. Broad includes every unqualified safeguard."""

    name: str  # Stable submodule or consumer guarantee.
    source: str  # Identity of relevant source inputs.
    dependencies: str  # Resolved dependency identity.
    environment: str  # Platform, configuration and runtime identity.
    definitions: str  # Test and fixture identity.
    required: tuple[str, ...]  # Mandatory IDs even after qualification.
    broad: tuple[str, ...]  # Ordered collection for proof and fallback.
    witnesses: tuple[tuple[str, str], ...]  # Behavior to real test ID.
    providers: tuple[str, ...] = ()  # Guarantees this scope relies on.


@dataclass(frozen=True)
class Stream:
    """One normalized observer stream. Serial uses a single main stream."""

    worker: str  # Worker or main identifier.
    collection: tuple[str, ...]  # Exact ordered local collection.
    phases: tuple[tuple[str, str, str, bool], ...]  # Node, phase, outcome and wasxfail presence.


@dataclass(frozen=True)
class Run:
    """One invocation, retaining reports before any merging or deduplication."""

    invocation: str  # Unique evidence key.
    exit_code: int  # External process result.
    complete: bool  # Verified footers, exits, collection and absence of stop flags.
    streams: tuple[Stream, ...]  # Local observer reports.
    mirrors: tuple[Stream, ...]  # Controller copies for distributed runs only.
    outcomes: tuple[str, ...]  # Original sw_outcomes lines including newlines.


@dataclass(frozen=True)
class Review:
    """Trusted review of these exact inputs, workers and all attempts."""

    scope: Scope  # Reviewed contract including test identities and provider edges.
    builder: str  # Author identity.
    reviewer: str  # Independent identity.
    approved: bool  # Includes interaction proofs and applicable mutation evidence.
    expires: int  # Exclusive UTC epoch deadline.
    workers: tuple[str, ...]  # Independent execution roster.
    attempts: tuple[Run, ...]  # First attempt and any diagnostic retries.


@dataclass(frozen=True)
class Decision:
    """Required is advisory. The original full path remains mandatory."""

    required: frozenset[str]  # Proposed IDs widened to meet obligations.
    retained: frozenset[str]  # Independently valid proof.
    suspended: frozenset[str]  # Guarantees requiring broad coverage.
    consistent: bool  # False on selection misses or unreliable mapping.
    missing: frozenset[str]  # Independent obligations absent from the proposal.
    reasons: tuple[str, ...]  # Stable diagnosis for the evidence register.


def _label(value):
    return type(value) is str and bool(value.strip()) and not any(c in value for c in "\r\n\t")


def _unique(values):
    return (type(values) is tuple and all(_label(v) for v in values)
            and len(set(values)) == len(values))


def _mapped(scope, full):
    """A missing behavior witness suspends proof, but broken boundaries need full coverage."""
    return (type(scope) is Scope and _label(scope.name) and _unique(scope.providers)
            and _unique(scope.required) and bool(scope.required) and _unique(scope.broad) and bool(scope.broad)
            and set(scope.required) <= set(scope.broad) <= full)


def _witnessed(scope):
    if not all(_label(v) for v in (scope.source, scope.dependencies, scope.environment, scope.definitions)):
        return False
    if type(scope.witnesses) is not tuple:
        return False
    seen = set()
    for pair in scope.witnesses:
        if type(pair) is not tuple or len(pair) != 2:
            return False
        behavior, node = pair
        if not _label(behavior) or not _label(node) or node not in scope.broad or pair in seen:
            return False
        seen.add(pair)
    return {kind for kind, _ in seen} == BEHAVIORS


def _clean_streams(run, expected, workers):
    """Count local events once. No skip, split ownership or incomplete phase qualifies."""
    if type(run.streams) is not tuple or type(run.mirrors) is not tuple:
        return False
    for streams in (run.streams, run.mirrors):
        if any(type(s) is not Stream or not _label(s.worker) for s in streams):
            return False
        for stream in streams:
            if type(stream.phases) is not tuple or any(
                    type(p) is not tuple or len(p) != 4 or p[3] is not False for p in stream.phases):
                return False
    local = {s.worker: s for s in run.streams}
    if len(local) != len(run.streams) or set(local) != set(workers):
        return False
    if workers == ("main",):
        if run.mirrors:
            return False
    elif ("main" in workers or len(run.mirrors) != len(local)
          or {s.worker: s for s in run.mirrors} != local):
        return False
    reached = set()
    for stream in run.streams:
        if stream.collection != expected or len(stream.phases) % 3:
            return False
        for offset in range(0, len(stream.phases), 3):
            group = stream.phases[offset:offset + 3]
            node = group[0][0]
            if not _label(node) or node in reached:
                return False
            if group != tuple((node, when, "passed", False) for when in ("setup", "call", "teardown")):
                return False
            reached.add(node)
    return reached == set(expected)


def _plugin_agrees(run, expected, workers):
    """Project the controller log onto each owner without ordering unrelated workers."""
    lines = run.outcomes
    if type(lines) is not tuple or any(type(line) is not str for line in lines):
        return False
    index = 0
    while index < len(lines) and lines[index].startswith("collected\t"):
        index += 1
    counts = list(lines[:index])
    if workers != ("main",) and "collected\t0\n" in counts:
        counts.remove("collected\t0\n")
    if counts != [f"collected\t{len(expected)}\n"] * len(workers):
        return False

    # _clean_streams already established single ownership and exact mirrors.
    owners = {}
    pending = {}
    for stream in run.mirrors or run.streams:
        projection = []
        for node, when, _, _marker in stream.phases:
            owners[node] = stream.worker
            kind = "passed" if when == "call" else "other"
            projection.append(f"{kind}\t{node}\n")
        pending[stream.worker] = iter(projection)
    for line in lines[index:]:
        node = line.removesuffix("\n").partition("\t")[2]
        if node not in owners or next(pending[owners[node]], None) != line:
            return False
    return all(next(events, None) is None for events in pending.values())


def _valid(review, scope, now):
    if (review.scope != scope or not _witnessed(scope) or review.approved is not True
            or not _label(review.builder) or not _label(review.reviewer)
            or review.builder.strip().casefold() == review.reviewer.strip().casefold()
            or type(review.expires) is not int or review.expires <= now
            or not _unique(review.workers) or not review.workers
            or type(review.attempts) is not tuple or not review.attempts):
        return False
    return all(type(run) is Run and run.complete is True and type(run.exit_code) is int
               and run.exit_code == 0 and _clean_streams(run, scope.broad, review.workers)
               and _plugin_agrees(run, scope.broad, review.workers)
               for run in review.attempts)


def decide(full, scopes, proposed, reviews, *, now, bounded, prior_misses=()):
    """Compare independent obligations to one proposal and unresolved earlier misses.

    Supply tuples, including an empty reviews tuple at cold start. Invalid full
    input stops the caller outright. Other mapping faults return the full path
    and a failing consistency verdict. Prior misses are affected scope names.
    """
    if not _unique(full) or not full:
        raise ValueError("Independent full reference required")
    reference = frozenset(full)
    names = frozenset(s.name for s in scopes if type(s) is Scope and _label(s.name)) if type(scopes) is tuple else frozenset()

    def unsafe(reason):
        return Decision(reference, frozenset(), names, False, frozenset(), (reason,))

    if (bounded is not True or not names or len(names) != len(scopes)
            or not all(_mapped(s, reference) and set(s.providers) <= names for s in scopes)
            or {node for s in scopes for node in s.broad} != reference
            or not _unique(prior_misses) or not set(prior_misses) <= names):
        return unsafe("unbounded or incomplete mapping")
    if not _unique(proposed) or not set(proposed) <= reference:
        return unsafe("ambiguous or unknown proposal")
    if type(now) is not int or now < 0 or type(reviews) is not tuple:
        return unsafe("invalid clock or evidence")
    contracts = {s.name: s for s in scopes}
    try:
        order = tuple(TopologicalSorter({s.name: s.providers for s in scopes}).static_order())
    except CycleError:
        return unsafe("cyclic mapping")
    indexed = {}
    invocations = set()
    for review in reviews:
        if (type(review) is not Review or type(review.scope) is not Scope
                or not _label(review.scope.name) or review.scope.name not in names
                or review.scope.name in indexed or type(review.attempts) is not tuple):
            return unsafe("ambiguous evidence")
        indexed[review.scope.name] = review
        for run in review.attempts:
            if type(run) is not Run or not _label(run.invocation) or run.invocation in invocations:
                return unsafe("ambiguous invocation")
            invocations.add(run.invocation)
    missing = frozenset(node for s in scopes for node in s.required) - set(proposed)
    suspended = set()
    widened = set(proposed)
    reasons = []
    for name in order:
        scope = contracts[name]
        if name in prior_misses or missing.intersection(scope.required):
            reason = "selection miss"
        elif suspended.intersection(scope.providers):
            reason = "suspended provider"
        elif name not in indexed or not _valid(indexed[name], scope, now):
            reason = "missing, stale or unsuccessful independent proof"
        else:
            continue
        reasons.append(f"{name}: {reason}")
        suspended.add(name)
        widened.update(scope.broad)
    consistent = not missing and not prior_misses
    return Decision(frozenset(widened) if consistent else reference, names - suspended,
                    frozenset(suspended), consistent, missing, tuple(reasons))
