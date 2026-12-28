"""Proving tests for the automated Enterprise PostgreSQL restore drill (store/drill.py).

Verifies that:
- ``drill.py`` contains zero SQL of its own and calls ``restore.run(...)`` directly;
- ``drill.run_drill()`` boots a throwaway cluster, runs ``restore.run``, compares counts
  allowing never-wider removals, verifies the audit chain, self-check, and 5 RLS samples,
  tears down the throwaway cluster, persists ``last_result()``, and records consecutive
  failures cleanly.
"""
from __future__ import annotations

import ast
import hashlib
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

import sw_leftovers
import sw_pg
from spoolwarden.enterprise.store import drill, restore

ROOT = Path(__file__).resolve().parents[2]
DRILL_SRC = ROOT / "server" / "spoolwarden" / "enterprise" / "store" / "drill.py"

_SQL_KEYWORD_RE = re.compile(
    r"\b(?:SELECT|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|CREATE\s+(?:TABLE|SCHEMA|INDEX|POLICY|VIEW|FUNCTION)|"
    r"DROP\s+(?:TABLE|SCHEMA)|ALTER\s+(?:TABLE|ROLE|DATABASE)|TRUNCATE\s+|GRANT\s+|REVOKE\s+|COPY\s+)\b",
    re.IGNORECASE,
)


def test_drill_module_has_zero_sql_and_calls_restore_run():
    src = DRILL_SRC.read_text(encoding="utf-8")
    tree = ast.parse(src)

    calls_restore_run = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("psycopg"), f"drill.py must not import {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("psycopg"), f"drill.py must not import from {mod}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr != "execute", "drill.py must not execute SQL directly"
            if (
                node.func.attr == "run"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "restore"
            ):
                calls_restore_run = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not _SQL_KEYWORD_RE.search(node.value), (
                f"drill.py contains SQL-like string literal: {node.value!r}"
            )

    assert calls_restore_run, "drill.py must invoke restore.run(...)"


def _seed_basic_state(conn) -> None:
    doc_text = "<enterprise-policy version='1'/>"
    doc_sha = hashlib.sha256(doc_text.encode("utf-8")).digest()
    phc = "$scrypt$ln=17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO policy.document ("
            "actor_type, actor_id, actor_name, reason, document, document_sha256, "
            "toggles_on, admins_local_only, password_max_age_days, "
            "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
            "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
            "manager_min_aal, admin_min_aal, audit_keep_days"
            ") VALUES ("
            "'cli', 'test', 'test', 'drill seed', %s, %s, ARRAY['multiuser_login','local_accounts'], false, 0, "
            "1800, 28800, 86400, 604800, 86400, 604800, 5, 1, 1, 400"
            ") RETURNING version",
            (doc_text, doc_sha),
        )
        ver = int(cur.fetchone()[0])
        for src in ("ldap", "saml", "oidc"):
            cur.execute(
                "INSERT INTO policy.source_setting (version, source, issuer, jit, default_role) "
                "VALUES (%s, %s, '', false, 'viewer')",
                (ver, src),
            )
        for uid, uname, role_id in (
            ("usr_drl0000000001", "admin_drill", "administrator"),
            ("usr_drl0000000002", "remove_me", "viewer"),
        ):
            cur.execute(
                "INSERT INTO identity.app_user (id, username, display_name, email, source, role_id, active) "
                "VALUES (%s, %s, %s, %s, 'local', %s, true)",
                (uid, uname, uname, f"{uname}@example.test", role_id),
            )
            cur.execute(
                "INSERT INTO identity.credential (user_id, type, state, name) "
                "VALUES (%s, 'password', 'active', 'primary') RETURNING id",
                (uid,),
            )
            cid = str(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO identity.credential_password (credential_id, type, phc) VALUES (%s, 'password', %s)",
                (cid, phc),
            )
    conn.commit()


def test_run_drill_end_to_end_never_wider_and_failure_counter(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch, request
):
    # not below tmp_path: the drill cluster's Unix socket path (<base>/spoolwarden-drill-<id>/sock/.s.PGSQL.5432)
    # must stay under 108 bytes, and on Windows initdb's restricted token cannot enter pytest's basetemp
    if sys.platform.startswith("win"):
        top = drill_tmp = sw_pg.pg_data_root("drill", tmp_path)
    else:
        top = sw_leftovers.own(tempfile.mkdtemp(prefix="fkdrill-"))   # holds the owner mark
        drill_tmp = top / "t"                                         # the drill's folder, empty when it is done
        drill_tmp.mkdir()
    request.addfinalizer(lambda: shutil.rmtree(top, ignore_errors=True))
    monkeypatch.setenv("FK_DRILL_TMP", str(drill_tmp))

    owner_conn = pg_role_conn("sw_owner")
    _seed_basic_state(owner_conn)

    # Take an older dump before deleting usr_drl0000000002 live.
    older_dump = tmp_path / "older.dump"
    # closed at once: sw_backup allows two connections (bootstrap.sql), and the fresh-dump drills below need both
    with pg_role_conn("sw_backup") as backup_conn:
        restore.dump_to_file(older_dump, conn=backup_conn)

    with owner_conn.cursor() as cur:
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_drl0000000002'")
    owner_conn.commit()

    # Run drill against the older dump: never-wider must remove usr_drl0000000002 in the throwaway cluster.
    res = drill.run_drill(dump_path=older_dump)
    assert res.ok is True, res.reason
    assert res.failures_in_a_row == 0
    assert res.removed_by_never_wider.get("identity.app_user", 0) == 1
    assert not restore.default_marker_path().exists()
    # Throwaway cluster directory must be cleaned up.
    assert list(drill_tmp.iterdir()) == []

    # last_result() round-trips persisted DrillResult.
    saved = drill.last_result()
    assert saved is not None
    assert saved.ok is True
    assert saved.failures_in_a_row == 0
    assert saved.removed_by_never_wider.get("identity.app_user", 0) == 1

    # Fresh dump drill (dump_path=None) also passes and writes enterprise.db_drill event.
    res2 = drill.run_drill()
    assert res2.ok is True, res2.reason
    assert res2.failures_in_a_row == 0
    with pg_role_conn("sw_owner") as check_conn, check_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.db_drill'")
        assert int(cur.fetchone()[0]) >= 2

    # Two consecutive failures escalate failures_in_a_row (1 -> 2), then a passing drill resets to 0.
    bad_dump = tmp_path / "missing.dump"
    f1 = drill.run_drill(dump_path=bad_dump)
    assert f1.ok is False and f1.failures_in_a_row == 1
    f2 = drill.run_drill(dump_path=bad_dump)
    assert f2.ok is False and f2.failures_in_a_row == 2
    saved_fail = drill.last_result()
    assert saved_fail is not None and saved_fail.ok is False and saved_fail.failures_in_a_row == 2

    rec = drill.run_drill()
    assert rec.ok is True and rec.failures_in_a_row == 0
