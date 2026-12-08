"""What a restore loads, carries and refuses: the table-of-contents allow-list and load-script check, the catalogs
the migrations seed, revocations, configuration secrets and replay caches, account columns and credentials, the
audit.restored chain values, disaster mode on request only, the step-2 crash window, the restore-pending row and
file everywhere the store opens, resume with --allow-wider, and the work files a finished restore leaves.
"""
from __future__ import annotations

import hashlib
import os
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import apply, backup, backup_crypt, config
from spoolwarden.apply import Action
from spoolwarden.enterprise.store import cluster, conninfo, drill, render, restore
from spoolwarden.enterprise.store.errors import RestorePendingError, StoreError, StoreUnavailable
from spoolwarden.enterprise.store.types import BackupSpec, DrillResult, RestoreResult

WINDOWS = sys.platform == "win32"
posix_only = pytest.mark.skipif(WINDOWS, reason="POSIX executables and modes")

PHC_A = "$scrypt$ln=17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
PHC_B = "$scrypt$ln=17,r=8,p=1$CCCCCCCCCCCCCCCCCCCCCC$DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD"


class _InjectedCrash(RuntimeError):
    """Simulated crash."""


# ---------------------------------------------------------------- helpers


def _ci(pg_cluster, pg_db: str, role: str = "sw_owner") -> str:
    return restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user=role)


def _alive(pid: int) -> bool:
    if WINDOWS:
        import ctypes

        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _release(conn, timeout: float = 30.0) -> None:
    """Close and wait for the server process: sw_owner and sw_backup allow two connections each (bootstrap.sql)."""
    pid = conn.info.backend_pid
    conn.close()
    deadline = time.monotonic() + timeout
    while _alive(pid):
        assert time.monotonic() < deadline
        time.sleep(0.05)


def _seed_policy(conn, *, toggles_on=("multiuser_login", "local_accounts")) -> int:
    """The policy, and `keeper`: a local built-in administrator in every dump and live database here, so a restore
    leaves an administrator who can sign in (the last-administrator rule refuses one that does not)."""
    doc = "<enterprise-policy version='1'/>"
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.app_user (id, username, display_name, email, source, role_id, active) "
            "VALUES ('usr_keeper00000001', 'keeper', 'keeper', 'keeper@example.test', 'local', 'administrator', true) "
            "ON CONFLICT (id) DO NOTHING"
        )
        cur.execute(
            "INSERT INTO policy.document ("
            "actor_type, actor_id, actor_name, reason, document, document_sha256, "
            "toggles_on, admins_local_only, password_max_age_days, "
            "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
            "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
            "manager_min_aal, admin_min_aal, audit_keep_days"
            ") VALUES ('cli', 'test', 'test', 'seed', %s, %s, %s, false, 0, "
            "1800, 28800, 86400, 604800, 86400, 604800, 5, 1, 1, 400) RETURNING version",
            (doc, hashlib.sha256(doc.encode()).digest(), list(toggles_on)),
        )
        ver = int(cur.fetchone()[0])
        for src in ("ldap", "saml", "oidc"):
            cur.execute(
                "INSERT INTO policy.source_setting (version, source, issuer, jit, default_role) "
                "VALUES (%s, %s, '', false, 'viewer')",
                (ver, src),
            )
    conn.commit()
    return ver


def _seed_user(conn, uid: str, username: str, role_id: str = "viewer", *, phc: str = PHC_A) -> str:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.app_user (id, username, display_name, email, source, role_id, active) "
            "VALUES (%s, %s, %s, %s, 'local', %s, true)",
            (uid, username, username, f"{username}@example.test", role_id),
        )
        cur.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) VALUES (%s, 'password', 'active', 'primary') "
            "RETURNING id",
            (uid,),
        )
        cred = str(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO identity.credential_password (credential_id, type, phc) VALUES (%s, 'password', %s)",
            (cred, phc),
        )
    conn.commit()
    return cred


def _mint_session(conn, uid: str, token: bytes) -> bytes:
    """A session row as the product stores it: the kit presents h1 = sha256(token) and the database keeps
    sha256(h1) (`api.session_*` / `ctx.begin_user`). Returns h1, what `ctx.begin_user` takes."""
    h1 = hashlib.sha256(token).digest()
    th = hashlib.sha256(h1).digest()
    now = datetime.now(timezone.utc)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO auth.session (token_hash, user_id, kind, auth_method, amr, aal, phishing_resistant, "
            "auth_time, expires_at, abs_expires_at, idle_s, sliding_s) "
            "VALUES (%s, %s, 'browser', 'local', ARRAY['pwd'], 1, false, %s, %s, %s, 3600, 0)",
            (th, uid, now, now + timedelta(hours=1), now + timedelta(hours=2)),
        )
    conn.commit()
    return h1


def _begin_user(pg_role_conn, token_hash: bytes):
    conn = pg_role_conn("sw_service_r")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, role_id FROM ctx.begin_user(%s)", (token_hash,))
            row = cur.fetchone()
        conn.rollback()
        return row
    finally:
        conn.close()


def _dump(pg_role_conn, path: Path) -> None:
    conn = pg_role_conn("sw_backup")
    restore.dump_to_file(path, conn=conn)
    _release(conn)


def _dump_with_data_of(pg_role_conn, path: Path, monkeypatch, tables: tuple[str, ...]) -> None:
    """A dump that also carries data for `tables` (the manifest leaves it out): what a crafted or older dump holds."""
    real = render.backup_spec()
    with monkeypatch.context() as m:
        m.setattr(render, "backup_spec", lambda: BackupSpec(
            schemas=real.schemas,
            exclude_table_data=tuple(t for t in real.exclude_table_data if t not in tables),
        ))
        _dump(pg_role_conn, path)


def _run(pg_cluster, pg_db, tmp_path, dump: Path | None, name: str, **kw) -> RestoreResult:
    ci = _ci(pg_cluster, pg_db)
    kw.setdefault("live_conninfo", ci)
    return restore.run(dump, target_conninfo=ci, marker_path=tmp_path / f"{name}.xml",
                       work_dir=tmp_path / f"work-{name}", **kw)


def _event_values(conn, kind: str) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT value_names, value_values FROM audit.event WHERE kind = %s ORDER BY id DESC LIMIT 1", (kind,)
        )
        names, vals = cur.fetchone()
    return dict(zip(names, vals))


