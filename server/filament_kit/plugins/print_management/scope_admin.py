"""Root-reviewed replacements of the production scope policy."""
import json
from pathlib import Path


# Dependency order and exact public JSON fields for the four policy inventories.
_INVENTORIES = {
    "domains": ("scope_domain", ("department_key", "site_key", "project_scope"), 3),
    "projects": ("scope_project_map", ("owner_id", "project_key", "department_key", "site_key", "project_scope"), 2),
    "pools": ("scope_pool_map", ("owner_id", "project_key", "pool_id", "pool_scope"), 3),
    "memberships": ("scope_membership", ("user_id", "department_key", "site_key", "project_scope", "pool_scope"), 5),
}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate scope policy key")
    return obj


def read_policy(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("scope policy exceeds 4 MiB")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or set(data) != {"enabled", *_INVENTORIES} or type(data["enabled"]) is not bool:
        raise ValueError("supply enabled, domains, projects, pools and memberships")
    rows = {}
    for name, (_table, columns, key_size) in _INVENTORIES.items():
        if not isinstance(data[name], list):
            raise ValueError(f"{name} must be an array")
        records = []
        keys = set()
        for item in data[name]:
            if not isinstance(item, dict) or set(item) != set(columns):
                raise ValueError(f"{name} requires exactly {', '.join(columns)}")
            for col in columns:
                value = item[col]
                if (not isinstance(value, str) or len(value) > 160 or value != value.strip()
                    or (value and not value.isprintable()) or value == "*"
                    or (not value and col not in {"project_key", "pool_scope"})
                    or (not value and name == "pools")):
                    raise ValueError(f"invalid {name}.{col}")
            record = tuple(item[col] for col in columns)
            if record[:key_size] in keys:
                raise ValueError(f"duplicate {name} mapping")
            keys.add(record[:key_size])
            records.append(record)
        rows[name] = records
    domains = set(rows["domains"])
    projects = {row[:2]: row[2:] for row in rows["projects"]}
    if not all(scope in domains for scope in projects.values()):
        raise ValueError("each project must reference an explicit domain")
    pool_scopes = set()
    for owner, project, _pool, scope in rows["pools"]:
        if (owner, project) not in projects:
            raise ValueError("each pool must reference an explicit project")
        pool_scopes.add((*projects[owner, project], scope))
    members = set(rows["memberships"])
    for user, dept, site, project, pool in members:
        if (dept, site, project) not in domains:
            raise ValueError("each member must reference an explicit domain")
        if pool and ((user, dept, site, project, "") not in members or (dept, site, project, pool) not in pool_scopes):
            raise ValueError("pool membership requires its mapped pool and explicit project membership")
    return data["enabled"], rows


def current(cur):
    from ...enterprise.store.repos import production_scope

    return production_scope.current(cur)


def replace(cur, expected, enabled, rows):
    from ...enterprise.store.repos import production_scope

    return production_scope.replace(cur, expected, enabled, rows, _INVENTORIES)


def command(args):
    from ... import output
    from ...cli import context
    from ...enterprise.store import StoreError, admin_ops
    from . import service

    if not context._require_root():
        return 1
    service.require_capability("core", during_drain=True)
    if (args.file is None) != (args.expected_revision is None):
        output.error("Supply both --file and --expected-revision to replace the entire scope policy.")
        return 1
    try:
        policy = read_policy(args.file) if args.file is not None else None
        with admin_ops.open_owner_connection() as conn, conn.transaction(), conn.cursor() as cur:
            result = current(cur) if policy is None else replace(cur, args.expected_revision, *policy)
    except ValueError as exc:
        output.error(str(exc))
        return 1
    except (OSError, StoreError):
        output.error("The scope policy file or Enterprise owner connection is unavailable.")
        return 1
    print(json.dumps(result))
    return 0
