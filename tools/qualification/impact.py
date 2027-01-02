"""Shadow impact report for two complete, immutable source directories.

Run from a trusted checkout. Only its scanners are imported. Inventory each
side for independent review, then supply the two reviewed inventory digests
and the independently observed changed paths. Never controls test dispatch.
"""
import argparse
import ast
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys

# Use the same sibling imports as the architecture entry points.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "architecture"))
try:
    import hub
    import references
    import surfaces
finally:
    sys.path.pop(0)

# Frozen Stage B domain vocabulary, independent of either compared source.
OWNERS = frozenset(surfaces.DOMAINS) | frozenset(
    "Backup Bridge Configuration Core Data Delivery Enterprise Environment Identity Intake "
    "Integrations Inventory Klipper Library Orders Presets Print Printers Remote Station Updates Web".split())
# Cross-cutting domains cannot be narrowed by submodule evidence.
PROTECTED = {"Core", "Identity", "Data", "Installer", "Enterprise", "Backup", "Release"}
# Obligations for authority, persistence and installation changes.
SAFEGUARDS = {"security", "storage", "recovery", "upgrade", "platform"}


def digest(value):
    """Bind all sites, symbols, owners and content, independent of key ordering."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def hub_edges(root, policy, legacy, boundary):
    """Recover actual imports separately from policy diagnostics."""
    owners = policy["owners"]
    modules = {path[7:-3].replace("/", ".").removesuffix(".__init__"): path
               for path in owners if path.endswith(".py")}
    errors = []
    for module, path in modules.items():
        owner = owners[path]
        with (root / path).open(encoding="utf-8-sig") as stream:
            tree = ast.parse(stream.read(), filename=path)
        if any((isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", "")) in hub.DB_CALLS)
               or (isinstance(node, ast.Constant) and isinstance(node.value, str)
                   and hub.SQL_START.match(node.value)) for node in ast.walk(tree)):
            boundary.add(path)
            yield owner, owner, "storage operation", path
        if policy["exports"].get(module):
            boundary.add(path)
        for node, alias, dest, _, form in hub.imports(path, tree, module, modules, errors):
            target = modules[dest]
            if owner != owners[target]:
                boundary.update((path, target))
                yield owner, owners[target], f"{form} {dest}:{alias.name}", f"{path}:{node.lineno}"
    if errors:
        raise ValueError(errors)
    for row in legacy:
        if row["rule"] in {"dynamic", "sql", "private-use"}:
            path = row["file"]
            boundary.add(path)
            origin, provider = row["owners"].split(">")
            if owners[path] != origin:
                raise ValueError(f"conflicting owner at {path}")
            for target in provider.split("+"):
                yield origin, target, row["rule"] + " " + row["site"], path
    for module, sources in policy.get("sources", {}).items():
        path = modules[module]
        boundary.add(path)
        for name, record in sources.items():
            kind = "storage resource" if record.get("resources") else "supplier"
            yield owners[path], record["owner"], f"{kind} {name}", f"{path}:{record['line']}"
    for module, flows in policy.get("flows", {}).items():
        path = modules[module]
        boundary.add(path)
        for flow in flows:
            kind = "storage flow" if flow["symbol"] == "table" else "flow"
            symbol = f"{flow['scope']}.{flow['symbol']} <- {flow['expression']}"
            yield owners[path], flow["owner"], f"{kind} {symbol}", f"{path}:{flow['line']}"
    for module, grant in policy["repositories"].items():
        path = modules[module]
        boundary.add(path)
        yield owners[path], grant["owner"], "storage repository", path
        for operation in ("select", "insert", "call"):
            for table in grant.get(operation, []):
                yield owners[path], grant["owner"], operation + " " + table, path
    plugins = {key: f"{hub.ROOT}/plugins/{key}/plugin.py" for key in policy["plugins"]}
    for key, path in plugins.items():
        boundary.add(path)
        yield "Core", owners[path], "discover " + key, path
        for dependency in policy["plugins"][key]:
            target = "Core" if dependency == "server" else owners[plugins[dependency]]
            yield owners[path], target, "requires " + dependency, path
        for symbol, name in policy["bindings"][key].items():
            target = modules[name]
            boundary.add(target)
            yield owners[path], owners[target], f"{symbol} {name}", path


def inventory(directory):
    """Collect verified policy, ownership, dynamic witnesses and both edge sets."""
    root = Path(directory).resolve(strict=True)
    policy_dir = root / "tools" / "architecture"
    declarations = references.inventory(policy_dir / "hub")["declarations"]
    inputs = {Path(name).stem: policy_dir / "hub" / name for name in declarations}
    policy = hub.load(inputs["policy"])
    legacy = hub.load(inputs["exceptions"])
    references.inventory(policy_dir / "surfaces")
    surface = surfaces.read_policy(policy_dir / "surfaces")
    errors = hub.check(root, policy, legacy)
    findings, links = surfaces.check(root, *surface)
    if errors or findings:
        raise ValueError(errors + findings)
    owners = policy["owners"]
    boundary = set(surface[1]) | set(surface[3])
    edges = set(hub_edges(root, policy, legacy, boundary))
    for path, contracts in surface[1].items():
        owner = surfaces.owner_of(path, surface[0]["roots"])
        for kind in ("storage", "binding"):
            if contracts.get(kind):
                edges.add((owner, owner, "storage " + kind, path))
    for path, owner in owners.items():
        if path.endswith(".sql"):
            boundary.add(path)
            edges.add((owner, owner, "storage schema", path))
    for (consumer, provider, contract), sites in links.items():
        for site in sites:
            edges.add((consumer, provider, contract, site))
            boundary.update(item.split(":")[0] for item in site.split(" -> "))
    # A Hub endpoint also has a concrete submodule provider.
    for consumer, provider, symbol, source, use, target, offer in surface[4]:
        boundary.update((source, target))
        if target in owners:
            edges.add((consumer, owners[target], f"{symbol} {use} -> {offer}", source + " -> " + target))
    package = hub.ROOT + "/__init__.py"
    boundary.add(package)
    for owner in set(owners.values()):
        edges.add(("Hub", owner, "Hub delivery", package))
    files = {}
    for file in surfaces.sources(root):
        path = file.relative_to(root).as_posix()
        if file.is_symlink() or not file.is_file():
            raise ValueError(f"unsafe input {path}")
        owner = owners.get(path) or surfaces.owner_of(path, surface[0]["roots"])
        with file.open("rb") as stream:
            files[path] = [hashlib.sha256(stream.read()).hexdigest(), owner]
    storage = {next(site_paths(site)) for _, _, label, site in edges if storage_label(label)}
    return {"files": files, "boundary": sorted(boundary), "storage": sorted(storage), "edges": sorted(edges)}


def storage_label(symbol):
    """Include intra-owner writes as well as reviewed repository grants."""
    return symbol.startswith(("sql ", "storage ", "legacy storage", "select ", "insert ", "call "))


def site_paths(site):
    """Parse path or path:line, including the two ends of a witnessed interaction."""
    ends = site.split(" -> ")
    if len(ends) > 2:
        raise ValueError(f"ambiguous site {site}")
    for end in ends:
        path, sep, number = end.partition(":")
        if not path or (sep and not re.fullmatch("[1-9][0-9]*", number)):
            raise ValueError(f"invalid site {site}")
        yield path


def strings(items):
    """Reject strings passed as lists, duplicate declarations and empty names."""
    if not isinstance(items, list) or any(type(x) is not str or not x.strip() for x in items):
        raise ValueError("expected a list of names")
    if len(items) != len(set(items)):
        raise ValueError("duplicate name")
    return set(items)


def fallback(error):
    """Consistency is an independent blocking verdict, regardless of test status."""
    return {"mandatory": ["full"], "expected": ["full"], "consistent": False,
            "reasons": {"full": [str(error) or type(error).__name__]}}


def compare(base, candidate, review, additions=None):
    """Compare sealed snapshots. Only independent review can classify internal edits."""
    try:
        return _compare(base, candidate, review, [] if additions is None else additions)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
        return fallback(error)


def _compare(base, candidate, review, additions):
    if set(review) != {"base", "candidate", "changed", "internal", "event"}:
        raise ValueError("missing or unexpected review fields")
    graph = defaultdict(set)
    boundary = set()
    storage = set()
    for side, snapshot in (("base", base), ("candidate", candidate)):
        if digest(snapshot) != review[side]:
            raise ValueError(f"{side} inventory differs from independent review")
        files = snapshot["files"]
        domains = {owner for _, owner in files.values() if owner} | {"Hub", "Moonraker"}
        for path, (fingerprint, owner) in files.items():
            if (not path or "\\" in path or ":" in path or set(path.split("/")) & {"", ".", ".."}
                    or not re.fullmatch("[0-9a-f]{64}", fingerprint)
                    or (owner is not None and (type(owner) is not str or owner not in OWNERS))):
                raise ValueError(f"invalid file record {path}")
        if not snapshot["edges"]:
            raise ValueError("missing dependency evidence")
        sites = strings(snapshot["boundary"])
        if not sites or not sites <= files.keys() or any(not files[p][1] for p in sites):
            raise ValueError(f"{side} unresolved boundary")
        boundary.update(sites)
        declared = strings(snapshot["storage"])
        witnessed = set()
        for consumer, provider, symbol, site in snapshot["edges"]:
            if consumer not in domains or provider not in domains or not symbol.strip() or not site.strip():
                raise ValueError(f"unresolved edge {consumer} -> {provider}")
            paths = list(site_paths(site))
            if not set(paths) <= sites:
                raise ValueError(f"{side} missing boundary for {site}")
            if storage_label(symbol):
                witnessed.add(paths[0])
            graph[provider].add((consumer, symbol, site))
        schema = {p for p in files if p.startswith(hub.ROOT + "/") and p.endswith(".sql")}
        if declared != witnessed or not schema <= declared:
            raise ValueError(f"{side} inconsistent storage classification")
        storage.update(declared)
    old, new = base["files"], candidate["files"]
    changed = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    if not changed or changed != strings(review["changed"]):
        raise ValueError("empty or conflicting change inventory")
    internal = strings(review["internal"])
    if not internal <= changed:
        raise ValueError("stale qualification")
    reasons = defaultdict(set)
    pending = strings(additions)
    known = {owner for files in (old, new) for _, owner in files.values() if owner}
    if not pending <= (known & OWNERS):
        raise ValueError("unknown additive declaration")
    for owner in pending:
        reasons["suite:" + owner].add("additional impact")
    for path in sorted(changed):
        entries = [files[path] for files in (old, new) if path in files]
        owners = {owner for _, owner in entries}
        if len(owners) != 1 or not all(owners):
            raise ValueError(f"unknown or contradictory ownership: {path}")
        owner = owners.pop()
        protected = path in storage or owner in PROTECTED or re.search(
            r"auth|credential|permission|database|migration|install|security|\.sql$|postgres|sqlite", path, re.I)
        if protected:
            for check in SAFEGUARDS:
                reasons[check].add(path)
        if (path in internal and len(entries) == 2 and path not in boundary and old[path] != new[path]
                and not protected and owner not in {"Shared", "Tooling", "Hub"}):
            reasons["submodule:" + owner].add(path)
        else:
            pending.add(owner)
            reasons["suite:" + owner].add(path)
    for owner in pending & PROTECTED:
        for check in SAFEGUARDS:
            reasons[check].add(owner)
    visited = set()
    while pending:
        provider = pending.pop()
        visited.add(provider)
        for consumer, symbol, site in graph[provider]:
            reason = f"{consumer} -> {provider} via {symbol} at {site}"
            reasons[f"contract:{consumer}->{provider}"].add(reason)
            reasons["suite:" + consumer].add(reason)
            if consumer not in visited:
                pending.add(consumer)
    event = review["event"]
    if event == "group":
        for check in ("interactions", "system"):
            reasons[check].add(event)
    elif event in ("nightly", "release"):
        reasons["full"].add(event)
        if event == "release":
            reasons["independent Windows and dual-host qualification"].add(event)
    elif event != "change":
        raise ValueError("unknown event")
    return {"consistent": True, "mandatory": ["full"], "expected": sorted(reasons),
            "reasons": {key: sorted(values) for key, values in reasons.items()}}


def main(argv=None):
    """Emit a reviewable inventory or one comparison, never run a suite."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("candidate", nargs="?")
    parser.add_argument("--review", type=Path)
    parser.add_argument("--add", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        base = inventory(args.base)
        if not args.candidate and not args.review and not args.add:
            print(json.dumps({"digest": digest(base), "inventory": base}, sort_keys=True))
            return 0
        if not args.candidate or not args.review:
            raise ValueError("comparison requires candidate and independent review")
        with args.review.open(encoding="utf-8") as stream:
            review = json.load(stream, object_pairs_hook=surfaces.unique)
        result = compare(base, inventory(args.candidate), review, args.add)
    except Exception as error:
        # Any scanner or input failure blocks consistency, including malformed ASTs.
        result = fallback(error)
    print(json.dumps(result, sort_keys=True))
    return int(not result["consistent"])


if __name__ == "__main__":
    sys.exit(main())
