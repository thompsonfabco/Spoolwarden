"""Check Hub boundaries from the repository root, without importing the product."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from references import expand

POLICY = Path(__file__).with_name("hub")
ROOT = "server/spoolwarden"
DYNAMIC = {"__import__", "import_module", "entry_points", "exec_module",
           "load_module", "resolve_name", "exec", "eval"}
STORAGE = re.compile(r"^spoolwarden\.(inventory_database|inventory_backends|native_inventory_service)(\.|$)")
SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
DB_CALLS = {"execute", "executemany", "executescript", "exec_driver_sql", "callproc",
            "read_sql", "read_sql_query", "connect", "create_engine"}
SQL_START = re.compile(r"^\s*(?:select|insert|delete|update|replace|create|drop|alter|truncate|merge|pragma|copy)\s+", re.I)


class Source:
    """Keep AST coordinates in UTF-8 bytes. Never import the scanned module."""

    def __init__(self, text, path):
        self.tree = ast.parse(text, filename=path)
        self.lines = text.encode().split(b"\n")
        self.parents = {child: n for n in ast.walk(self.tree) for child in ast.iter_child_nodes(n)}

    def scopes(self, node):
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, SCOPES):
                yield node

    def consumer(self, node):
        names = [getattr(n, "name", "<lambda>") for n in self.scopes(node) if n is not self.tree]
        return ".".join(reversed(names)) or "<module>"

    def segment(self, node):
        lines = self.lines[node.lineno-1:node.end_lineno]
        lines[-1] = lines[-1][:node.end_col_offset]
        lines[0] = lines[0][node.col_offset:]
        return b"\n".join(lines).decode()


def public_names(tree):
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield stmt.name
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                yield alias.asname or alias.name.split(".")[0]
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for target in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                if isinstance(target, ast.Name):
                    yield target.id


def actual_sources(name, path, src, modules, policy, errors):
    """The supplier of a computed lookup is part of the dependency."""
    for symbol, spec in policy.get("sources", {}).get(name, {}).items():
        assigns = [n for n in ast.walk(src.tree) if isinstance(n, ast.Assign)
                   and any(isinstance(t, ast.Name) and t.id == symbol for t in n.targets)
                   and src.consumer(n) == spec.get("scope", "<module>")]
        try:
            value = json.loads(json.dumps(ast.literal_eval(assigns[0].value)))
        except (IndexError, TypeError, ValueError):
            value = None
        if len(assigns) != 1 or value != spec["value"]:
            line = assigns[-1].lineno if assigns else spec["line"]
            errors.append(f"{path}:{line}: undeclared supplier {symbol} for {spec['owner']}")
            continue
        if "targets" in spec:
            if [row[1] for row in value] != spec["targets"]:
                errors.append(f"{path}:{spec['line']}: loader targets differ from {symbol}")
            for target in spec["targets"]:
                if policy["owners"].get(modules.get(target)) != spec["owner"]:
                    errors.append(f"{path}:{spec['line']}: unknown loader target {target}")
        if "resources" in spec:
            tables = list(value) if isinstance(value, dict) else [row[0] for row in value]
            if sorted(tables) != sorted(spec["resources"]) or not set(tables) <= set(policy["resources"][spec["owner"]]):
                errors.append(f"{path}:{spec['line']}: undeclared table supplier {symbol}")


def supplier_paths(name, path, src, policy, errors):
    """Bind finite declarations to the expressions that actually feed consumers."""
    for spec in policy.get("flows", {}).get(name, ()):
        found = []
        key = spec["symbol"]
        for n in ast.walk(src.tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if n.name == spec["scope"]:
                    for arg, value in zip(reversed(n.args.args), reversed(n.args.defaults)):
                        if arg.arg == key:
                            found.append(value)
                continue
            if not isinstance(n, (ast.Assign, ast.For, ast.comprehension, ast.Call)):
                continue
            if src.consumer(n) != spec["scope"]:
                continue
            if isinstance(n, ast.Call):
                if key == getattr(n.func, "id", None):
                    found.append(n)
                continue
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if any(isinstance(t, ast.Name) and t.id == key for target in targets for t in ast.walk(target)):
                found.append(n.value if isinstance(n, ast.Assign) else n.iter)
        expected = ast.parse(spec["expression"], mode="eval").body
        if len(found) != 1 or ast.dump(found[0]) != ast.dump(expected):
            line = found[-1].lineno if found else spec["line"]
            errors.append(f"{path}:{line}: changed {spec['owner']} supplier for {spec['scope']}.{key}")


def permitted_sql(node, repo, policy):
    """Accept only literal single-table operations or exact published routines."""
    if not repo or not isinstance(node, ast.Call) or not node.args:
        return False
    if getattr(node.func, "attr", "") not in {"execute", "executemany"}:
        return False
    sql = getattr(node.args[0], "value", None)
    if not isinstance(sql, str):
        return False
    statement = " ".join(sql.lower().split()).removesuffix(";")
    relation = r"([a-z_]\w*(?:\.[a-z_]\w*)?)"
    column = r"[a-z_]\w*"
    cols = rf"{column}(?:, *{column})*"
    parameter = r"(?:%s|\?|:\w+|\d+)"
    value = rf"(?:{parameter}|clock_timestamp\(\)|'[\w. -]*')"
    where = rf"(?: where {column} *= *{parameter})?"
    patterns = {
        "select": rf"select (?:{cols}|\*|1|count\(\*\)) from {relation}{where}"
                  rf"(?: order by {column}(?: asc| desc)?)?(?: limit {parameter})?",
        "insert": rf"insert into {relation}(?: *\({cols}\))? values *\({value}(?:, *{value})*\)",
        "call": rf"select {relation}\((?:{parameter}(?:, *{parameter})*)?\)",
    }
    for action, pattern in patterns.items():
        match = re.fullmatch(pattern, statement)
        if match and match[1] in repo.get(action, ()):
            return match[1] in policy["resources"][repo["owner"]]
    return False


def sql_references(src, name, policy):
    repo = policy.get("repositories", {}).get(name)
    nodes = set()
    for n in ast.walk(src.tree):
        if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in DB_CALLS:
            nodes.add(n)
    for n in ast.walk(src.tree):
        if n in nodes:
            if permitted_sql(n, repo, policy):
                continue
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and SQL_START.match(n.value):
            parent = src.parents[n]
            if isinstance(parent, ast.JoinedStr):
                continue
            while parent in src.parents and parent not in nodes:
                parent = src.parents[parent]
            if parent in nodes:
                continue
        else:
            continue
        fragment = src.segment(n)
        schemas = policy.get("schema_owners", {})
        targets = {schemas[k] for k in re.findall(r"\b([a-z_]+)\.", fragment.lower()) if k in schemas}
        fallback = "Data"
        if ".inventory_repo." in name or name == "spoolwarden.inventory_database":
            fallback = "Inventory"
        elif ".repos.production" in name:
            fallback = "Print"
        yield n, "+".join(sorted(targets)) or fallback, hashlib.sha256(fragment.encode()).hexdigest()[:24]


def repository_errors(policy):
    """Validate grants separately from the inputs used to resolve table names."""
    operations = {"select", "insert", "call"}
    metadata = {"identifier_schema", "table_arguments"}
    repos = policy.get("repositories", {})
    suppliers = {m: fields["_PARENT"]["value"] for m, fields in policy.get("sources", {}).items()
                 if "_PARENT" in fields}
    for module in suppliers.keys() - repos.keys():
        yield f"policy.json: missing identifier repository {module}"
    for module, repo in repos.items():
        owner = repo.get("owner")
        if not isinstance(owner, str) or owner not in policy["directions"]:
            yield f"policy.json: invalid repository owner in {module}"
            continue
        resources = policy.get("resources", {}).get(owner, ())
        for operation in repo.keys() - metadata - {"owner"}:
            targets = repo[operation]
            if (operation not in operations or not isinstance(targets, list) or not targets
                    or any(not isinstance(t, str) or t not in resources for t in targets)):
                yield f"policy.json: invalid {owner} access in {module} for {operation}"
        if module not in suppliers and not metadata.intersection(repo):
            continue
        schema = repo.get("identifier_schema")
        arguments = repo.get("table_arguments")
        kinds = suppliers.get(module)
        if (not isinstance(schema, str) or not schema.isidentifier()
                or policy.get("schema_owners", {}).get(schema) != owner
                or not isinstance(kinds, dict) or not kinds or not repo.get("select")):
            yield f"policy.json: invalid identifier_schema in {module}"
        if (not isinstance(arguments, dict) or not arguments
                or any(not re.fullmatch(r"PostgresRepository\.[A-Za-z_]\w*", scope)
                       or arg not in ("kind", "child") for scope, arg in arguments.items())):
            yield f"policy.json: invalid table_arguments in {module}"


def identifier_paths(name, path, src, policy, errors):
    repo = policy.get("repositories", {}).get(name, {})
    if "identifier_schema" not in repo:
        return
    schema = repo["identifier_schema"]
    kinds = policy["sources"][name]["_PARENT"]["value"]
    if (policy["schema_owners"].get(schema) != repo["owner"]
            or {f"{schema}.{kind}" for kind in kinds} != set(repo["select"])):
        errors.append(f"{path}:1: inconsistent identifier authority for {schema}")

    def matches(node, expression):
        return ast.dump(node) == ast.dump(ast.parse(expression, mode="eval").body)

    helpers = [f for f in src.tree.body if isinstance(f, ast.FunctionDef) and f.name == "_table"]
    expected = f"sql.Identifier({schema!r}, kind)"
    if len(helpers) != 1:
        errors.append(f"{path}:1: expected one _table supplier")
    else:
        helper = helpers[0]
        body = helper.body
        if not (len(body) == 2 and isinstance(body[0], ast.If)
                and matches(body[0].test, "kind not in _PARENT")
                and not body[0].orelse and len(body[0].body) == 1
                and isinstance(body[0].body[0], ast.Raise)
                and isinstance(body[1], ast.Return) and body[1].value
                and matches(body[1].value, expected)):
            errors.append(f"{path}:{helper.lineno}: changed {schema} identifier or kind guard in _table")

    pending = dict(repo["table_arguments"])
    for node in ast.walk(src.tree):
        if not isinstance(node, ast.Call):
            continue
        scope = src.consumer(node)
        if getattr(node.func, "attr", "") == "Identifier":
            allowed = {"_table": expected, "PostgresRepository.update": "sql.Identifier(name)",
                       "PostgresRepository.references": 'sql.Identifier(f"{parent}_id")'}
            if scope not in allowed or not matches(node, allowed[scope]):
                errors.append(f"{path}:{node.lineno}: unknown identifier in {scope}")
        if getattr(node.func, "attr", "") != "format":
            continue
        template = node.func.value
        if not isinstance(template, ast.Call) or not template.args:
            continue
        literal = getattr(template.args[0], "value", None)
        if not isinstance(literal, str) or not re.search(r"\b(?:FROM|UPDATE|INTO)\s+\{\}", literal, re.I):
            continue
        argument = pending.pop(scope, None)
        if (not argument or not node.args or not matches(node.args[0], f"_table({argument})")
                or not matches(template.func, "sql.SQL")):
            errors.append(f"{path}:{node.lineno}: changed table argument in {scope}")
    for scope in pending:
        errors.append(f"{path}:1: missing table argument in {scope}")


def loader_arguments(name, path, src, policy, errors):
    loaders = policy.get("loader_arguments", {})
    if not loaders:
        return
    aliases = {key: key for key in loaders}
    for n in ast.walk(src.tree):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                if a.name in loaders:
                    aliases[a.asname or a.name] = a.name
    for call in ast.walk(src.tree):
        if not isinstance(call, ast.Call):
            continue
        key = aliases.get(call.func.id) if isinstance(call.func, ast.Name) else getattr(call.func, "attr", None)
        if key not in loaders:
            continue
        spec = loaders[key]
        index = spec["position"]
        values = list(call.args[index:index+1])
        values.extend(k.value for k in call.keywords if k.arg == spec["parameter"])
        expanded = any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)
        if not expanded and not values:
            continue
        if not expanded and len(values) == 1:
            value = values[0]
            if "package" in spec and isinstance(value, ast.Constant) and value.value == spec["package"]:
                continue
            # supplier_paths also checks the loop and the exact invocation.
            if (name == spec.get("module") and src.consumer(call) == spec.get("scope")
                    and isinstance(value, ast.Name) and value.id == spec.get("binding")
                    and isinstance(call.func, ast.Name) and call.func.id == key):
                continue
        errors.append(f"{path}:{call.lineno}: unapproved {key} {spec['parameter']} in {src.consumer(call)}")


def reference_scopes(src, node):
    """Defaults and decorators run outside the function they define."""
    child = node
    deferred = False
    while child in src.parents:
        parent = src.parents[child]
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            body = child is parent.body if isinstance(parent, ast.Lambda) else child in parent.body
            if body:
                yield parent, deferred
                deferred = True
        elif isinstance(parent, ast.Module) or (isinstance(parent, ast.ClassDef) and not deferred):
            yield parent, deferred
        child = parent


def foreign_uses(src, restricted):
    # Bind the actual imported alias in its enclosing scope. A parameter or
    # assignment in a nearer scope hides the outer implementation reference.
    bindings = defaultdict(list)
    for n in ast.walk(src.tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for alias in n.names:
                key = alias.asname or (alias.name.split(".")[0] if isinstance(n, ast.Import) else alias.name)
                bindings[next(src.scopes(n)), key].append((n.lineno, restricted.get(alias)))
        elif isinstance(n, ast.arg):
            bindings[next(src.scopes(n)), n.arg].append((0, None))
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            bindings[next(src.scopes(n)), n.id].append((n.lineno, None))
    for n in ast.walk(src.tree):
        if not isinstance(n, ast.Name) or not isinstance(n.ctx, ast.Load):
            continue
        for scope, deferred in reference_scopes(src, n):
            choices = bindings.get((scope, n.id))
            if not choices:
                continue
            _, binding = max((v for v in choices if deferred or v[0] <= n.lineno), key=lambda v: v[0], default=(0, None))
            if binding:
                dest, symbol, owner = binding
                attr = n
                while isinstance(src.parents.get(attr), ast.Attribute) and src.parents[attr].value is attr:
                    attr = src.parents[attr]
                parent = src.parents.get(attr)
                suffix = "()" if isinstance(parent, ast.Call) and parent.func is attr else ""
                yield n, owner, f"{dest}:{symbol}:{src.segment(attr)}{suffix}"
            break


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate declaration {key}")
        result[key] = value
    return result


def sql_fingerprint(site):
    """Decode the twelve displayed octets to the scanner's 96-bit hex key."""
    if not isinstance(site, str) or not re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){11}", site):
        raise ValueError(f"invalid SQL fingerprint {site!r}")
    return site.replace(":", "")


