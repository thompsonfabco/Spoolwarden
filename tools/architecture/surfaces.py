"""Check product boundaries outside the Hub Python and SQL checker. No product imports."""
import ast
from collections import Counter, defaultdict
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import sys

from references import expand

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODULES = {"spoolwarden": "Hub", "sw_sync": "Sync", "orca_spoolwarden_agent": "Clients",
           "spoolwarden_vision": "Vision", "android": "Android", "station": "Station",
           "reader": "Reader", "integrations": "Integrations", "server": "Hub",
           "pc_sync": "Sync", "printer_pack": "PrinterPack"}
DOMAINS = set("Android Web Shared Station Reader Panel Sync Clients PrinterPack "
              "Integrations Installer Release Tooling Hub Vision".split())
PUBLIC = {
    "Android": {"Hub"}, "Web": {"Shared", "Hub"}, "Sync": {"Hub"},
    "Clients": {"Hub"}, "Station": {"Hub"}, "Reader": {"Hub"}, "Panel": {"Hub"},
    "Installer": {"Hub"}, "Release": {"PrinterPack"}, "PrinterPack": {"Hub"},
    "Integrations": {"Moonraker"}, "Hub": {"Vision"},
}
COMMENT = re.compile(r"^\s*(?://|#(?!\s*include)|/\*|<!--)")
IMPORT = re.compile(r"""(?:\bfrom\s*|^\s*import\s*(?:\(\s*)?)['"](\.[^'"]+)['"]""")
ANDROID = re.compile(r"^\s*import\s+([\w.]+)")
PREFIX = "com.thompsonfabco.spoolwarden"
PRIVATE = re.compile(r"(?:^|/)(?:internal|private|_[^/]+)(?:/|$)")


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate declaration {key}")
        result[key] = value
    return result


def read_policy(folder):
    def read(name):
        path = folder / (name + ".json")
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    names = ("policy", "contracts", "exceptions", "vendor", "witnesses", "bindings")
    return tuple(expand([read(name) for name in names], folder))


def owner_of(path, roots):
    parts = path.split("/")
    while parts:
        name = "/".join(parts)
        if name in roots:
            return roots[name]
        parts.pop()
    return None


