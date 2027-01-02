"""Generate feature qualification inputs offline. Never activate or import plugins."""
import ast
from collections import defaultdict
from graphlib import TopologicalSorter
from hashlib import sha256
from itertools import combinations, product
import json
from pathlib import Path
import sys

# Trusted architecture helpers validate declarations without product imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "architecture"))
try:
    import hub
    import references
finally:
    sys.path.pop(0)

# Reassess mode semantics before using a different registry implementation.
REGISTRY = "69e0ba18588a9ce7506ee12e33e5ad09985ef5175afe87a0836d8d235a5aa878"
# The current setup presets have reviewed membership independent of discovery.
PRESETS = {
    "server": {"server", "printers", "presets", "backup"},
    "station": {"station"},
    "all-in-one": {"server", "printers", "presets", "backup", "station"},
}


def registry(root):
    """Read the pinned registry and verify every built-in descriptor against policy."""
    package = root / hub.ROOT
    with (package / "modules.py").open(encoding="utf-8") as stream:
        source = stream.read()
    if sha256(source.encode()).hexdigest() != REGISTRY:
        raise ValueError("recheck registry, presets and upgrade expectations")
    tree = ast.parse(source)
    order, = [ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
              and any(getattr(target, "id", "") == "_CANONICAL_ORDER" for target in node.targets)]
    opt_in, = [ast.literal_eval(node.value) for node in ast.walk(tree) if isinstance(node, ast.Assign)
               and any(getattr(target, "id", "") == "base_opt_in" for target in node.targets)]
    declarations = references.inventory(root / "tools" / "architecture" / "hub")["declarations"]
    policy, = [value for key, value in declarations.items() if Path(key).stem == "policy"]
    graph = {"server": ()}
    for path in sorted((package / "plugins").glob("*/plugin.py")):
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("redirected plugin")
        with path.open(encoding="utf-8") as stream:
            descriptor = ast.parse(stream.read())
        errors = []
        hub.descriptor(path.relative_to(root).as_posix(), descriptor, policy, errors)
        if errors:
            raise ValueError(errors)
        meta, = [node for node in ast.walk(descriptor) if isinstance(node, ast.Call)
                 and getattr(node.func, "id", "") == "ModuleMeta"]
        fields = {key.arg: ast.literal_eval(key.value) for key in meta.keywords
                  if key.arg in {"name", "depends", "opt_in"}}
        name = fields["name"]
        if name in graph or type(fields.get("opt_in", False)) is not bool:
            raise ValueError(f"invalid descriptor {name}")
        graph[name] = fields.get("depends", ())
        if fields.get("opt_in"):
            opt_in.add(name)
    expected = set(order) | {"environment_monitoring", "print_management"}
    if (set(graph) - {"server"} != set(policy["plugins"]) or graph.keys() != expected
            or graph.keys() - opt_in != PRESETS["all-in-one"]):
        raise ValueError("unreviewed registry or preset change")
    return {name: graph[name] for name in dict.fromkeys((*order, *graph))}


def prerequisites(graph):
    """Compute required ancestors for a graph of positive feature requirements."""
    if not isinstance(graph, dict) or not graph:
        raise ValueError("missing features")
    for name, deps in graph.items():
        if (not isinstance(name, str) or not name.isidentifier()
                or not isinstance(deps, (tuple, list))
                or any(not isinstance(dep, str) or dep not in graph for dep in deps)
                or len(deps) != len(set(deps))):
            raise ValueError(f"invalid feature dependencies for {name}")
    closure = {}
    for name in TopologicalSorter(graph).static_order():
        closure[name] = {name}.union(*(closure[dep] for dep in graph[name]))
    return closure


