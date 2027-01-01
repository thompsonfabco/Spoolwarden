"""Offline advice for one failed group or nightly. No branch operations.

Use the reviewed complete dependency graph (consumer to providers), including
unchanged consumers. Preserve distinct findings even on an interrupted run.
Evidence references and branch-control assessments come from trusted review,
never from a successful retry. A decision cannot authorize a merge.
"""
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter


@dataclass(frozen=True)
class Failure:
    """One original event and its separately established diagnosis."""

    event: str  # Immutable reference to original evidence.
    kind: str = "unresolved"  # Product, infrastructure or unresolved.
    diagnosis: str = ""  # Independent supporting analysis.
    affected: tuple[str, ...] = ()  # Directly affected nodes before propagation.
    culprit: str = ""  # Conclusively isolated change, if known.
    confirmed_nightly: bool = False  # Regression against an accepted baseline.


@dataclass(frozen=True)
class Probe:
    """Bounded targeted diagnostic evidence against the original candidate."""

    receipt: str  # Unique attempt identity.
    event: str  # Original failure being investigated.
    revision: str  # Exact input revision.
    changes: tuple[str, ...]  # Subset under investigation.
    outcome: str  # Same failure, pass, different failure or incomplete.


@dataclass(frozen=True)
class Verification:
    """Independently checked new build, distinct from a diagnostic probe."""

    original: str  # Failed revision.
    revision: str  # Rebuilt or repaired revision.
    action: str  # Rebuild, reverse or forward repair.
    changes: tuple[str, ...]  # Exact survivor set or affected closure verified.
    events: tuple[str, ...]  # Original failures reconciled.
    receipt: str  # Evidence for complete required coverage.
    complete: bool  # Includes applicable platforms, interactions and safeguards.
    passed: bool  # No unresolved errors.
    independent: bool  # Separate reviewer verified revision, inputs and coverage.
    reversed_change: str = ""  # Exact change reversed on original, empty for other actions.


@dataclass(frozen=True)
class Advice:
    """Retain all inputs so a later disposition never replaces an earlier fault."""

    original: str  # Failed revision.
    failures: tuple[Failure, ...]  # Original evidence with individual diagnoses.
    probes: tuple[Probe, ...]  # All diagnostic attempts including green retries.
    verification: Verification | None  # New revision and verification if supplied.
    blocked: frozenset[str]  # Original nodes held from integration.
    survivors: frozenset[str]  # Independent subset requiring a new build.
    action: str  # Next action or verified disposition.
    remaining: int  # Diagnostic attempts still available.


def _text(value):
    return type(value) is str and bool(value) and value == value.strip()


def _ids(values):
    return (type(values) is tuple and bool(values) and all(_text(v) for v in values)
            and len(values) == len(set(values)))


def _bounded(graph, changes, failures):
    """Incomplete, cyclic or unknown dependencies cannot bound the affected set."""
    if type(graph) is not dict or not all(_text(name) for name in graph):
        return False
    if not set(changes) <= graph.keys():
        return False
    for providers in graph.values():
        if providers != () and (not _ids(providers) or not set(providers) <= graph.keys()):
            return False
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError:
        return False
    return all(_ids(f.affected) and set(f.affected) <= graph.keys()
               and (f.culprit == "" or (_text(f.culprit) and f.culprit in changes and f.culprit in f.affected))
               for f in failures)


def _closure(graph, failures):
    affected = {name for f in failures for name in f.affected}
    for node in TopologicalSorter(graph).static_order():
        if affected.intersection(graph[node]):
            affected.add(node)
    return frozenset(affected)


def _verified(record, revision, action, expected, events, used, target=""):
    return (type(record) is Verification and record.original == revision
            and _text(record.revision) and record.revision != revision
            and record.action == action and record.reversed_change == target
            and _ids(record.changes)
            and set(record.changes) == expected and _ids(record.events)
            and set(record.events) == set(events) and _text(record.receipt)
            and record.receipt not in used and record.complete is True
            and record.passed is True and record.independent is True)