def load(path):
    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    data = expand(raw, path.parent)
    if path.name == "exceptions.json":
        for row in data:
            if row["rule"] == "sql":
                row["site"] = sql_fingerprint(row["site"])
    return data


def cycles(graph):
    """Return edges within strongly connected components, including self imports."""
    order, low, stack, active = {}, {}, [], set()
    cyclic = set()

    def visit(vertex):
        order[vertex] = low[vertex] = len(order)
        stack.append(vertex)
        active.add(vertex)
        for child in graph[vertex]:
            if child not in order:
                visit(child)
                low[vertex] = min(low[vertex], low[child])
            elif child in active:
                low[vertex] = min(low[vertex], order[child])
        if low[vertex] == order[vertex]:
            component = set()
            while vertex not in component:
                item = stack.pop()
                component.add(item)
                active.remove(item)
            for item in component:
                cyclic.update((item, dep) for dep in graph[item] & component)

    for name in graph:
        if name not in order:
            visit(name)
    return cyclic


def migration_sites(lines):
    fragment = []
    for number, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text or text.startswith("--"):
            continue
        if not fragment:
            start = number
        fragment.append(text + "\n")
        if ";" in text:
            yield start, "".join(fragment)
            fragment.clear()
    if fragment:
        yield start, "".join(fragment)