def python_imports(tree, path, errors):
    loaders = {"import_module", "__import__"}
    namespaces = {"importlib", "builtins"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in namespaces:
                    namespaces.add(alias.asname or alias.name)
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for alias in node.names:
                if (node.module, alias.name) in {("importlib", "import_module"), ("builtins", "__import__")}:
                    loaders.add(alias.asname or alias.name)
                yield node.lineno, f"{node.module}.{alias.name}"

    def loader(fn):
        return ((isinstance(fn, ast.Name) and fn.id in loaders)
                or (isinstance(fn, ast.Attribute) and fn.attr in {"import_module", "__import__"}
                    and isinstance(fn.value, ast.Name) and fn.value.id in namespaces))

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and loader(node.value):
            loaders.update(t.id for t in node.targets if isinstance(t, ast.Name))
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and loader(call.func):
            target = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                yield call.lineno, target.value
            else:
                errors.append(f"{path}:{call.lineno} unresolved dynamic import requires declaration: {ast.unparse(call)}")


def expression(node):
    return ast.dump(node, include_attributes=False)


def same(node, source):
    return node is not None and expression(node) == expression(ast.parse(source, mode="eval").body)


def assignment(tree, name, path):
    values = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and any(isinstance(target, ast.Name) and target.id == name
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    if len(values) != 1 or values[0] is None:
        raise ValueError(f"{path}: require one definition of {name}")
    return values[0]


def check_format(tree, path, version, errors):
    value = assignment(tree, "FORMAT", path)
    if type(version) is not int or not same(value, str(version)):
        errors.append(f"{path}:{value.lineno} expected XML FORMAT {version}")
    for function, expected in (("dumps", 'obj.get("version", FORMAT if version is None else version)'),
                               ("dumps_list", "FORMAT if version is None else version")):
        bodies = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == function]
        if len(bodies) != 1 or not same(assignment(bodies[0], "ver", path), expected):
            errors.append(f"{path}: changed XML default in {function}")


def check_registry(tree, expected, path, errors):
    registry = assignment(tree, "_BUILTIN_ADAPTERS", path)
    local = {alias.asname or alias.name: alias.name for node in tree.body
             if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module is None
             for alias in node.names}
    for name in ("installer", "prusa", "superslicer"):
        if local.get(name) != name:
            errors.append(f"{path}: unresolved adapter module {name}")
    defaults = {"native": None, "server_target_key": None, "supports_secondaries": False,
                "supports_system_fingerprint": False}
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SlicerAdapter"]
    if len(classes) != 1:
        raise ValueError(f"{path}: missing or duplicate SlicerAdapter")
    for key, value in defaults.items():
        if not same(assignment(classes[0], key, path), repr(value)):
            errors.append(f"{path}:{classes[0].lineno} changed default {key}")
    if not isinstance(registry, ast.Dict):
        raise ValueError(f"{path}:{registry.lineno} unresolved adapter registry")
    found = set()
    for key, call in zip(registry.keys, registry.values):
        label = getattr(key, "value", None)
        site = f"{path}:{call.lineno}"
        if (not isinstance(label, str) or label not in expected or label in found or
                not isinstance(call, ast.Call) or not same(call.func, "SlicerAdapter") or call.args):
            errors.append(f"{site} unknown or duplicate adapter {label}")
            continue
        found.add(label)
        fields = dict(defaults)
        supplied = set()
        for kw in call.keywords:
            if kw.arg not in expected[label] or kw.arg in supplied:
                errors.append(f"{site} unresolved keyword {kw.arg}")
                continue
            supplied.add(kw.arg)
            if kw.arg == "app_name" or (kw.arg == "native" and not same(kw.value, "None")):
                fields[kw.arg] = ast.unparse(kw.value)
                if isinstance(kw.value, ast.Constant):
                    fields[kw.arg] = json.dumps(kw.value.value)
            else:
                try:
                    value = ast.literal_eval(kw.value)
                except (TypeError, ValueError):
                    errors.append(f"{path}:{kw.lineno} unresolved {label}.{kw.arg}")
                    continue
                fields[kw.arg] = list(value) if isinstance(value, tuple) else value
        for field, value in expected[label].items():
            if field not in fields or type(fields[field]) is not type(value) or fields[field] != value:
                errors.append(f"{site} changed adapter {label}.{field}")
    for label in sorted(expected.keys() - found):
        errors.append(f"{path}:{registry.lineno} missing adapter {label}")
    bound = assignment(tree, "SLICER_ADAPTERS", path)
    if not same(bound, "build_adapter_registry()"):
        errors.append(f"{path}:{bound.lineno} unapproved registry binding")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if (isinstance(node.func, ast.Attribute) and
                    ast.unparse(node.func.value) in {"SLICER_ADAPTERS", "_BUILTIN_ADAPTERS"} and
                    node.func.attr not in {"values", "items", "get", "keys"}):
                errors.append(f"{path}:{node.lineno} unresolved registry mutation")
            if same(node.func, "SlicerAdapter") and node not in registry.values:
                errors.append(f"{path}:{node.lineno} unregistered constructor")
            if same(node.func, "build_adapter_registry") and node is not bound:
                errors.append(f"{path}:{node.lineno} extra registry")
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if ast.unparse(node.value) in {"SLICER_ADAPTERS", "_BUILTIN_ADAPTERS"}:
                errors.append(f"{path}:{node.lineno} mutated registry")
    for name, source in (("BAMBU", "installer.BAMBU"), ("ORCA", "installer.ORCA"), ("PRUSA", "'PrusaSlicer'")):
        if not same(assignment(tree, name, path), source):
            errors.append(f"{path}: changed app identity {name}")
    for name, source in (("build_adapter_registry", "MappingProxyType(adapters)"),
                         ("native_adapters", "{key: spec.native for key, spec in SLICER_ADAPTERS.items() "
                                             "if spec.native is not None}")):
        funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
        if len(funcs) != 1 or not isinstance(funcs[0].body[-1], ast.Return) or not same(funcs[0].body[-1].value, source):
            errors.append(f"{path}: changed {name} publication")
        elif name == "build_adapter_registry" and not any(
                isinstance(n, ast.For) and same(n.iter, "(*_BUILTIN_ADAPTERS.values(), *extra)")
                for n in funcs[0].body):
            errors.append(f"{path}:{funcs[0].lineno} changed registry inputs")


def check_stored_presets(client, view, errors, edge):
    # This no-PC signal is conditional, separate from the registered hash fields.
    key = "orca_system_stored"
    offer = '{"orca_system_stored": True} if not pc and _system_hash(meta, "orca_system") else {}'
    sources = [value for line in view.body if isinstance(line, ast.Return) and isinstance(line.value, ast.Dict)
               for name, value in zip(line.value.keys, line.value.values) if name is None and same(value, offer)]
    if len(sources) != 1:
        errors.append(f"server/spoolwarden/profiles/builds.py:{view.lineno} changed conditional {key}")
        return

    fallback = ast.parse('stored = server_osys or server.get("orca_system_stored")').body[0]
    pack = ast.parse("packed = None if cached_ok or held else self._pack_orca_system(osys_fp, stored)").body[0]
    protect = ast.parse("if stored or self.o.library_opc is None: return None").body[0]
    partial = ast.parse("return zips.orca_system(self.o, SYSTEM_MAX, bambu=False)").body[0]

    def adjacent(func, first, second):
        for node in ast.walk(func):
            body = getattr(node, "body", None)
            if isinstance(body, list):
                for left, right in zip(body, body[1:]):
                    if expression(left) == expression(first) and expression(right) == expression(second):
                        yield left.lineno

    for owner in (node for node in client.body if isinstance(node, ast.ClassDef) and node.name == "Run"):
        methods = {node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)}
        if not {"uploads", "_pack_orca_system"} <= methods.keys():
            continue
        if [arg.arg for arg in methods["_pack_orca_system"].args.args] != ["self", "stat", "stored"]:
            continue
        reads = list(adjacent(methods["uploads"], fallback, pack))
        guards = [line for handler in ast.walk(methods["_pack_orca_system"])
                  if isinstance(handler, ast.ExceptHandler) and same(handler.type, "orca_opc.OpcError")
                  for line in adjacent(handler, protect, partial)]
        if len(reads) == len(guards) == 1:
            edge(f"pc-sync/sw_sync/sync.py:{reads[0]} -> server/spoolwarden/profiles/builds.py:"
                 f"{sources[0].lineno}", "Sync", "Hub", key)
            return
    errors.append(f"pc-sync/sw_sync/sync.py: changed {key} fallback or unreadable pack protection")