# ---------------------------------------------------------------- RF-002: what a restore loads


def test_rf002_a_dump_carrying_session_data_is_refused_and_plants_no_administrator_session(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    """Reviewer B's proof: a dump that also carries auth.session data (schema-only) for a live administrator, with a
    token the attacker chose. The restore must refuse it, and that token must open no context."""
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf002admin00001", "boss", "administrator")
    token_hash = _mint_session(owner, "usr_rf002admin00001", b"attacker-chosen-token")
    assert _begin_user(pg_role_conn, token_hash) == ("usr_rf002admin00001", "administrator")   # the oracle works

    dump = tmp_path / "crafted.dump"
    _dump_with_data_of(pg_role_conn, dump, monkeypatch, ("auth.session",))
    with owner.cursor() as cur:
        cur.execute("DELETE FROM auth.session")
    owner.commit()
    _release(owner)

    with pytest.raises(StoreError, match="never loads"):
        _run(pg_cluster, pg_db, tmp_path, dump, "rf002")
    assert _begin_user(pg_role_conn, token_hash) is None
    assert not (tmp_path / "rf002.xml").exists()                # refused before step 0: nothing to resume
    assert not (tmp_path / "work-rf002").exists()
    from spoolwarden.enterprise.store import audit_spool

    spooled = [audit_spool._parse_spool_xml((audit_spool.spool_dir("root") / n).read_bytes())
               for n in audit_spool._list_spool_files(audit_spool.spool_dir("root"))]
    assert any(e["kind"] == "audit.restored" and e["data"].get("outcome") == "refused" for e in spooled), spooled
    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT username FROM identity.app_user ORDER BY username")
        assert [r[0] for r in cur.fetchall()] == ["boss", "keeper"]     # the database was not touched
    check.close()


def _append_to_copy_stmt(dump: Path, schema: str, table: str, sql_after: str, *, replace: bool = False) -> None:
    """Rewrite a custom-format archive (version 1.14 to 1.16) so the COPY statement of `schema.table`'s TABLE DATA
    entry carries `sql_after` behind it (or is `sql_after`, with `replace`), moving the data offsets: what a crafted
    dump holds."""
    data = bytearray(dump.read_bytes())
    assert data[:5] == b"PGDMP"
    vmaj, vmin = data[5], data[6]
    assert vmaj == 1 and 14 <= vmin <= 16, (vmaj, vmin)
    int_size, off_size = data[8], data[9]
    pos = 12                                   # magic, 3 version bytes, int and offset sizes, format, compression

    def rint() -> int:
        nonlocal pos
        sign = data[pos]
        val = int.from_bytes(data[pos + 1:pos + 1 + int_size], "little")
        pos += 1 + int_size
        return -val if sign else val

    def rstr() -> tuple[int, int, bytes | None]:
        nonlocal pos
        start = pos
        n = rint()
        if n < 0:
            return start, pos, None
        val = bytes(data[pos:pos + n])
        pos += n
        return start, pos, val

    for _ in range(7):
        rint()                                 # creation time
    for _ in range(3):
        rstr()                                 # database name, server and pg_dump versions
    offsets: list[int] = []
    span: tuple[int, int, bytes] | None = None
    for _ in range(rint()):
        rint(), rint()                         # dump id, has data
        rstr(), rstr()                         # table oid, oid
        tag = rstr()[2]
        desc = rstr()[2]
        rint()                                 # section
        rstr(), rstr()                         # definition, drop statement
        copy_span = rstr()
        namespace = rstr()[2]
        rstr(), rstr()                         # tablespace, table access method
        if vmin >= 16:
            rint()                             # relkind
        rstr(), rstr()                         # owner, "false"
        while rstr()[2] is not None:          # dependencies
            pass
        offsets.append(pos)
        pos += 1 + off_size
        if desc == b"TABLE DATA" and namespace == schema.encode() and tag == table.encode():
            span = copy_span[0], copy_span[1], copy_span[2] or b""
    assert span is not None, f"no TABLE DATA entry for {schema}.{table}"
    start, end, old = span
    new = sql_after.encode() if replace else old + sql_after.encode()
    enc = bytes([0]) + len(new).to_bytes(int_size, "little") + new
    delta = len(enc) - (end - start)
    out = bytearray(data[:start] + enc + data[end:])
    for off_pos in offsets:
        p = off_pos + (delta if off_pos >= end else 0)
        if out[p] == 2:                        # an offset that is set: the data moved by delta
            val = int.from_bytes(out[p + 1:p + 1 + off_size], "little") + delta
            out[p + 1:p + 1 + off_size] = val.to_bytes(off_size, "little")
    dump.write_bytes(bytes(out))
    sidecar = restore.manifest_sidecar_path(dump)
    if sidecar.exists():
        sidecar.unlink()                       # its checksum is of the honest archive


_PLANT_GRANT = "\nINSERT INTO ops.task_grant (process, task) VALUES ('service_r', 'signin');\n"


def _service_r_may_sign_in(pg_role_conn) -> bool:
    """Whether a `service_r -> signin` task grant exists (read as the owner: a failed restore leaves no ctx schema)."""
    owner = pg_role_conn("sw_owner")
    try:
        with owner.cursor() as cur:
            cur.execute("SELECT to_regclass('ops.task_grant')")
            if cur.fetchone()[0] is None:
                return False
            cur.execute("SELECT count(*) FROM ops.task_grant WHERE process = 'service_r' AND task = 'signin'")
            return int(cur.fetchone()[0]) > 0
    finally:
        owner.rollback()
        _release(owner)


def _crafted_dump(pg_cluster, pg_db, pg_role_conn, tmp_path, name: str) -> Path:
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, f"usr_{name}00000001"[:20], "alice")
    _release(owner)
    from spoolwarden.enterprise.store.restore import pg_dump_restore as restore_pg_dump
    dump = tmp_path / f"{name}.dump"
    _dump(pg_role_conn, dump)
    _append_to_copy_stmt(dump, "identity", "app_user", _PLANT_GRANT)
    listed = restore_pg_dump._verify_dump_toc(restore.find_pg_binary("pg_restore"), dump)   # still a valid archive
    assert any(" TABLE DATA identity app_user " in ln for ln in listed)
    assert not _service_r_may_sign_in(pg_role_conn)
    return dump