def descriptor(path, tree, policy, errors):
    plugin = path.split("/")[-2]
    bindings = {}
    meta = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for key in node.targets:
                if isinstance(key, ast.Name) and key.id.endswith("_MODULE"):
                    if key.id in bindings:
                        errors.append(f"{path}:{node.lineno}: duplicate binding {key.id}")
                    bindings[key.id] = getattr(node.value, "value", None)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ModuleMeta":
            meta.append(node)
    if bindings != policy["bindings"].get(plugin):
        errors.append(f"{path}:1: undeclared plugin module binding {bindings}")
    if len(meta) != 1:
        errors.append(f"{path}:1: expected one ModuleMeta for {plugin}")
        return
    node = meta[0]
    fields = {k.arg: k.value for k in node.keywords}
    try:
        name = ast.literal_eval(fields["name"])
        deps = ast.literal_eval(fields["depends"]) if "depends" in fields else ()
    except (KeyError, ValueError, TypeError):
        name, deps = None, None
    if (node.args or None in fields or name != plugin or not isinstance(deps, tuple)
            or list(deps) != policy["plugins"].get(plugin)):
        errors.append(f"{path}:{node.lineno}: undeclared or dynamic plugin dependencies for {plugin}")


def imports(path, tree, module, modules, errors):
    package = module if path.endswith("/__init__.py") else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        plain = isinstance(node, ast.Import)
        if not plain:
            parts = package.split(".")
            if node.level > len(parts):
                errors.append(f"{path}:{node.lineno}: import outside Hub")
                continue
            prefix = parts[:len(parts) + 1 - node.level] if node.level else []
            base = ".".join(prefix + ([node.module] if node.module else []))
        for alias in node.names:
            parent = alias.name if plain else base
            child = parent if plain else parent + "." + alias.name
            dest = child if child in modules else parent
            if dest in modules:
                yield node, alias, dest, parent, "import" if plain else "from"
            elif parent.split(".")[0] == "spoolwarden":
                errors.append(f"{path}:{node.lineno}: undeclared internal module {parent}")