def check_fields(client, provider, declarations, errors, edge):
    views = [n for n in provider.body if isinstance(n, ast.FunctionDef) and n.name == "state_view"]
    if len(views) != 1:
        raise ValueError("server/spoolwarden/profiles/builds.py: missing unique state_view")
    check_stored_presets(client, views[0], errors, edge)
    offered = defaultdict(list)
    for line in views[0].body:
        if isinstance(line, ast.Return) and isinstance(line.value, ast.Dict):
            for k, v in zip(line.value.keys, line.value.values):
                if isinstance(k, ast.Constant):
                    offered[k.value].append(v)
    uses = defaultdict(list)
    uploads = {}
    for func in ast.walk(client):
        if not isinstance(func, ast.FunctionDef) or func.name not in {"uploads", "_orca_wanted"}:
            continue
        for call in ast.walk(func):
            if isinstance(call, ast.Call) and same(call.func, "self._needs_upload") and len(call.args) == 3:
                if isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                    uploads[call.args[0].value] = call.args[2]
            if isinstance(call, ast.Call) and same(call.func, "server.get") and call.args:
                uses[getattr(call.args[0], "value", None)].append(call.lineno)
    for kind in ("live", "system", "orca_live"):
        if not same(uploads.get(kind), f'server.get("{kind}_hash")'):
            errors.append(f"pc-sync/sw_sync/sync.py: changed upload comparison {kind}")
    if not same(uploads.get("orca_system"), "server_osys") or not any(
            isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "server_osys" for t in n.targets)
            and same(n.value, 'server.get("orca_system_hash")') for n in ast.walk(client)):
        errors.append("pc-sync/sw_sync/sync.py: changed upload comparison orca_system")
    observed = Counter({name: len(sites) for name, sites in uses.items()})
    expected = Counter(list(declarations) + ["orca_live_hash", "orca_system_stored"])
    if observed != expected:
        errors.append(f"pc-sync/sw_sync/sync.py: changed server reads at {dict(uses)}")
    for key, source in declarations.items():
        if len(offered[key]) != 1 or not same(offered[key][0], source):
            errors.append(f"server/spoolwarden/profiles/builds.py:{views[0].lineno} state_view mismatch {key}")
        elif not uses[key]:
            errors.append(f"pc-sync/sw_sync/sync.py: missing server observation {key}")
        else:
            for lineno in uses[key]:
                edge(f"pc-sync/sw_sync/sync.py:{lineno} -> server/spoolwarden/profiles/builds.py:"
                     f"{offered[key][0].lineno}", "Sync", "Hub", key)