def generate(graph):
    """Cover every feasible Boolean pair by its least closed positive request.

    Dependencies are monotone. If that closure contains a forbidden feature,
    every superset would too. This avoids enumerating the production power set.
    """
    closure = prerequisites(graph)
    cases = defaultdict(set)
    refusals = []
    disabled = {}

    def ordered(names):
        selected = set(names)
        return tuple(name for name in graph if name in selected)

    def cover(names, reason):
        cases[ordered(names)].add(reason)

    def refuse(raw, action):
        requested = ordered(raw)
        needed = set().union(*(closure[name] for name in requested)) - set(requested)
        if not needed:
            raise ValueError("refusal has no missing requirements")
        reasons = {name: list(ordered(n for n in (set(requested) | needed) if name in graph[n]))
                   for name in ordered(needed)}
        refusals.append(dict(action=action, raw=list(requested), missing=reasons,
                             expected="refuse before changes", unattended_yes=True))

    cover(set(), "minimum")
    cover(set(graph), "maximum")
    for name, required in closure.items():
        cover(required, "minimum with " + name)
        cover(required - {name}, "prerequisites only for " + name)
        retained = {peer for peer in graph if name not in closure[peer]}
        cover(retained, "disabled " + name)
        disabled[name] = {"dependents": list(ordered(set(graph) - retained - {name})),
                          "preserve": list(ordered(retained))}
        if len(required) > 1:
            refuse([name], "custom")
            if len(required) > 2:
                for omitted in ordered(required - {name}):
                    refuse(required - {omitted}, "custom")
        if retained != set(graph) - {name}:
            refuse(set(graph) - {name}, "disable " + name)
    for left, right in combinations(graph, 2):
        for a, b in product((False, True), repeat=2):
            enabled = (closure[left] if a else set()) | (closure[right] if b else set())
            if (left in enabled, right in enabled) == (a, b):
                cover(enabled, f"{left}={int(a)} {right}={int(b)}")
    return {"valid": [dict(enabled=list(names), reasons=sorted(tags)) for names, tags in cases.items()],
            "refusals": refusals, "disable": disabled}


def plan(root):
    """Describe upgrade, outage, legacy and refusal checks separately from legal pairs."""
    graph = registry(root)
    matrix = generate(graph)
    closure = prerequisites(graph)
    legacy = PRESETS["server"] | {"ai_intake", "library"}
    upgrade = {"server", "web", "remote"}
    outage = {"server", "enterprise", "print_management"}
    if closure["remote"] != upgrade or closure["print_management"] != outage:
        raise ValueError("review higher-order dependencies")

    def names(selected):
        return [key for key in graph if key in selected]

    matrix["features"] = graph
    matrix["presets"] = {key: names(value) for key, value in PRESETS.items()}
    matrix["preset_switches"] = [
        dict(before=["server", "web", "remote"], preset="all-in-one",
             preserve=names(PRESETS["all-in-one"] | {"remote", "web"})),
        dict(before=["server", "library"], preset="station", preserve=["library", "station"]),
    ]
    matrix["lifecycle"] = {
        "entry_points": ["fresh install", "upgrade", "setup", "CLI", "direct helper"],
        "proposal": ["show missing requirements", "explicit selection", "recheck before save"],
        "disable": ["confirm affected dependents", "drain affected work", "retain data and independent peers"],
        "preparation": ["keep current service", "fail before job", "partial failure", "restart",
                        "idempotent retry", "cancel", "activate only after readiness"],
    }
    matrix["upgrade_inputs"] = [
        {"raw": {}, "preserve": names(legacy)},
        {"raw": {"modules": None}, "preserve": names(legacy)},
        {"raw": {"modules": {}}, "preserve": []},
        {"raw": {"modules": {"server": True}}, "preserve": ["server"]},
        {"raw": {"modules": {"station": True}}, "preserve": ["station"]},
        {"raw": {"modules": {"library": True}}, "preserve": ["library"]},
        {"raw": {"modules": {"server": True, "station": False, "library": False}},
         "preserve": ["server"]},
    ]
    matrix["targeted"] = [
        dict(event="upgrade", enabled=names(upgrade),
             checks=["preserve selection", "new features off", "retain access after restart"]),
        dict(event="outage", enabled=names(outage), inventory_backend="native",
             checks=["block unsafe disable", "retain records", "recover without duplicate writes"]),
    ]
    matrix["refusals"].extend([
        dict(action="preset switch", before=["server", "web", "remote"], raw=["station"],
             expected="require explicit conflict resolution"),
        dict(action="custom", raw=["inventory"], expected="unknown feature"),
        dict(action="custom", raw=["station"], inventory_backend="native", expected="server required"),
        dict(action="helper", raw=["remote"], preview=names(upgrade), expected="reject stale preview"),
    ])
    matrix["refusals"].extend([
        dict(action="disable enterprise", raw=["server"], before=names(outage), hold=hold,
             expected="keep working configuration")
        for hold in ("active job", "enterprise database", "recovery")
    ])
    return matrix


if __name__ == "__main__":
    print(json.dumps(plan(Path(__file__).resolve().parents[2]), indent=2))
