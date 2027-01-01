"""Offline only. Use python -m tools.qualification.plan [--shadow BASE HEAD REVIEW PROPOSAL].

Use complete immutable roots and independently authenticated review JSON outside
them. PROPOSAL is a separate JSON array of test IDs. Never dispatch from this
report. The full reference remains mandatory even with complete evidence.
"""
import json
from pathlib import Path
import sys
import time


def _load():
    if __package__:
        from . import combinations, impact, qualification
    else:
        import combinations
        import impact
        import qualification
    for module in (combinations, impact, qualification):
        if Path(module.__file__).resolve().parent != Path(__file__).resolve().parent:
            raise ImportError("untrusted planner dependency")
    return combinations, impact, qualification


def _array(value):
    if type(value) is not list:
        raise ValueError("expected array")
    return tuple(value)


def _record(kind, data, **converters):
    if type(data) is not dict or data.keys() != kind.__dataclass_fields__.keys():
        raise ValueError(f"incorrect {kind.__name__} fields")
    return kind(**{key: converters.get(key, lambda item: item)(value)
                   for key, value in data.items()})


def _many(convert):
    return lambda items: tuple(convert(item) for item in _array(items))


def _proof(q, data, proposed):
    """Keep the reviewed scope in each proof independent of the current scope."""
    def scope(row):
        return _record(q.Scope, row, required=_array, broad=_array, providers=_array,
                       witnesses=_many(_array))

    def stream(row):
        return _record(q.Stream, row, collection=_array, phases=_many(_array))

    def run(row):
        return _record(q.Run, row, streams=_many(stream), mirrors=_many(stream), outcomes=_array)

    def review(row):
        return _record(q.Review, row, scope=scope, workers=_array, attempts=_many(run))

    scopes = _many(scope)(data["scopes"])
    decision = q.decide(_array(data["full"]), scopes, _array(proposed),
                        _many(review)(data["reviews"]), now=int(time.time()),
                        prior_misses=_array(data["prior_misses"]), bounded=data["bounded"])
    return decision, {item.name: item for item in scopes}


def _join(base, head, reviewed, proposed, modules):
    combinations, impact, q = modules
    if reviewed.keys() != {"impact", "expected", "matrices", "full", "scopes",
                           "reviews", "bounded", "prior_misses", "additions"}:
        raise ValueError("incomplete or unexpected review")
    before, after = impact.inventory(base), impact.inventory(head)
    change = reviewed["impact"]
    impact.strings(reviewed["additions"])
    result = impact.compare(before, after, change, reviewed["additions"])
    if not result["consistent"]:
        raise ValueError(result["reasons"])
    expected = impact.strings(reviewed["expected"])
    if not expected or expected != set(result["expected"]):
        raise ValueError("independent impact obligations differ")

    matrices = {name: combinations.plan(root) for name, root in (("base", base), ("candidate", head))}
    fingerprints = {name: impact.digest(value) for name, value in matrices.items()}
    if fingerprints != reviewed["matrices"]:
        raise ValueError("feature combinations differ from review")

    decision, scopes = _proof(q, reviewed, proposed)
    report = dict(impact=result, matrices=fingerprints, combinations=matrices,
                  retained=sorted(decision.retained), suspended=sorted(decision.suspended),
                  missing=sorted(decision.missing), reasons=list(decision.reasons),
                  consistent=decision.consistent, shadow=["full"])
    unmapped = expected - scopes.keys() - {"full"}
    if unmapped:
        report["consistent"] = False
        report["reasons"].append(f"missing scope for {sorted(unmapped)}")
    if not report["consistent"]:
        return report
    # Match labels to the independently supplied full collection. Never narrow
    # an affected submodule, a consumer suite or a cross-cutting safeguard.
    affected = {node for name in expected - {"full"} for node in scopes[name].broad}
    if "full" in expected:
        affected.update(reviewed["full"])
    omitted = affected - set(proposed)
    if omitted:
        report.update(consistent=False, missing=sorted(omitted))
        report["reasons"].append("proposal omits impacted coverage")
        return report
    if decision.suspended or "full" in expected or fingerprints["base"] != fingerprints["candidate"]:
        report["reasons"].append("suspension, full event or changed feature matrix")
    else:
        report["shadow"] = [node for node in reviewed["full"] if node in decision.required]
    return report


def plan(argv):
    report = dict(mandatory=["full"], shadow=["full"], consistent=True, mode="default")
    if not argv:
        return report
    report.update(mode="shadow", consistent=False)
    try:
        if len(argv) != 5 or argv[0] != "--shadow":
            raise ValueError("expected --shadow BASE HEAD REVIEW PROPOSAL")
        modules = _load()
        _, impact, _ = modules
        base, head, review, proposal = (Path(item).resolve(strict=True) for item in argv[1:])
        if not base.is_dir() or not head.is_dir() or base.samefile(head):
            raise ValueError("provide two distinct source roots")
        if review.samefile(proposal) or any(path.is_relative_to(root)
                                           for path in (review, proposal) for root in (base, head)):
            raise ValueError("provide separate external review and proposal")

        def read(path):
            return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=impact.surfaces.unique)

        report.update(_join(base, head, read(review), read(proposal), modules))
    except Exception as error:
        # Dependency, scanner and evidence failures must still yield a full plan.
        report["reasons"] = [f"{type(error).__name__}: {error}"]
    return report


if __name__ == "__main__":
    outcome = plan(sys.argv[1:])
    print(json.dumps(outcome, sort_keys=True, allow_nan=False))
    sys.exit(int(not outcome["consistent"]))