def sync_contracts(root, spec, errors, edge):
    def parse(path):
        return ast.parse((root / path).read_text(encoding="utf-8"), filename=path)

    base = "pc-sync/sw_sync/"
    for path in (base + "statexml.py", "server/spoolwarden/profiles/statexml.py"):
        check_format(parse(path), path, spec["format"], errors)
    path = base + "sync_slicers.py"
    check_registry(parse(path), spec["adapters"], path, errors)
    names = parse(base + "installer.py")
    if not any(isinstance(n, ast.Assign) and len(n.targets) == 1
               and isinstance(n.targets[0], ast.Tuple) and [ast.unparse(x) for x in n.targets[0].elts] == ["BAMBU", "ORCA"]
               and same(n.value, '("Bambu Studio", "Orca Slicer")') for n in names.body):
        errors.append(f"{base}installer.py: changed application identities")
    for key, source in spec["native"].items():
        path = base + key + ".py"
        binding = assignment(parse(path), "ADAPTER", path)
        if not same(binding, source):
            errors.append(f"{path}:{binding.lineno} incompatible native adapter {key}")
    remote = {value for key, adapter in spec["adapters"].items() if key not in spec["native"]
              for field, value in adapter.items() if field.startswith("server_") and value}
    if remote != spec["remote"].keys():
        errors.append("bindings.json: server fields disagree with registered adapters")
    check_fields(parse(base + "sync.py"), parse("server/spoolwarden/profiles/builds.py"),
                 spec["remote"], errors, edge)


SHARED_USE = re.compile(
    r"""(?:^|;)\s*(?:import|export)\s*\{([^{}]*)\}\s*from\s*['"]\./shared/([\w.-]+)['"]""", re.M)
SYMBOL = r"[A-Za-z_$][\w$]*"


def shared_exports(source):
    local = set(re.findall(rf"^(?:export\s+)?(?:async\s+)?(?:const|let|var|function|class)\s+({SYMBOL})",
                           source, re.M))
    public = set(re.findall(rf"^export\s+(?:async\s+)?(?:const|let|var|function|class)\s+({SYMBOL})",
                            source, re.M))
    for block in re.findall(r"^export\s*\{([^{}]*)\}", source, re.M):
        for entry in block.split(","):
            names = re.split(r"\s+as\s+", entry.strip())
            if len(names) in (1, 2) and names[0] in local and not names[0].startswith("_"):
                public.add(names[-1])
    return {name for name in public if not name.startswith("_")}