def check(root, policy, exceptions):
    if not isinstance(exceptions, list):
        raise ValueError("expected a list of legacy sites")
    owners = policy["owners"]
    directions = policy["directions"]
    errors = []
    known = defaultdict(list)
    for row in exceptions:
        if (not row["risk"].strip() or row["priority"] not in {"P1", "P2", "P3"}
                or row["line"] < 1 or row["column"] < 1):
            raise ValueError(f"invalid exception {row}")
        key = (row["file"], row["column"], row["owners"], row["rule"], row["site"], row.get("consumer", "<module>"))
        if row["line"] in known[key]:
            raise ValueError(f"duplicate exception {row}")
        known[key].append(row["line"])

    def report(path, line, column, target, rule, site, consumer="<module>"):
        pair = owners[path] + ">" + target
        key = (path, column, pair, rule, site, consumer)
        # Keep historical line numbers for review. A shifted anchor consumes
        # exactly one occurrence, never a whole module pair or matching glob.
        if known.get(key):
            if line in known[key]:
                known[key].remove(line)
            else:
                known[key].pop()
        else:
            errors.append(f"{path}:{line}:{column}: {rule} {pair} {site} in {consumer}")

    files = {}
    for source in (root / ROOT).rglob("*"):
        path = source.relative_to(root).as_posix()
        if source.is_symlink():
            errors.append(f"{path}:1: redirected production path")
        elif source.suffix in {".py", ".sql"} and source.is_file():
            if owners.get(path) not in directions:
                errors.append(f"{path}:1: undeclared owner")
            else:
                files[path] = source
    if not files:
        errors.append(f"{ROOT}:1: missing Hub sources")
    for path in owners.keys() - files.keys():
        errors.append(f"{path}:1: stale owner")
    modules = {}
    for path in files:
        if path.endswith(".py"):
            name = path[7:-3].replace("/", ".").removesuffix(".__init__")
            if name in modules:
                errors.append(f"{path}:1: ambiguous module {name}")
            modules[name] = path
    for name, providers in directions.items():
        if not isinstance(providers, list) or set(providers) - directions.keys():
            errors.append(f"policy.json: undeclared provider for {name}")
    for module, symbols in policy["exports"].items():
        if module not in modules or not isinstance(symbols, list) or "*" in symbols:
            errors.append(f"policy.json: invalid public surface {module}")
    for declared in ("sources", "repositories", "flows"):
        for missing in policy.get(declared, {}).keys() - modules.keys():
            errors.append(f"policy.json: missing {declared} module {missing}")
    invalid = list(repository_errors(policy))
    if invalid:
        return sorted(errors + invalid)
    plugins = policy["plugins"]
    plugin_graph = {}
    for plugin, dependencies in plugins.items():
        path = f"{ROOT}/plugins/{plugin}/plugin.py"
        if path not in files or set(dependencies) - plugins.keys() - {"server"}:
            errors.append(f"{path}:1: missing plugin or undeclared dependency")
        plugin_graph[plugin] = set(dependencies) & plugins.keys()
        for target in policy["bindings"][plugin].values():
            if target not in modules:
                errors.append(f"{path}:1: missing plugin module {target}")
    for caller, callee in cycles(plugin_graph):
        errors.append(f"{ROOT}/plugins/{caller}/plugin.py:1: plugin cycle to {callee}")
    graph = {name: set() for name in modules}
    sites = []
    for path, source in files.items():
        text = source.read_text(encoding="utf-8-sig")
        if path.endswith(".sql"):
            for line, fragment in migration_sites(text.split("\n")):
                digest = hashlib.sha256(fragment.encode()).hexdigest()[:24]
                report(path, line, 1, "Data", "sql", digest)
            continue
        name = path[7:-3].replace("/", ".").removesuffix(".__init__")
        src = Source(text, path)
        tree = src.tree
        if path.startswith(ROOT + "/plugins/") and path.endswith("/plugin.py"):
            descriptor(path, tree, policy, errors)
        for missing in set(policy["exports"].get(name, ())) - set(public_names(tree)):
            errors.append(f"{path}:1: missing public symbol {missing}")
        actual_sources(name, path, src, modules, policy, errors)
        supplier_paths(name, path, src, policy, errors)
        identifier_paths(name, path, src, policy, errors)
        loader_arguments(name, path, src, policy, errors)
        dynamic = DYNAMIC.copy()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                dynamic.update(a.asname or a.name for a in node.names if a.name in DYNAMIC)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (getattr(func, "attr", None) in DYNAMIC or getattr(func, "id", None) in dynamic
                        or (isinstance(func, ast.Call) and getattr(func.func, "id", None) == "getattr"
                            and len(func.args) >= 2 and getattr(func.args[1], "value", None) in DYNAMIC)):
                    owner = {"spoolwarden.updates": "Bridge", "spoolwarden.inventory_migration": "Inventory"}
                    report(path, node.lineno, node.col_offset+1, owner.get(name, "Core"),
                           "dynamic", src.segment(node), src.consumer(node))
        restricted = {}
        for node, alias, dest, base, form in imports(path, tree, name, modules, errors):
            graph[name].add(dest)
            sender, target = owners[path], owners[modules[dest]]
            reasons = []
            symbol = alias.name
            bound = alias.asname or (symbol.split(".")[0] if form == "import" else symbol)
            if sender != target:
                if target not in directions[sender]:
                    reasons.append("direction")
                if form != "from" or base != dest or symbol not in policy["exports"].get(dest, ()):
                    reasons.append("owner-bypass" if target == "Data" or STORAGE.match(dest) else "private")
                if reasons:
                    restricted[alias] = dest, symbol, target
            site = f"{form}:{base}:{symbol}:{dest} as {bound}"
            sites.append((name, dest, node.lineno, node.col_offset+1, site, src.consumer(node), reasons))
        for node, owner, site in foreign_uses(src, restricted):
            report(path, node.lineno, node.col_offset+1, owner, "private-use", site, src.consumer(node))
        for node, owner, site in sql_references(src, name, policy):
            report(path, node.lineno, node.col_offset+1, owner, "sql", site, src.consumer(node))

    cyclic = cycles(graph)
    for name, dest, line, column, site, consumer, reasons in sites:
        if (name, dest) in cyclic:
            reasons.append("cycle")
        if reasons:
            report(modules[name], line, column, owners[modules[dest]], "+".join(reasons), site, consumer)
    for (path, column, pair, rule, site, consumer), remaining in known.items():
        for line in remaining:
            errors.append(f"{path}:{line}:{column}: stale exception {rule} {pair} in {consumer} {site}")
    return sorted(errors)


if __name__ == "__main__":
    sys.setrecursionlimit(10000)
    findings = check(Path.cwd(), load(POLICY / "policy.json"), load(POLICY / "exceptions.json"))
    for finding in findings:
        print(finding, file=sys.stderr)
    sys.exit(bool(findings))