def test_rf002_rf042_sql_behind_an_entrys_copy_statement_never_runs(pg_cluster, pg_db, pg_role_conn, tmp_path):
    """The second refutation's proof: SQL appended to identity.app_user's COPY statement in the archive. It must be
    refused before anything changes, and must never run (no planted task grant)."""
    dump = _crafted_dump(pg_cluster, pg_db, pg_role_conn, tmp_path, "cs")
    with pytest.raises(StoreError, match="not a row of its columns"):
        _run(pg_cluster, pg_db, tmp_path, dump, "cs")
    assert not _service_r_may_sign_in(pg_role_conn)
    assert not (tmp_path / "cs.xml").exists() and not (tmp_path / "work-cs").exists()


def test_rf002_rf042_sql_behind_a_copy_statement_never_runs_on_resume(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    """The same archive swapped in for an unfinished restore's saved dump (marker checksum updated): `--resume`
    must not run it either."""
    crafted = _crafted_dump(pg_cluster, pg_db, pg_role_conn, tmp_path, "cr")
    honest = tmp_path / "honest.dump"
    _dump(pg_role_conn, honest)

    def boom(step_num: int, _rid: str) -> None:
        if step_num == 2:
            raise _InjectedCrash("crash after step 2")

    monkeypatch.setattr(restore, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        _run(pg_cluster, pg_db, tmp_path, honest, "cr")
    monkeypatch.setattr(restore, "_after_step_hook", None)
    marker = tmp_path / "cr.xml"
    saved = tmp_path / "work-cr" / "target.dump"
    old_sha = hashlib.sha256(saved.read_bytes()).hexdigest()
    saved.write_bytes(crafted.read_bytes())
    restore.manifest_sidecar_path(saved).unlink(missing_ok=True)
    marker.write_text(
        marker.read_text(encoding="utf-8").replace(old_sha, hashlib.sha256(saved.read_bytes()).hexdigest()),
        encoding="utf-8",
    )

    ci = _ci(pg_cluster, pg_db)
    with pytest.raises(StoreError, match="not a row of its columns"):
        restore.run(None, resume=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    assert not _service_r_may_sign_in(pg_role_conn)


def _viewer_grants(pg_role_conn) -> set[tuple[str, str, int]]:
    owner = pg_role_conn("sw_owner")
    try:
        with owner.cursor() as cur:
            cur.execute("SELECT scope, name, level FROM policy.role_grant WHERE role_id = 'viewer'")
            return {(str(s), str(n), int(lv)) for s, n, lv in cur.fetchall()}
    finally:
        owner.rollback()
        _release(owner)


def test_rf002_built_in_role_grants_never_come_from_a_dump(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    """The second refutation's proof: a dump whose policy.role_grant gives the built-in viewer every section at level
    2 (and a role it calls built-in that this Hub has not). The shipped rights stand, the difference is listed, and
    the never-wider preview names it."""
    shipped = _viewer_grants(pg_role_conn)
    assert shipped and max(lv for _s, _n, lv in shipped) < 2
    shipped_rows = sorted(shipped)
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rfbr0000000001", "watcher", "viewer")
    with owner.cursor() as cur:
        cur.execute("ALTER TABLE policy.role_grant DISABLE TRIGGER USER")
        cur.execute("ALTER TABLE policy.role DISABLE TRIGGER USER")
        cur.execute("UPDATE policy.role_grant SET level = 2 WHERE role_id = 'viewer'")
        cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES ('superops', 'Super', true, false)")
        cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('superops', 'section', 'enterprise', 2)"
        )
    owner.commit()
    dump = tmp_path / "roles.dump"
    _dump(pg_role_conn, dump)
    with owner.cursor() as cur:
        for scope, name, level in shipped_rows:
            cur.execute(
                "UPDATE policy.role_grant SET level = %s WHERE role_id = 'viewer' AND scope = %s AND name = %s",
                (level, scope, name),
            )
        cur.execute("DELETE FROM policy.role_grant WHERE role_id = 'superops'")
        cur.execute("DELETE FROM policy.role WHERE id = 'superops'")
        cur.execute("ALTER TABLE policy.role_grant ENABLE TRIGGER USER")
        cur.execute("ALTER TABLE policy.role ENABLE TRIGGER USER")
    owner.commit()
    _release(owner)
    assert _viewer_grants(pg_role_conn) == shipped

    res = _run(pg_cluster, pg_db, tmp_path, dump, "roles")
    assert res.ok and res.mode == "same_host"
    assert _viewer_grants(pg_role_conn) == shipped
    resets = sorted(c for c in res.role_changes if c.startswith("builtin_role_reset:"))
    assert resets == ["builtin_role_reset:superops", "builtin_role_reset:viewer"], resets
    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT count(*) FROM policy.role WHERE id = 'superops'")
        leftover = int(cur.fetchone()[0])
        cur.execute("SELECT admin_class FROM policy.role WHERE id = 'viewer'")
        assert cur.fetchone()[0] is False
    check.close()
    assert leftover == 0

    monkeypatch.setattr(drill, "_drill", lambda *a, **k: (
        DrillResult(ok=True, at=datetime.now(timezone.utc), duration_s=0.1, failures_in_a_row=0,
                    removed_by_never_wider={}, reason=""),
        res,
    ))
    _result, rows = drill.never_wider_preview(dump)
    assert any(r.startswith("built-in role viewer:") for r in rows), rows


def test_rf002_an_honest_dump_resets_no_built_in_role(pg_cluster, pg_db, pg_role_conn, tmp_path):
    """Only what grants anything is compared: an untouched dump (other timestamps and writers than the rows the
    migrations seed in step 2) reports no built-in role reset."""
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rfhn0000000001", "alice")
    _release(owner)
    time.sleep(1.1)                    # the seeded rows of the rebuild get other created/updated times
    dump = tmp_path / "honest.dump"
    _dump(pg_role_conn, dump)
    res = _run(pg_cluster, pg_db, tmp_path, dump, "honest")
    assert res.ok and res.mode == "same_host"
    assert not [c for c in res.role_changes if c.startswith("builtin_role_reset:")], res.role_changes


def _users(pg_role_conn) -> list[str]:
    owner = pg_role_conn("sw_owner")
    try:
        with owner.cursor() as cur:
            cur.execute("SELECT to_regclass('identity.app_user')")
            if cur.fetchone()[0] is None:
                return []
            cur.execute("SELECT username FROM identity.app_user ORDER BY username")
            return [str(r[0]) for r in cur.fetchall()]
    finally:
        owner.rollback()
        _release(owner)


@pytest.mark.parametrize("case", ["fewer_columns", "row_the_server_refuses"])
def test_rf002_a_dump_the_server_refuses_changes_nothing(pg_cluster, pg_db, pg_role_conn, tmp_path, case):
    """The second refutation's LOW: a COPY with fewer columns than the table, or a row of the right shape the server
    rejects. The restore fails without having changed the database, and leaves no marker or work files."""
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rfsr0000000001", "alice")
    with owner.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_catalog.pg_attribute WHERE attrelid = 'identity.app_user'::regclass "
                    "AND attnum > 0 AND NOT attisdropped AND attgenerated = ''")
        ncols = int(cur.fetchone()[0])
    owner.commit()
    _release(owner)
    dump = tmp_path / f"{case}.dump"
    _dump(pg_role_conn, dump)
    if case == "fewer_columns":
        _append_to_copy_stmt(dump, "audit", "condition", "COPY audit.condition (key) FROM stdin;\nk1\n", replace=True)
    else:
        _append_to_copy_stmt(dump, "identity", "app_user", "\t".join(["not-an-id"] * ncols) + "\n")

    with pytest.raises(StoreError):
        _run(pg_cluster, pg_db, tmp_path, dump, case)
    assert not (tmp_path / f"{case}.xml").exists()
    assert not (tmp_path / f"work-{case}").exists()
    assert not restore._has_restore_pending_row(_ci(pg_cluster, pg_db))
    assert _users(pg_role_conn) == ["alice", "keeper"]


def test_rf021_a_dump_with_an_unreadable_manifest_leaves_nothing_behind(pg_cluster, pg_db, pg_role_conn, tmp_path):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _release(owner)
    dump = tmp_path / "bad-manifest.dump"
    _dump(pg_role_conn, dump)
    restore.manifest_sidecar_path(dump).write_text("<not-xml", encoding="utf-8")
    with pytest.raises(StoreError):
        _run(pg_cluster, pg_db, tmp_path, dump, "badman")
    assert not (tmp_path / "work-badman").exists()
    assert not (tmp_path / "badman.xml").exists()


def _fake_pg_restore(tmp_path: Path, script: str) -> Path:
    body = tmp_path / "script.sql"
    body.write_text(script, encoding="utf-8")
    exe = tmp_path / "fake_pg_restore"
    exe.write_text(f"#!/bin/sh\ncat '{body}'\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


_HEAD = (
    "--\n-- PostgreSQL database dump\n--\n\n\\restrict abc123\n\n"
    "SET statement_timeout = 0;\nSET client_encoding = 'UTF8';\n"
    "SELECT pg_catalog.set_config('search_path', '', false);\nSET row_security = off;\n\n"
)
_COPY = "COPY identity.app_user (id, username) FROM stdin;\nusr_x\tbob\n\\.\n\n"


@posix_only
@pytest.mark.parametrize("script, ok", [
    (_HEAD + _COPY + "\\unrestrict abc123\n", True),
    (_HEAD + _COPY + "DROP TABLE audit.event;\n", False),                          # SQL beside the data
    (_HEAD + "COPY auth.session (id) FROM stdin;\n\\.\n", False),                    # data for another table
    (_HEAD + _COPY + _COPY, False),                                                 # the same table twice
    (_HEAD.replace("'UTF8'", "'SQL_ASCII'") + _COPY, False),                        # another encoding
    (_HEAD + "SET session_authorization = postgres;\n" + _COPY, False),
    (_HEAD + "COPY identity.app_user (id) FROM stdin;\nusr_x\n\\.\nGRANT ALL ON ALL TABLES IN SCHEMA identity TO PUBLIC;\n", False),
    (_HEAD, False),                                                                 # a listed table without its COPY
    ((_HEAD + _COPY + "\\unrestrict abc123\n").replace("\n", "\r\n"), True),     # CRLF line ends (pg_restore on Windows)
    (_HEAD + "COPY identity.app_user (id, username) FROM stdin;\nus\rr_x\tbob\n\\.\n", False),   # a bare CR in a row
    (_HEAD + "COPY identity.app_user (id, username) FROM stdin;\nusr_x\tbob\r\r\n\\.\n", False),  # CR before CRLF
    # SQL after a listed COPY statement, inside the entry's own COPY text: shown as a line before the data
    (_HEAD + "COPY identity.app_user (id, username) FROM stdin;\n"
     "INSERT INTO ops.task_grant (process, task) VALUES ('service_r', 'signin');\nusr_x\tbob\n\\.\n", False),
])
def test_rf002_the_load_script_holds_only_the_listed_copies(tmp_path, script, ok):
    from spoolwarden.enterprise.store.restore import pg_dump_restore as restore_pg_dump
    exe = _fake_pg_restore(tmp_path, script)
    listed = {("identity", "app_user")}
    if ok:
        restore_pg_dump._check_restore_script(exe, tmp_path / "x.dump", tmp_path / "l", listed)
    else:
        with pytest.raises(StoreError):
            restore_pg_dump._check_restore_script(exe, tmp_path / "x.dump", tmp_path / "l", listed)


def test_rf002_rows_in_a_schema_only_table_after_the_load_refuse_step_4(pg_db, pg_role_conn):
    from spoolwarden.enterprise.store.restore import steps as restore_steps
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf002so0000001", "alice")
    with owner.cursor() as cur:
        restore_steps._refuse_schema_only_rows(cur)                                  # nothing there: no refusal
    _mint_session(owner, "usr_rf002so0000001", b"t")
    with owner.cursor() as cur, pytest.raises(StoreError, match="auth.session"):
        restore_steps._refuse_schema_only_rows(cur)
    owner.rollback()


def test_rf002_the_data_tables_are_the_manifests_and_sessions_seals_and_codes_are_not(pg_db):
    loaded = restore.restore_data_tables()
    assert {"identity.app_user", "identity.credential", "audit.event", "auth.session_revocation"} <= loaded
    for never in ("auth.session", "auth.session_seal", "auth.seal_credential", "auth.pkce_code", "auth.code_grant",
                  "identity.enrol_code", "identity.helper_attempt", "ops.task_grant", "ops.task", "ops.process",
                  "identity.credential_type", "policy.function", "audit.kind", "ctx.key"):
        assert never not in loaded, never


# ---------------------------------------------------------------- RF-042: catalogs the migrations seed


def test_rf042_task_grants_and_credential_types_come_from_the_migrations_never_from_a_dump(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf042000000001", "alice")
    with owner.cursor() as cur:
        cur.execute("INSERT INTO ops.task_grant (process, task) VALUES ('service_r', 'signin')")
        cur.execute("UPDATE identity.credential_type SET roles = ARRAY['first', 'second'] WHERE id = 'password'")
    owner.commit()
    dump = tmp_path / "grants.dump"
    _dump_with_data_of(pg_role_conn, dump, monkeypatch, ("ops.task_grant", "identity.credential_type"))
    with owner.cursor() as cur:
        cur.execute("DELETE FROM ops.task_grant WHERE process = 'service_r' AND task = 'signin'")
        cur.execute("UPDATE identity.credential_type SET roles = ARRAY['first'] WHERE id = 'password'")
    owner.commit()
    _release(owner)

    assert _run(pg_cluster, pg_db, tmp_path, dump, "rf042").ok

    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT count(*) FROM ops.task_grant WHERE process = 'service_r' AND task = 'signin'")
        assert int(cur.fetchone()[0]) == 0
        cur.execute("SELECT roles FROM identity.credential_type WHERE id = 'password'")
        assert list(cur.fetchone()[0]) == ["first"]
    check.close()
    svc = pg_role_conn("sw_service_r")
    with svc.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('signin')")
        assert cur.fetchone()[0] is False
    svc.rollback()


# ---------------------------------------------------------------- RF-018 / RF-048: carried sets


def test_rf018_rf048_revocations_secrets_and_replay_caches_are_never_older_than_live(
    pg_cluster, pg_db, pg_role_conn, tmp_path
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf018000000001", "alice")
    with owner.cursor() as cur:
        cur.execute(
            "INSERT INTO policy.config_secret (name, value_enc, updated_by) VALUES ('ca_bundle', 'enc:v1:T0xEQ0E=', 't')"
        )
    owner.commit()
    dump = tmp_path / "carried.dump"
    _dump(pg_role_conn, dump)

    revoked_at = datetime.now(timezone.utc).replace(microsecond=0)
    with owner.cursor() as cur:
        cur.execute("INSERT INTO auth.session_revocation (subject, at) VALUES ('usr_rf018000000001', %s)", (revoked_at,))
        cur.execute("DELETE FROM policy.config_secret WHERE name = 'ca_bundle'")       # the CA removed after the backup
        cur.execute(
            "INSERT INTO federation.saml_assertion_seen (assertion_id, expires_at) VALUES ('_seen-after', %s)",
            (revoked_at + timedelta(hours=1),),
        )
    owner.commit()
    _release(owner)

    started = datetime.now(timezone.utc)
    assert _run(pg_cluster, pg_db, tmp_path, dump, "rf018").ok

    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT at FROM auth.session_revocation WHERE subject = 'usr_rf018000000001'")
        row = cur.fetchone()
        assert row is not None and row[0] >= revoked_at
        cur.execute("SELECT at FROM auth.session_revocation WHERE subject = '*'")
        star = cur.fetchone()
        assert star is not None and star[0] >= started - timedelta(seconds=5)
        cur.execute("SELECT count(*) FROM policy.config_secret WHERE name = 'ca_bundle'")
        assert int(cur.fetchone()[0]) == 0
        cur.execute("SELECT count(*) FROM federation.saml_assertion_seen WHERE assertion_id = '_seen-after'")
        assert int(cur.fetchone()[0]) == 1
    check.close()


# ---------------------------------------------------------------- RF-054: audit.restored ties the chains


def test_rf054_audit_restored_names_the_dump_head_the_live_head_and_the_erased_range(
    pg_cluster, pg_db, pg_role_conn, tmp_path
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf054000000001", "alice")
    dump = tmp_path / "chain.dump"
    _dump(pg_role_conn, dump)
    live_hash = hashlib.sha256(b"live head").digest()
    with owner.cursor() as cur:
        cur.execute("SELECT last_id FROM audit.chain_head WHERE singleton")
        dump_last = int(cur.fetchone()[0])
        cur.execute(
            "UPDATE audit.chain_head SET last_id = 500, chain_id = 480, chain_hash = %s WHERE singleton", (live_hash,)
        )
    owner.commit()
    _release(owner)

    assert _run(pg_cluster, pg_db, tmp_path, dump, "rf054").ok
    check = pg_role_conn("sw_owner")
    vals = _event_values(check, "audit.restored")
    check.close()
    assert vals["dump_last_id"] == str(dump_last)
    assert vals["live_last_id"] == "500" and vals["live_chain_id"] == "480"
    assert vals["live_chain_hash"] == live_hash.hex()
    assert len(vals["dump_chain_hash"]) == 64
    assert vals["erased_from_id"] == str(dump_last + 1) and vals["erased_to_id"] == "500"


# ---------------------------------------------------------------- RF-064 / RF-073: never-wider for accounts in both


def _accounts_after_the_backup(pg_cluster, pg_db, pg_role_conn, tmp_path, name: str) -> tuple[str, RestoreResult]:
    """alice (password + TOTP) and bob (disabled) in the dump; after it alice is renamed, given a helpdesk temporary
    password she must change and loses her TOTP, and bob is enabled again. Returns alice's TOTP id and the result."""
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_nw64000000001", "alice")
    _seed_user(owner, "usr_nw64000000002", "bob")
    with owner.cursor() as cur:
        cur.execute("UPDATE identity.app_user SET active = false, disabled_by = 'admin' WHERE id = 'usr_nw64000000002'")
        cur.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) VALUES ('usr_nw64000000001', 'totp', "
            "'active', 'phone') RETURNING id"
        )
        totp_cred = str(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO identity.credential_totp (credential_id, type, seed_enc) VALUES (%s, 'totp', 'enc:v2:QUJD')",
            (totp_cred,),
        )
    owner.commit()
    dump = tmp_path / f"{name}.dump"
    _dump(pg_role_conn, dump)
    with owner.cursor() as cur:
        cur.execute(
            "UPDATE identity.app_user SET username = 'alice2', must_change_password = true WHERE id = 'usr_nw64000000001'"
        )
        cur.execute(
            "UPDATE identity.credential_password SET phc = %s WHERE credential_id IN "
            "(SELECT id FROM identity.credential WHERE user_id = 'usr_nw64000000001' AND type = 'password')",
            (PHC_B,),
        )
        cur.execute("DELETE FROM identity.credential WHERE id = %s", (totp_cred,))
        cur.execute("UPDATE identity.app_user SET active = true WHERE id = 'usr_nw64000000002'")
    owner.commit()
    _release(owner)
    res = _run(pg_cluster, pg_db, tmp_path, dump, name)
    assert res.ok and res.mode == "same_host"
    return totp_cred, res


def test_rf073_the_live_credential_set_replaces_the_dumps_and_active_is_live_and_dump(
    pg_cluster, pg_db, pg_role_conn, tmp_path
):
    totp_cred, _res = _accounts_after_the_backup(pg_cluster, pg_db, pg_role_conn, tmp_path, "rf073")
    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute(
            "SELECT p.phc FROM identity.credential_password p JOIN identity.credential c ON c.id = p.credential_id "
            "WHERE c.user_id = 'usr_nw64000000001'"
        )
        assert [r[0] for r in cur.fetchall()] == [PHC_B]          # the password changed after the backup stands
        cur.execute("SELECT count(*) FROM identity.credential WHERE id = %s", (totp_cred,))
        assert int(cur.fetchone()[0]) == 0                        # the revoked factor does not return
        cur.execute("SELECT active FROM identity.app_user WHERE id = 'usr_nw64000000002'")
        assert cur.fetchone()[0] is False                         # active := live AND dump
    check.close()


def test_rf064_accounts_in_both_keep_their_live_name_and_must_change_flag(pg_cluster, pg_db, pg_role_conn, tmp_path):
    _totp, res = _accounts_after_the_backup(pg_cluster, pg_db, pg_role_conn, tmp_path, "rf064")
    assert "credentials_carried:alice2" in res.kept_live_keys and "account_carried:alice2" in res.kept_live_keys
    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT username, must_change_password FROM identity.app_user WHERE id = 'usr_nw64000000001'")
        assert cur.fetchone() == ("alice2", True)
    check.close()


# ---------------------------------------------------------------- RF-020 / RF-086: --allow-wider


def test_rf020_allow_wider_never_brings_back_a_rotated_scim_token(pg_cluster, pg_db, pg_role_conn, tmp_path):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf020000000001", "alice")
    h1, h2 = hashlib.sha256(b"scim-1").digest(), hashlib.sha256(b"scim-2").digest()
    with owner.cursor() as cur:
        cur.execute("INSERT INTO federation.scim_token (singleton, token_hash) VALUES (true, %s)", (h1,))
    owner.commit()
    dump = tmp_path / "scim.dump"
    _dump(pg_role_conn, dump)
    with owner.cursor() as cur:
        cur.execute("UPDATE federation.scim_token SET token_hash = %s WHERE singleton", (h2,))
    owner.commit()
    _release(owner)

    assert _run(pg_cluster, pg_db, tmp_path, dump, "rf020", allow_wider=True).ok
    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT token_hash FROM federation.scim_token WHERE singleton")
        assert bytes(cur.fetchone()[0]) == h2
    check.close()


def test_rf020_the_never_wider_run_names_rotated_keys_and_the_preview_lists_them(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf020b00000001", "alice")
    exp = datetime.now(timezone.utc) + timedelta(days=30)
    with owner.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.service_account (id, name, token_hash, role_id, owner_id, created_by, expires_at, "
            "active) VALUES ('sa_rf020000000001', 'bot', %s, 'operator', NULL, 'cli', %s, true)",
            (hashlib.sha256(b"old").digest(), exp),
        )
        cur.execute(
            "INSERT INTO identity.service_account_cidr (service_account_id, cidr) VALUES ('sa_rf020000000001', '10.0.0.0/8')"
        )
    owner.commit()
    dump = tmp_path / "keys.dump"
    _dump(pg_role_conn, dump)
    with owner.cursor() as cur:
        cur.execute("UPDATE identity.service_account SET token_hash = %s", (hashlib.sha256(b"new").digest(),))
        cur.execute("UPDATE identity.service_account_cidr SET cidr = '10.1.0.0/16'")
    owner.commit()
    _release(owner)

    res = _run(pg_cluster, pg_db, tmp_path, dump, "rf020b")
    assert "sa_key_carried:bot" in res.kept_live_keys
    assert "sa_cidrs_carried:bot" in res.kept_live_keys

    monkeypatch.setattr(drill, "_drill", lambda *a, **k: (
        DrillResult(ok=True, at=datetime.now(timezone.utc), duration_s=0.1, failures_in_a_row=0,
                    removed_by_never_wider={}, reason=""),
        res,
    ))
    _result, rows = drill.never_wider_preview(dump)
    text = "\n".join(rows)
    assert "service account bot: its key from the backup (rotated since)" in text
    assert "service account bot: its address limits from the backup" in text


def test_rf086_resume_takes_allow_wider_only_from_the_caller(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf086000000001", "alice")
    dump = tmp_path / "aw.dump"
    _dump(pg_role_conn, dump)
    _release(owner)

    def boom(step_num: int, _rid: str) -> None:
        if step_num == 3:
            raise _InjectedCrash("crash after step 3")

    monkeypatch.setattr(restore, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        _run(pg_cluster, pg_db, tmp_path, dump, "rf086", allow_wider=True)
    monkeypatch.setattr(restore, "_after_step_hook", None)

    ci = _ci(pg_cluster, pg_db)
    with pytest.raises(StoreError, match="--allow-wider"):
        restore.run(None, resume=True, target_conninfo=ci, live_conninfo=ci, marker_path=tmp_path / "rf086.xml")
    res = restore.run(None, resume=True, allow_wider=True, target_conninfo=ci, live_conninfo=ci,
                      marker_path=tmp_path / "rf086.xml")
    assert res.ok


def test_rf086_rf020_the_cli_resume_shows_the_preview_of_the_saved_dump_again(tmp_path, monkeypatch):
    from spoolwarden.enterprise import db_cli

    saved = tmp_path / "restore-x" / "target.dump"
    state = {"restore_id": "x", "step": "loaded", "dump_path": saved, "work_dir": saved.parent,
             "allow_wider": True, "disaster": False}
    monkeypatch.setattr(restore, "pending_marker", lambda *a, **k: state)
    monkeypatch.setattr(restore, "resume_live_state", lambda st, *a: saved.parent / "live.xml")
    previews: list[tuple] = []

    def preview(path, **kw):
        previews.append((path, kw))
        return SimpleNamespace(ok=True, reason=""), ("account bob (deleted since the backup)",), "cd" * 32

    monkeypatch.setattr(drill, "never_wider_preview_pinned", preview)
    ran: list[dict] = []
    monkeypatch.setattr(restore, "run", lambda dump, **kw: ran.append({"dump": dump, **kw}) or RestoreResult(
        ok=True, mode="same_host", restore_id="x", details="ok"))
    errs: list[str] = []

    # started with --allow-wider: a plain --resume is refused
    rc = db_cli._cmd_db_restore(SimpleNamespace(dump=None, allow_wider=False, resume=True, abandon=False,
                                                disaster=False, yes=True),
                                confirm=lambda *a, **k: None, err_line=errs.append)
    assert rc == 1 and not ran and "--allow-wider" in errs[-1]

    rc = db_cli._cmd_db_restore(SimpleNamespace(dump=str(tmp_path / "other.dump"), allow_wider=True, resume=True,
                                                abandon=False, disaster=False, yes=True),
                                confirm=lambda *a, **k: None, err_line=errs.append)
    assert rc == 0
    assert previews == [(saved, {"live_state_xml": saved.parent / "live.xml", "resuming": True})]
    assert ran and ran[0]["allow_wider"] is True and ran[0]["resume"] is True
    assert ran[0]["expect_sha256"] == "cd" * 32         # the resume restores only the dump the preview drilled


# ---------------------------------------------------------------- RF-028: disaster mode on request only


def test_rf028_an_unreadable_live_database_stops_the_restore_before_step_2(pg_cluster, pg_db, pg_role_conn, tmp_path):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf028000000001", "alice")
    exp = datetime.now(timezone.utc) + timedelta(days=30)
    with owner.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.service_account (id, name, token_hash, role_id, owner_id, created_by, expires_at, "
            "active) VALUES ('sa_rf028000000001', 'bot', %s, 'operator', NULL, 'cli', %s, true)",
            (hashlib.sha256(b"k").digest(), exp),
        )
    owner.commit()
    dump = tmp_path / "d.dump"
    _dump(pg_role_conn, dump)
    _release(owner)
    dead = restore.make_conninfo(host="/nonexistent-pg-socket", port=1, dbname="spoolwarden", user="sw_backup")

    with pytest.raises(StoreUnavailable):
        _run(pg_cluster, pg_db, tmp_path, dump, "rf028", live_conninfo=dead)
    assert not (tmp_path / "rf028.xml").exists()
    assert not restore._has_restore_pending_row(_ci(pg_cluster, pg_db))

    res = _run(pg_cluster, pg_db, tmp_path, dump, "rf028d", live_conninfo=dead, disaster=True)
    assert res.ok and res.mode == "disaster"
    check = pg_role_conn("sw_owner")
    with check.cursor() as cur:
        cur.execute("SELECT active FROM identity.service_account WHERE id = 'sa_rf028000000001'")
        assert cur.fetchone()[0] is False
    check.close()


# ---------------------------------------------------------------- RF-029 / RF-030: markers


def test_rf029_a_crash_after_step_2_commits_never_resumes_into_disaster_mode(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf029000000001", "alice")
    _seed_user(owner, "usr_rf029000000002", "deleted_later")
    dump = tmp_path / "w.dump"
    _dump(pg_role_conn, dump)
    with owner.cursor() as cur:
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_rf029000000002'")
    owner.commit()
    _release(owner)

    def boom(step_num: int, _rid: str) -> None:
        if step_num == 2:
            raise _InjectedCrash("crash after step 2")

    monkeypatch.setattr(restore, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        _run(pg_cluster, pg_db, tmp_path, dump, "rf029")
    monkeypatch.setattr(restore, "_after_step_hook", None)
    marker = tmp_path / "rf029.xml"
    # the state a crash between step 2's commit and the file's update leaves: file `started`, database row present
    marker.write_text(marker.read_text(encoding="utf-8").replace('step="schema"', 'step="started"'), encoding="utf-8")

    ci = _ci(pg_cluster, pg_db)
    res = restore.run(None, resume=True, target_conninfo=ci, live_conninfo=ci, marker_path=marker)
    assert res.ok and res.mode == "same_host"
    assert "deleted_later" in res.removed_accounts


def test_rf030_a_fresh_restore_refuses_while_the_database_marks_an_unfinished_one(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf030000000001", "alice")
    dump = tmp_path / "f.dump"
    _dump(pg_role_conn, dump)
    _release(owner)

    def boom(step_num: int, _rid: str) -> None:
        if step_num == 3:
            raise _InjectedCrash("crash after step 3")

    monkeypatch.setattr(restore, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        _run(pg_cluster, pg_db, tmp_path, dump, "rf030")
    monkeypatch.setattr(restore, "_after_step_hook", None)
    (tmp_path / "rf030.xml").unlink()            # the host marker lost (a zip swap took it)

    with pytest.raises(RestorePendingError):
        _run(pg_cluster, pg_db, tmp_path, dump, "rf030-again")


def test_rf030_a_zip_restore_waits_for_an_unfinished_database_restore(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    marker = conninfo.restore_pending_path()
    assert backup.bio.enterprise_restore_unfinished(True) == ""
    marker.parent.mkdir(parents=True)
    marker.write_text("<restore-pending restore_id='x' step='loaded'/>", encoding="utf-8")
    assert "has not finished" in backup.bio.enterprise_restore_unfinished(False)


# ---------------------------------------------------------------- RF-062 / RF-066 / RF-067: row and file


def _mark_row(pg_role_conn) -> None:
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        cur.execute(
            "INSERT INTO restore_state.restore_pending (singleton, restore_id, step, dump_sha256) "
            "VALUES (true, 'r1', 'schema', '\\x00'::bytea)"
        )
    owner.commit()
    _release(owner)


def test_rf062_open_pools_and_reused_connections_refuse_once_the_row_appears(pg_db, pg_role_conn):
    from spoolwarden.enterprise.store import pool

    cfg = conninfo.load_config()
    pooled = pool._PooledConnector(cfg, "service_r", pool.PoolSpec(pooled=True, max_size=2, timeout=2.0))
    single = pool._OnDemandConnector(cfg, "helper_w", pool.PoolSpec(pooled=False, max_size=1, timeout=2.0))
    pooled.open()
    try:
        with pooled.connection() as conn:
            conn.execute("SELECT 1")
        with single.connection() as conn:
            conn.execute("SELECT 1")
            conn.rollback()
        _mark_row(pg_role_conn)            # no host file: as a disaster-mode --abandon leaves it
        with pytest.raises(RestorePendingError):
            with pooled.connection():
                pass
        with pytest.raises(RestorePendingError):
            with single.connection():
                pass
    finally:
        pooled.close()
        single.close()


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root searches any folder")
def test_rf066_a_marker_path_that_cannot_be_searched_counts_as_present(tmp_path):
    locked = tmp_path / "enterprise"
    locked.mkdir()
    (locked / "restore-pending.xml").write_text("<restore-pending step='schema'/>", encoding="utf-8")
    locked.chmod(0)
    from spoolwarden.enterprise.store.restore import models as restore_models
    try:
        assert conninfo.read_restore_pending_file(locked / "restore-pending.xml") == ("", "unknown")
        assert restore_models._marker_present(locked / "restore-pending.xml")
    finally:
        locked.chmod(0o700)
    assert conninfo.read_restore_pending_file(tmp_path / "absent.xml") is None
    corrupt = tmp_path / "corrupt.xml"
    corrupt.write_bytes(b"<<not xml")
    assert conninfo.read_restore_pending_file(corrupt) == ("", "unknown")


def test_rf067_owner_jobs_and_the_drill_refuse_on_the_row_alone(pg_db, pg_role_conn):
    from spoolwarden.enterprise.store import admin_ops

    conn = admin_ops.open_owner_connection()
    conn.close()
    _mark_row(pg_role_conn)
    assert not conninfo.restore_pending_path().exists()
    with pytest.raises(RestorePendingError):
        admin_ops.open_owner_connection()
    res = drill.run_drill()
    assert res.ok is False and "has not finished" in res.reason


# ---------------------------------------------------------------- RF-021: work files


def test_rf021_a_finished_restore_leaves_no_plain_dump_or_live_state(pg_cluster, pg_db, pg_role_conn, tmp_path):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf021000000001", "alice")
    dump = tmp_path / "x.dump"
    _dump(pg_role_conn, dump)
    _release(owner)
    assert _run(pg_cluster, pg_db, tmp_path, dump, "rf021").ok
    wdir = tmp_path / "work-rf021"
    assert not wdir.exists() or not any(wdir.iterdir())


def test_rf021_a_kept_dump_is_sealed_with_the_backup_password_and_still_restores(
    pg_cluster, pg_db, pg_role_conn, tmp_path
):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf021b00000001", "alice")
    backup.write_password("a-long-backup-password")
    dump = tmp_path / "pre-migrate-4-5.dump"
    _dump(pg_role_conn, dump)
    _release(owner)
    sealed = restore.seal_dump_at_rest(dump)
    assert sealed.name == "pre-migrate-4-5.dump.enc" and backup_crypt.is_encrypted(sealed)
    assert not dump.exists()
    # the manifest sits where the drill (and --allow-wider's preview) look for it: beside the sealed file's name
    assert restore.manifest_sidecar_path(sealed).is_file()
    assert not restore.manifest_sidecar_path(dump).exists()
    assert _run(pg_cluster, pg_db, tmp_path, sealed, "rf021b").ok


def test_rf028_a_zip_restore_whose_database_step_changed_nothing_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    hint = backup.bio.enterprise_restore_next_step()
    assert "was not changed" in hint and "--resume" not in hint
    marker = conninfo.restore_pending_path()
    marker.parent.mkdir(parents=True)
    marker.write_text("<restore-pending restore_id='x' step='schema'/>", encoding="utf-8")
    hint = backup.bio.enterprise_restore_next_step()
    assert "--resume" in hint and "only root" in hint and "not from this page" in hint


# ---------------------------------------------------------------- RF-065: module off to on


def test_rf065_turning_the_module_on_ends_every_earlier_session(pg_db, pg_role_conn):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _seed_user(owner, "usr_rf065000000001", "alice")
    th = _mint_session(owner, "usr_rf065000000001", b"minted-before")
    assert _begin_user(pg_role_conn, th) is not None
    cluster.end_all_sessions(owner)
    owner.commit()
    assert _begin_user(pg_role_conn, th) is None
    with owner.cursor() as cur:
        cur.execute("SELECT count(*) FROM auth.session_revocation WHERE subject = '*'")
        assert int(cur.fetchone()[0]) == 1
    owner.close()


def test_rf065_only_the_off_to_on_apply_ends_sessions(tmp_path, monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    root = tmp_path / "root"
    ent = config.paths().etc / "enterprise"
    ent.mkdir(parents=True, exist_ok=True)
    (ent / "database.xml").write_text(
        '<enterprise-database version="1">\n  <server mode="remote" host="pg1" hostaddr="10.20.0.15" port="5432" '
        'dbname="sw" sslmode="verify-full" auth="cert"/>\n</enterprise-database>\n',
        encoding="utf-8",
    )
    import spoolwarden.enterprise.store as ent_store

    fake_remote = SimpleNamespace(render_remote_dropins=lambda cfg: {})
    monkeypatch.setitem(sys.modules, "spoolwarden.enterprise.store.remote", fake_remote)
    monkeypatch.setattr(ent_store, "remote", fake_remote, raising=False)
    calls: list[dict] = []
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: calls.append(kw) or (4, 0))
    run = lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr="")  # noqa: E731

    apply.execute([Action("enterprise_db", "on")], run=run, root=root)       # from off: no drop-in yet
    apply.execute([Action("enterprise_db", "on")], run=run, root=root)       # already on
    assert [c.get("end_sessions") for c in calls] == [True, False]