def shared_imports(root, path, text, contracts, errors, edge):
    resolved = set()
    for match in SHARED_USE.finditer(text):
        module = match[2]
        provider = "server/spoolwarden/shared_static/" + module
        site = f"{path}:{text.count(chr(10), 0, match.start(2)) + 1}"
        resolved.add(match.start(2))
        if module not in contracts or not (root / provider).is_file():
            errors.append(f"{site} undeclared shared provider {module}")
            continue
        available = shared_exports((root / provider).read_text(encoding="utf-8"))
        for entry in match[1].split(","):
            if not entry.strip():
                continue
            alias = re.fullmatch(rf"({SYMBOL})(?:\s+as\s+{SYMBOL})?", entry.strip())
            if not alias or alias[1] not in contracts[module] or alias[1] not in available:
                errors.append(f"{site} unavailable or private shared export {module}: {entry.strip()}")
            else:
                edge(site, "Web", "Shared", f"{module}.{alias[1]}")
    for match in re.finditer(r"""(?:from\s*|import\s*\(?\s*)["']\./shared/([^"']+)""", text):
        if match.start(1) not in resolved:
            errors.append(f"{path}:{text.count(chr(10), 0, match.start())+1} unresolved shared binding {match[1]}")




def relative_imports(tree, path, root, roots, errors):
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.level:
            continue
        parent = Path(path).parents
        if node.level > len(parent):
            errors.append(f"{path}:{node.lineno} relative import leaves the product")
            continue
        base = parent[node.level - 1]
        if owner_of(base.as_posix(), roots) != owner_of(path, roots):
            errors.append(f"{path}:{node.lineno} private relative import from {base}")
            continue
        if node.module:
            module = base.joinpath(*node.module.split("."))
            if not ((root / module.with_suffix(".py")).is_file()
                    or (root / module / "__init__.py").is_file()):
                errors.append(f"{path}:{node.lineno} missing relative module {module}")


def sources(root):
    # Ignore repository metadata without traversing its object database.
    for directory, folders, files in os.walk(root):
        folders[:] = sorted(name for name in folders if name not in {".git", "__pycache__"})
        for name in folders:
            path = Path(directory) / name
            if path.is_symlink():
                yield path
        for name in sorted(files):
            if name != ".git":
                yield Path(directory) / name


