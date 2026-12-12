"""Server wave 3, auth group: no live database function calls md5(), which a FIPS PostgreSQL build refuses; the
production usage link keys its event with SHA-256 instead (RTA-X0136)."""
from __future__ import annotations

import hashlib
import json
import re
from time import time

from spoolwarden.enterprise.store import migrate

# a function header, up to its parameter list
HEADER = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)\s*\(", re.I)
MD5_CALL = re.compile(r"\bmd5\s*\(", re.I)   # a call of PostgreSQL's md5()


def _arg_count(text: str, start: int) -> tuple[int, int]:
    """The number of top-level arguments of the parameter list opening at `start`, and the index after it."""
    depth, count, seen = 0, 0, False
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return (count + 1 if seen else 0), i + 1
        elif ch == "," and depth == 1:
            count += 1
        elif not ch.isspace() and depth >= 1:
            seen = True
    raise ValueError("unclosed parameter list")


def _live_bodies() -> dict[tuple[str, int], tuple[str, str]]:
    """Each function's last definition over the migrations in order: (name, argument count) -> (file, body)."""
    live = {}
    for path in sorted(migrate.MIGRATIONS_DIR.glob("*.sql")):
        sql = re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))
        for m in HEADER.finditer(sql):
            n, after = _arg_count(sql, m.end() - 1)
            open_q = sql.index("$$", after)
            body = sql[open_q + 2:sql.index("$$", open_q + 2)]
            live[(m.group(1).lower(), n)] = (path.name, body)
    return live


def test_x0136_no_live_function_calls_md5():
    calls = sorted(f"{name}/{n} ({file})" for (name, n), (file, body) in _live_bodies().items() if MD5_CALL.search(body))
    assert calls == []


def test_x0136_the_ingest_function_is_found_by_the_scan():
    assert ("api.production_ingest_observation", 11) in _live_bodies()


def test_x0136_the_migrated_database_has_no_md5_function_and_keys_usage_by_sha256(pg_store, pg_role_conn):
    from test_enterprise_pg_external_runs import _profile, _sample

    from spoolwarden.enterprise.store.repos import production_runs

    owner = pg_role_conn("sw_owner", autocommit=True)
    found = owner.execute(
        "SELECT n.nspname||'.'||p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND p.prolang <> 13 "
        "AND regexp_replace(p.prosrc, '--[^\\n]*', '', 'g') ~* '\\mmd5\\s*\\('").fetchall()   # comments aside
    assert found == []
    _profile(owner, "printer-A", "owner-A")
    writer = pg_store["service"].write
    with writer.task("production_ingest") as tx:
        (printer, generation, epoch), = production_runs.targets(tx, "")
    start = int(time()) - 60
    refs = [{"id": "private-meter", "run": "private-job", "at": start + 1}]
    _sample(writer, printer, epoch, start, "printing", refs=refs)
    _sample(writer, printer, epoch, start + 2, "printing", refs=refs)      # the same receipt again: no second link
    keys = [k for (k,) in owner.execute(
        "SELECT source_key FROM production.private_event WHERE kind='usage.linked'").fetchall()]
    text = owner.execute("SELECT jsonb_build_array(%s::text,%s::bigint,'klipper'::text,'private-meter'::text)::text",
                         (printer, generation)).fetchone()[0]
    assert keys == [hashlib.sha256(text.encode("utf-8")).hexdigest()]
    assert json.loads(text)[0] == printer