def _diagnostics(probes, by_event, revision, changes, used):
    """Only a targeted reproduction supports isolation. Retain contrary findings."""
    isolated = set()
    for probe in probes:
        if (type(probe) is not Probe or not _text(probe.event) or probe.event not in by_event
                or not _text(probe.receipt) or probe.receipt in used or probe.revision != revision
                or not _ids(probe.changes) or not set(probe.changes) <= set(changes)
                or probe.outcome not in ("pass", "same_failure")):
            return None
        used.add(probe.receipt)
        culprit = by_event[probe.event].culprit
        if probe.outcome == "same_failure":
            if culprit and culprit not in probe.changes:
                return None
            if probe.changes == (culprit,):
                isolated.add(probe.event)
    return isolated


def decide(revision, changes, graph, failures, *, bounded, probes=(), budget=2,
           nightly=False, safe_to_reverse=False, branch_permits=False, verification=None):
    """Return advice only. Fix the diagnostic budget before observing the first result.

    Graph keys identify changes or affected components. A singleton reproduction
    assumes the accepted base and its already verified dependencies. Independent
    diagnosis must also rule out interaction faults before naming a culprit.
    """
    if not _text(revision) or not _ids(changes) or type(failures) is not tuple:
        raise ValueError("Need original revision, distinct changes and failure records")
    if type(probes) is not tuple or type(budget) is not int or budget < 0:
        raise ValueError("Need a fixed nonnegative retry budget and all probes")
    if not all(type(f) is Failure for f in failures) or not _ids(tuple(f.event for f in failures)):
        raise ValueError("Need distinct original events")
    group = frozenset(changes)
    events = {f.event: f for f in failures}
    used = set(events)

    def result(action, blocked=group, survivors=frozenset(), remaining=0):
        return Advice(revision, failures, probes, verification, blocked, survivors, action, remaining)

    if bounded is not True or not _bounded(graph, changes, failures):
        known = frozenset(name for name in graph if _text(name)) if type(graph) is dict else frozenset()
        return result("freeze_integration", group | known)
    affected = _closure(graph, failures)
    if len(probes) > budget:
        return result("hold_retry_limit", group | affected)
    isolated = _diagnostics(probes, events, revision, changes, used)
    if isolated is None:
        return result("hold_conflicting_evidence", group | affected)
    remaining = budget - len(probes)
    if any(f.kind not in ("product", "infrastructure") or not _text(f.diagnosis)
           or f.diagnosis in used for f in failures):
        return result("hold_unresolved", group | affected, remaining=remaining)
    used.update(f.diagnosis for f in failures)
    if any(f.kind == "infrastructure" for f in failures):
        return result("repair_infrastructure_and_reassess", group | affected, remaining=remaining)
    conclusive = all(f.culprit for f in failures)
    if nightly is True:
        reverse = (conclusive and len({f.culprit for f in failures}) == 1
                   and all(f.confirmed_nightly is True for f in failures)
                   and safe_to_reverse is True and branch_permits is True)
        action = "reverse" if reverse else "forward_repair"
        if verification is not None:
            target = failures[0].culprit if reverse else ""
            if not _verified(verification, revision, action, affected, events, used, target):
                return result("hold_unverified_recovery", affected)
            return result("verified_return_for_correction", affected)
        return result(action, affected)
    if nightly is not False or not conclusive or isolated != set(events):
        return result("hold_group", group | affected, remaining=remaining)
    survivors = group - affected
    if not survivors:
        return result("return_group_for_correction", affected)
    if verification is None:
        return result("rebuild_and_verify", group | affected, survivors)
    if not _verified(verification, revision, "rebuild", survivors, events, used):
        return result("hold_unverified_rebuild", group | affected, survivors)
    return result("verified_survivors_for_review", affected, survivors)