def check(root, policy, contracts, exceptions, vendor, witnesses, bindings=None):
    errors = []
    edges = defaultdict(set)
    roots = policy["roots"]
    skip = re.compile(policy["skip"])
    rules = {key: re.compile(expr) for key, expr in policy["rules"].items()}
    if set(roots.values()) != DOMAINS:
        errors.append("policy.json: missing or unknown owner")
    if not rules or not witnesses or not contracts:
        errors.append("missing surface rules, contracts or provider witnesses")
    debt = {}
    for row in exceptions:
        key = (row["path"], row["line"], row["kind"], row["token"])
        if (key in debt or not row["risk"].strip() or row["priority"] not in {"P1", "P2", "P3"}
                or row["owner"] != owner_of(row["path"], roots) or row["provider"] != "Hub"
                or row["kind"] not in {"internal", "storage", "dispatch"}):
            errors.append(f"{key[0]}:{key[1]} invalid exception {key[2:]}")
        debt[key] = row

    def edge(site, origin, target, contract):
        if origin != target:
            edges[origin, target, contract].add(site)

    def witness(path, token, owner):
        if owner_of(path, roots) != owner or not token.strip():
            errors.append(f"{path}: wrong owner or empty witness for {owner}")
            return None
        for n, line in enumerate((root / path).read_text(encoding="utf-8").split("\n"), 1):
            if not COMMENT.match(line) and token in line:
                return f"{path}:{n}"
        errors.append(f"{path}: missing witness {token}")
        return None

    paths = set(policy["inputs"]) | set(contracts) | set(vendor)
    for row in witnesses:
        paths.update((row[3], row[5]))
    for path in paths:
        if (not path or ".." in Path(path).parts or "\\" in path or ":" in path
                or Path(path).is_absolute() or not (root / path).resolve().is_relative_to(root)):
            raise ValueError(f"unsafe declaration {path}")
    for path, owner in policy["inputs"].items():
        if owner_of(path, roots) != owner or not (root / path).is_file():
            errors.append(f"{path}: missing input or changed owner {owner}")

    if bindings is not None:
        sync_contracts(root, bindings, errors, edge)
    public_uses = defaultdict(list)
    for consumer, provider, name, source, use, target, offer in witnesses:
        if provider not in PUBLIC.get(consumer, ()) or not name.strip():
            errors.append(f"{source}: forbidden direction {consumer} -> {provider}")
        a = witness(source, use, consumer)
        b = witness(target, offer, consumer if provider == "Moonraker" else provider)
        if a and b:
            if provider == "Hub" and "/api/" in use:
                public_uses[consumer].append(use)
            edge(f"{a} -> {b}", consumer, provider, name)

    for asset in (root / "web-shared").glob("*"):
        if asset.is_file():
            copy = root / "server/spoolwarden/shared_static" / asset.name
            if not copy.is_file() or copy.read_bytes() != asset.read_bytes():
                errors.append(f"{asset}: missing or different shared delivery copy {copy}")

    seen = set()
    for file in sources(root):
        path = file.relative_to(root).as_posix()
        if file.is_symlink():
            errors.append(f"{path}: redirected input")
            continue
        if not file.is_file():
            continue
        if path in vendor:
            seen.add(path)
            if hashlib.sha256(file.read_bytes()).hexdigest() != vendor[path]:
                errors.append(f"{path}: opaque dependency changed")
            continue
        if file.suffix in {".jar", ".bin"}:
            errors.append(f"{path}: unreviewed binary")
            continue
        if path in policy["opaque"]:
            errors.append(f"{path}: missing vendor pin")
        if skip.search(path):
            continue
        owner = owner_of(path, roots)
        if owner not in DOMAINS:
            errors.append(f"{path}: unmapped owner")
            continue
        if path not in policy["inputs"] and file.suffix not in policy["extensions"]:
            errors.append(f"{path}: unmapped file type")
        seen.add(path)
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeError:
            errors.append(f"{path}: invalid source encoding")
            continue
        lines = text.split("\n")
        if owner == "Web" and file.suffix in {".js", ".mjs", ".ts", ".jsx", ".tsx"}:
            shared_imports(root, path, text, (bindings or policy)["exports"], errors, edge)
        declared = contracts.get(path, {})
        expected = Counter((kind, token) for kind, tokens in declared.items() for token in tokens)
        actual = Counter()
        allowed_sites = set()

        for n, line in enumerate(lines, 1):
            if COMMENT.match(line):
                continue
            site = f"{path}:{n}"
            for kind, regex in rules.items():
                for match in regex.finditer(line):
                    token = match.group().strip()
                    key = (path, n, kind, token)
                    record = debt.pop(key, None)
                    if record and record["site"] == line.strip():
                        allowed_sites.add(n)
                        edge(site, owner, record["provider"], "legacy " + kind)
                        continue
                    pair = kind, token
                    actual[pair] += 1
                    reusable = expected[pair] and (
                        (kind == "package" and token.startswith("uses: actions/"))
                        or kind in {"link", "request", "protocol"})
                    if kind == "request" and token.startswith("/api/") and owner in {
                            "Android", "Clients", "Web", "Sync", "Reader", "PrinterPack"}:
                        edge(site, owner, "Hub", token)
                    if kind == "internal" and token.startswith(("import ", "from ")):
                        package = re.split(r"[.\s]", token)[1]
                        if package in MODULES and MODULES[package] != owner:
                            errors.append(f"{site} private interface {token}")
                    if kind == "storage" and owner != "Hub":
                        errors.append(f"{site} direct data access {token}")
                    if kind == "link" and owner == "Web" and token in {
                            'from "./shared/components.js"', 'from "./shared/constants.js"',
                            'from "./shared/datastore-status.js"'}:
                        reusable = True
                    if kind in {"dispatch", "request", "protocol"} and any(
                            token in use and use in line for use in public_uses[owner]):
                        reusable = True
                    if kind == "asset" and owner in {"Release", "Installer"}:
                        provider = owner_of(token, roots)
                        if provider:
                            edge(site, owner, provider, token)
                    if actual[pair] > expected[pair] and not reusable:
                        errors.append(f"{site}:{match.start()+1} {owner} undeclared {kind}: {token}")
            if file.suffix in {".js", ".mjs", ".ts", ".jsx", ".tsx"}:
                for spec in IMPORT.findall(line):
                    dest = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
                    if spec.startswith("./shared/") and owner == "Web":
                        dest = "server/spoolwarden/shared_static/" + spec[9:]
                    target_owner = owner_of(dest, roots)
                    if dest.startswith("../") or not (root / dest).is_file():
                        errors.append(f"{site} unresolved module {spec}")
                    elif target_owner != owner:
                        edge(site, owner, target_owner, spec)
                        if (target_owner not in PUBLIC.get(owner, ()) or PRIVATE.search(dest)
                                or not spec.startswith("./shared/")):
                            errors.append(f"{site} forbidden module {spec}")
            if file.suffix in {".kt", ".java", ".kts"}:
                match = ANDROID.match(line)
                if match and not match[1].startswith(PREFIX + "."):
                    top = match[1].split(".")[0]
                    if top != "android" and (top in MODULES or "spoolwarden" in match[1].split(".")):
                        errors.append(f"{site} private import {match[1]}")
        for (kind, token), count in (expected - actual).items():
            errors.append(f"{path}: stale {kind} declaration x{count}: {token}")
        if file.suffix in {".py", ".spec"}:
            try:
                tree = ast.parse(text, filename=path)
                relative_imports(tree, path, root, roots, errors)
                for n, module in python_imports(tree, path, errors):
                    provider = MODULES.get(module.split(".")[0])
                    if provider and provider != owner and n not in allowed_sites:
                        edge(f"{path}:{n}", owner, provider, module)
                        errors.append(f"{path}:{n} {owner} private import {module}")
            except SyntaxError as exc:
                errors.append(f"{path}:{exc.lineno} {exc.msg}")

    for path in sorted((set(contracts) | set(vendor) | set(policy["opaque"])) - seen):
        errors.append(f"{path}: missing declared input")
    for path, n, kind, token in debt:
        errors.append(f"{path}:{n} stale exception {kind}: {token}")
    graph = TopologicalSorter()
    for src, dst, name in edges:
        graph.add(src, dst)
    try:
        graph.prepare()
    except CycleError as exc:
        cycle = exc.args[1]
        for dst, src in zip(cycle, cycle[1:]):
            for (a, b, contract), sites in edges.items():
                if (a, b) == (src, dst):
                    errors.append(f"{sorted(sites)} cycle {a} -> {b} via {contract}")
    return errors, edges


def main():
    try:
        errors, edges = check(ROOT, *read_policy(HERE / "surfaces"))
    except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
        print(f"surface input: {exc}", file=sys.stderr)
        return 1
    for (src, dst, contract), sites in sorted(edges.items()):
        print(f"{src} -> {dst} [{contract}] {', '.join(sorted(sites))}")
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())

