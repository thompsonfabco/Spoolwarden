"""Proving tests for manifest-driven PG dump, 6-step crash-safe in-place restore,
the restore ordering rules, never-wider rules, disaster mode, backup password enforcement,
exclusions, B-05, B-07, install/backup.sh retention, and F-098/F-100/F-101/F-104.
"""
from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import stat
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_backup import native_inventory
from spoolwarden import backup, backup_crypt, config, perms
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.errors import RestorePendingError, StoreError
from spoolwarden.profiles import statexml

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = sys.platform == "win32"
posix_only = pytest.mark.skipif(WINDOWS, reason="POSIX links, owners, and descriptor-anchored fs checks")


class _InjectedCrash(RuntimeError):
    """Simulated crash injected after a numbered restore step."""


# ---------------------------------------------------------------- helpers for PG tests


def _conninfo(pg_cluster, pg_db: str, role: str = "sw_owner") -> str:
    return restore.make_conninfo(
        host=pg_cluster.connect_host,       # TCP loopback where the cluster has no Unix socket (Windows)
        port=pg_cluster.port,
        dbname=pg_db,
        user=role,
    )


def _backend_alive(pid: int) -> bool:
    if WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259                              # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)                                           # a zombie still answers: gone once reaped
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _release(conn, timeout: float = 30.0) -> None:
    """Close a connection of the test's and wait until its server process has exited.

    sw_owner and sw_backup allow two connections each (bootstrap.sql), and the server counts a closed connection
    until its process is gone. A restore uses both: each of its connections, closed, can still be exiting when it
    opens the next one (or starts pg_restore / pg_dump), so a connection of the test's, open or still exiting, would
    be a third (FATAL: too many connections for role). The wait is for the process itself, which leaves the
    server's count before it exits.
    """
    pid = conn.info.backend_pid
    conn.close()
    deadline = time.monotonic() + timeout
    while _backend_alive(pid):
        assert time.monotonic() < deadline, f"server process {pid} of a closed connection still runs after {timeout}s"
        time.sleep(0.05)


def _seed_policy(
    conn,
    *,
    toggles_on: list[str],
    admins_local_only: bool = False,
    device_roles: dict[str, str] | None = None,
    reason: str = "test seed",
) -> int:
    doc_text = "<enterprise-policy version='1'/>"
    doc_sha = hashlib.sha256(doc_text.encode("utf-8")).digest()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO policy.document ("
            "actor_type, actor_id, actor_name, reason, document, document_sha256, "
            "toggles_on, admins_local_only, password_max_age_days, "
            "browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
            "sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
            "manager_min_aal, admin_min_aal, audit_keep_days"
            ") VALUES ("
            "'cli', 'test', 'test', %s, %s, %s, %s, %s, 0, "
            "1800, 28800, 86400, 604800, 86400, 604800, 5, 1, 1, 400"
            ") RETURNING version",
            (reason, doc_text, doc_sha, toggles_on, admins_local_only),
        )
        ver = int(cur.fetchone()[0])
        for src in ("ldap", "saml", "oidc"):
            cur.execute(
                "INSERT INTO policy.source_setting (version, source, issuer, jit, default_role) "
                "VALUES (%s, %s, '', false, 'viewer')",
                (ver, src),
            )
        for kind, role_id in (device_roles or {}).items():
            cur.execute(
                "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, %s)",
                (ver, kind, role_id),
            )
    conn.commit()
    return ver


def _seed_local_user(conn, *, user_id: str, username: str, role_id: str = "viewer", active: bool = True) -> str:
    phc = "$scrypt$ln=17,r=8,p=1$AAAAAAAAAAAAAAAAAAAAAA$BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.app_user (id, username, display_name, email, source, role_id, active) "
            "VALUES (%s, %s, %s, %s, 'local', %s, %s)",
            (user_id, username, username, f"{username}@example.test", role_id, active),
        )
        cur.execute(
            "INSERT INTO identity.credential (user_id, type, state, name) "
            "VALUES (%s, 'password', 'active', 'primary') RETURNING id",
            (user_id,),
        )
        cred_id = str(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO identity.credential_password (credential_id, type, phc) VALUES (%s, 'password', %s)",
            (cred_id, phc),
        )
    conn.commit()
    return cred_id


def _seed_service_account(conn, *, sa_id: str, name: str, role_id: str, token_seed: bytes) -> bytes:
    token_hash = hashlib.sha256(token_seed).digest()
    exp = datetime.now(timezone.utc) + timedelta(days=30)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.service_account (id, name, token_hash, role_id, owner_id, created_by, expires_at, active) "
            "VALUES (%s, %s, %s, %s, NULL, 'cli', %s, true)",
            (sa_id, name, token_hash, role_id, exp),
        )
    conn.commit()
    return token_hash


def _dump_as_backup(pg_role_conn, dump_path: Path) -> None:
    """Dump as sw_backup and release the connection: the role allows two connections (bootstrap.sql), and a
    restore's pre-restore dump needs both of them (its snapshot connection and pg_dump)."""
    conn = pg_role_conn("sw_backup")
    restore.dump_to_file(dump_path, conn=conn)
    _release(conn)


# ---------------------------------------------------------------- PG dump & restore tests


def test_dump_to_file_manifest_driven_and_version_check(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    owner_conn = pg_role_conn("sw_owner")
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner_conn, user_id="usr_dump0000000001", username="alice", role_id="administrator")
    _seed_service_account(owner_conn, sa_id="sa_dump0000000001", name="bot1", role_id="operator", token_seed=b"k1")

    dump_path = tmp_path / "snap.dump"
    backup_conn = pg_role_conn("sw_backup")
    dm = restore.dump_to_file(dump_path, conn=backup_conn)

    assert dump_path.is_file()
    assert restore.manifest_sidecar_path(dump_path).is_file()
    assert dm.sha256 == hashlib.sha256(dump_path.read_bytes()).hexdigest()
    assert dm.pg_major >= 16
    assert dm.schema_version >= 4
    assert dm.row_counts["identity.app_user"] == 1
    assert dm.row_counts["identity.service_account"] == 1
    assert "auth.session" not in dm.row_counts
    assert "ctx.key" not in dm.row_counts
    assert "restore_state.restore_pending" not in dm.row_counts

    # Remote / older client version must be refused.
    monkeypatch.setattr(restore.pg_dump_restore, "_pg_tool_major", lambda _p: dm.pg_major - 1)
    with pytest.raises(StoreError, match="older than server major version"):
        restore.dump_to_file(tmp_path / "older.dump", conn=backup_conn)


@pytest.mark.parametrize("crash_step", [0, 1, 2, 3, 4])
def test_crash_after_every_step_leaves_store_closed_and_resume_completes(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch, crash_step
):
    owner_conn = pg_role_conn("sw_owner")
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner_conn, user_id="usr_crash00000001", username="alice", role_id="administrator")

    dump_path = tmp_path / "base.dump"
    _dump_as_backup(pg_role_conn, dump_path)
    _release(owner_conn)

    marker = tmp_path / "restore-pending.xml"
    wdir = tmp_path / f"work-{crash_step}"
    target_ci = _conninfo(pg_cluster, pg_db, "sw_owner")

    def boom(step_num: int, _rid: str) -> None:
        if step_num == crash_step:
            raise _InjectedCrash(f"crash after step {step_num}")

    monkeypatch.setattr(restore.models, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        restore.run(dump_path, target_conninfo=target_ci, live_conninfo=target_ci, marker_path=marker, work_dir=wdir)

    # Store must remain closed after crash at every step 0..4.
    assert marker.is_file()
    if crash_step in (2, 3):
        assert restore._has_restore_pending_row(target_ci)
    if crash_step == 4:
        assert not restore._has_restore_pending_row(target_ci)

    # A second fresh restore must refuse while marker exists.
    monkeypatch.setattr(restore.models, "_after_step_hook", None)
    with pytest.raises(RestorePendingError):
        restore.run(dump_path, target_conninfo=target_ci, live_conninfo=target_ci, marker_path=marker, work_dir=wdir)

    # --resume completes cleanly and reopens the store.
    res = restore.run(None, resume=True, target_conninfo=target_ci, live_conninfo=target_ci, marker_path=marker)
    assert res.ok is True
    assert not marker.exists()
    assert not restore._has_restore_pending_row(target_ci)


def test_abandon_after_step_2_and_step_3_restores_pre_restore_state(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    owner_conn = pg_role_conn("sw_owner")
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner_conn, user_id="usr_abn0000000001", username="alice", role_id="administrator")
    old_dump = tmp_path / "old.dump"
    _dump_as_backup(pg_role_conn, old_dump)

    # Add a live user after the backup so pre-restore state is distinguishable.
    _seed_local_user(owner_conn, user_id="usr_abn0000000002", username="bob", role_id="viewer")
    _release(owner_conn)

    marker = tmp_path / "restore-pending.xml"
    wdir = tmp_path / "work-abandon"
    target_ci = _conninfo(pg_cluster, pg_db, "sw_owner")

    def boom(step_num: int, _rid: str) -> None:
        if step_num == 2:
            raise _InjectedCrash("crash after step 2")

    monkeypatch.setattr(restore.models, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        restore.run(old_dump, target_conninfo=target_ci, live_conninfo=target_ci, marker_path=marker, work_dir=wdir)

    monkeypatch.setattr(restore.models, "_after_step_hook", None)
    res = restore.run(None, abandon=True, target_conninfo=target_ci, live_conninfo=target_ci, marker_path=marker)
    assert res.ok is True
    assert res.mode == "abandoned"
    assert not marker.exists()
    assert not restore._has_restore_pending_row(target_ci)

    # Pre-restore state (including bob) is back.
    check_conn = pg_role_conn("sw_owner")
    with check_conn.cursor() as cur:
        cur.execute("SELECT username FROM identity.app_user ORDER BY username")
        assert [r[0] for r in cur.fetchall()] == ["alice", "bob"]


def test_review3_4_abandon_in_disaster_mode_keeps_restore_pending_row_closed(
    pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch
):
    owner_conn = pg_role_conn("sw_owner")
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner_conn, user_id="usr_dis0000000001", username="alice", role_id="administrator")
    dump_path = tmp_path / "disaster.dump"
    _dump_as_backup(pg_role_conn, dump_path)
    _release(owner_conn)

    marker = tmp_path / "restore-pending.xml"
    wdir = tmp_path / "work-disaster-abandon"
    target_ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    dead_live_ci = restore.make_conninfo(host="/nonexistent-pg-socket", port=1, dbname="spoolwarden", user="sw_backup")

    def boom(step_num: int, _rid: str) -> None:
        if step_num == 2:
            raise _InjectedCrash("crash after step 2 in disaster mode")

    monkeypatch.setattr(restore.models, "_after_step_hook", boom)
    with pytest.raises(_InjectedCrash):
        restore.run(
            dump_path,
            disaster=True,
            target_conninfo=target_ci,
            live_conninfo=dead_live_ci,
            marker_path=marker,
            work_dir=wdir,
        )

    monkeypatch.setattr(restore.models, "_after_step_hook", None)
    res = restore.run(None, abandon=True, target_conninfo=target_ci, live_conninfo=dead_live_ci, marker_path=marker)
    assert res.ok is True
    assert res.mode == "abandoned"
    # Marker file is removed, while restore_state.restore_pending stays intact!
    assert not marker.exists()
    assert restore._has_restore_pending_row(target_ci)

    # A subsequent clean restore completes and clears restore_state.restore_pending.
    res2 = restore.run(
        dump_path,
        disaster=True,
        target_conninfo=target_ci,
        live_conninfo=dead_live_ci,
        marker_path=marker,
        work_dir=tmp_path / "work-disaster-clean",
    )
    assert res2.ok is True
    assert res2.mode == "disaster"
    assert not restore._has_restore_pending_row(target_ci)


def test_never_wider_strict_order_policy_roles_accounts_and_continuous_ids(
    pg_cluster, pg_db, pg_role_conn, tmp_path
):
    owner_conn = pg_role_conn("sw_owner")
    # Dump state: MFA off, admins_local_only=true, 3 accounts, 1 custom role, 1 SA, 1 SCIM token.
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts"], admins_local_only=True)
    with owner_conn.cursor() as cur:
        cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES ('custom_op', 'Custom Op', false, false)")
        cur.execute(
            "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('custom_op', 'section', 'spools', 2)"
        )
        cur.execute(
            "INSERT INTO identity.app_user (id, username, display_name, email, source, issuer, subject, role_id, active) "
            "VALUES ('usr_fed0000000001', 'sso_user', 'SSO', 'sso@example.test', 'oidc', 'https://idp', 'sub1', 'viewer', true)"
        )
        cur.execute(
            "INSERT INTO federation.scim_token (singleton, token_hash) VALUES (true, %s)",
            (hashlib.sha256(b"old-scim").digest(),),
        )
        cur.execute("SELECT ikey FROM ctx.key WHERE singleton")
        old_ctx_ikey = bytes(cur.fetchone()[0])
    owner_conn.commit()
    _seed_local_user(owner_conn, user_id="usr_nw00000000001", username="admin1", role_id="administrator")
    _seed_local_user(owner_conn, user_id="usr_nw00000000002", username="deleted_later", role_id="custom_op")
    _seed_local_user(owner_conn, user_id="usr_nw00000000003", username="demoted_later", role_id="administrator")
    _seed_service_account(owner_conn, sa_id="sa_nw000000000001", name="sa1", role_id="operator", token_seed=b"old-sa")

    dump_path = tmp_path / "before.dump"
    _dump_as_backup(pg_role_conn, dump_path)

    # Live state changes AFTER the backup:
    # 1. Policy turns MFA on and turns admins_local_only OFF (so promoting federated user succeeds in step 4 ONLY if policy runs first!).
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts", "mfa_enabled"], admins_local_only=False)
    new_sa_hash = hashlib.sha256(b"new-sa").digest()
    new_scim_hash = hashlib.sha256(b"new-scim").digest()
    with owner_conn.cursor() as cur:
        # Narrow custom_op from level 2 -> level 1.
        cur.execute("UPDATE policy.role_grant SET level = 1 WHERE role_id = 'custom_op' AND name = 'spools'")
        # Delete deleted_later, demote demoted_later, promote sso_user to administrator (allowed because live admins_local_only=false).
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_nw00000000002'")
        cur.execute("UPDATE identity.app_user SET role_id = 'viewer' WHERE id = 'usr_nw00000000003'")
        cur.execute("UPDATE identity.app_user SET role_id = 'administrator' WHERE id = 'usr_fed0000000001'")
        # Rotate SA token and SCIM token.
        cur.execute("UPDATE identity.service_account SET token_hash = %s WHERE id = 'sa_nw000000000001'", (new_sa_hash,))
        cur.execute("UPDATE federation.scim_token SET token_hash = %s WHERE singleton", (new_scim_hash,))
        # Advance live chain_head.last_id well above dump's head.
        cur.execute("UPDATE audit.chain_head SET last_id = 500 WHERE singleton")
    owner_conn.commit()
    _release(owner_conn)

    target_ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    res = restore.run(
        dump_path,
        target_conninfo=target_ci,
        live_conninfo=target_ci,
        marker_path=tmp_path / "restore-pending.xml",
        work_dir=tmp_path / "work-nw",
    )
    assert res.ok is True
    assert res.mode == "same_host"
    assert res.policy_carried is True
    assert "deleted_later" in res.removed_accounts

    verify_conn = pg_role_conn("sw_owner")
    with verify_conn.cursor() as cur:
        # Live policy carried on top of restored history (MFA stays on).
        cur.execute("SELECT toggles_on, admins_local_only, actor_type FROM policy.document ORDER BY version DESC LIMIT 1")
        toggles, alo, atype = cur.fetchone()
        assert "mfa_enabled" in toggles
        assert alo is False
        assert atype == "restore"

        # Custom role grant stays narrowed to 1; built-in administrator untouched.
        cur.execute("SELECT level FROM policy.role_grant WHERE role_id = 'custom_op' AND name = 'spools'")
        assert int(cur.fetchone()[0]) == 1

        # Accounts: deleted_later gone, demoted_later stayed viewer, sso_user kept administrator.
        cur.execute("SELECT id, role_id FROM identity.app_user ORDER BY id")
        users = dict(cur.fetchall())
        assert "usr_nw00000000002" not in users
        assert users["usr_nw00000000003"] == "viewer"
        assert users["usr_fed0000000001"] == "administrator"

        # SA and SCIM tokens kept live hashes.
        cur.execute("SELECT token_hash FROM identity.service_account WHERE id = 'sa_nw000000000001'")
        assert bytes(cur.fetchone()[0]) == new_sa_hash
        cur.execute("SELECT token_hash FROM federation.scim_token WHERE singleton")
        assert bytes(cur.fetchone()[0]) == new_scim_hash

        # Event IDs never reused: last_id > 500 and audit.restored appended.
        cur.execute("SELECT last_id FROM audit.chain_head WHERE singleton")
        assert int(cur.fetchone()[0]) >= 501
        cur.execute("SELECT count(*) FROM audit.event WHERE kind = 'audit.restored'")
        assert int(cur.fetchone()[0]) >= 1

        # Fresh ctx.key written.
        cur.execute("SELECT ikey FROM ctx.key WHERE singleton")
        assert bytes(cur.fetchone()[0]) != old_ctx_ikey
    # sw_owner allows two connections (bootstrap.sql): this one, still exiting, and the chain check's own
    verify_conn.close()

    restore.verify_drill_audit_chain(target_ci)


def test_allow_wider_and_disaster_mode(pg_cluster, pg_db, pg_role_conn, tmp_path):
    owner_conn = pg_role_conn("sw_owner")
    _seed_policy(owner_conn, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner_conn, user_id="usr_aw00000000001", username="admin1", role_id="administrator")
    _seed_local_user(owner_conn, user_id="usr_aw00000000002", username="mistakenly_deleted", role_id="viewer")
    _seed_service_account(owner_conn, sa_id="sa_aw000000000001", name="sa_dis", role_id="operator", token_seed=b"sa-k")
    with owner_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO federation.scim_token (singleton, token_hash) VALUES (true, %s)",
            (hashlib.sha256(b"scim-k").digest(),),
        )
    owner_conn.commit()

    dump_path = tmp_path / "aw.dump"
    _dump_as_backup(pg_role_conn, dump_path)

    # Delete user live, then restore with --allow-wider.
    with owner_conn.cursor() as cur:
        cur.execute("DELETE FROM identity.app_user WHERE id = 'usr_aw00000000002'")
    owner_conn.commit()
    _release(owner_conn)

    target_ci = _conninfo(pg_cluster, pg_db, "sw_owner")
    res_aw = restore.run(
        dump_path,
        allow_wider=True,
        target_conninfo=target_ci,
        live_conninfo=target_ci,
        marker_path=tmp_path / "m-aw.xml",
        work_dir=tmp_path / "w-aw",
    )
    assert res_aw.ok is True
    # released before the next restore, which takes both of sw_owner's two connections (bootstrap.sql)
    check_conn = pg_role_conn("sw_owner")
    with check_conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM identity.app_user WHERE id = 'usr_aw00000000002')")
        assert bool(cur.fetchone()[0]) is True
    _release(check_conn)

    # Disaster mode invalidates service-account keys and deletes SCIM token while keeping passwords.
    dead_ci = restore.make_conninfo(host="/nonexistent-pg-socket", port=1, dbname="spoolwarden", user="sw_backup")
    res_dis = restore.run(
        dump_path,
        disaster=True,
        target_conninfo=target_ci,
        live_conninfo=dead_ci,
        marker_path=tmp_path / "m-dis.xml",
        work_dir=tmp_path / "w-dis",
    )
    assert res_dis.ok is True
    assert res_dis.mode == "disaster"
    with pg_role_conn("sw_owner") as check_conn, check_conn.cursor() as cur:
        cur.execute("SELECT active FROM identity.service_account WHERE id = 'sa_aw000000000001'")
        assert bool(cur.fetchone()[0]) is False
        cur.execute("SELECT count(*) FROM identity.service_account_disable WHERE service_account_id = 'sa_aw000000000001'")
        assert int(cur.fetchone()[0]) == 1
        cur.execute("SELECT count(*) FROM federation.scim_token")
        assert int(cur.fetchone()[0]) == 0
        cur.execute("SELECT count(*) FROM identity.credential_password")
        assert int(cur.fetchone()[0]) == 2


@pytest.mark.parametrize("with_user", [True, False], ids=["user-and-service-account", "service-account-only"])
def test_fresh_enterprise_target_requires_explicit_disaster(
    pg_cluster, pg_db, pg_template_db, pg_role_conn, tmp_path, with_user
):
    import psycopg
    import sw_pg
    from psycopg import sql

    owner = pg_role_conn("sw_owner")
    _seed_policy(owner, toggles_on=["multiuser_login", "local_accounts"])
    if with_user:
        _seed_local_user(owner, user_id="usr_rec00000000001", username="recovered", role_id="administrator")
    _seed_service_account(owner, sa_id="sa_rec000000000001", name="recovery-bot", role_id="operator", token_seed=b"rec")
    _release(owner)
    dump = tmp_path / "recovery.dump"
    _dump_as_backup(pg_role_conn, dump)

    target_db = f"{pg_db}_recovery"
    sw_pg._clone_database(pg_cluster, pg_template_db, target_db, psycopg, sql)
    try:
        target = pg_role_conn("sw_owner", dbname=target_db)
        seeded = _seed_policy(target, toggles_on=["local_accounts"], reason="unrestored target")
        _release(target)

        target_ci = _conninfo(pg_cluster, target_db)
        marker = tmp_path / "recovery-pending.xml"
        work = tmp_path / "recovery-work"
        assert "--disaster" in restore.last_admin_refusal(dump, conninfo_str=target_ci)
        for allow_wider in (False, True):
            with pytest.raises(StoreError, match="Verify this is the intended fresh Enterprise host"):
                restore.run(dump, allow_wider=allow_wider, target_conninfo=target_ci, marker_path=marker, work_dir=work)
            assert not marker.exists() and not work.exists()
            assert not restore._has_restore_pending_row(target_ci)
        target = pg_role_conn("sw_owner", dbname=target_db)
        with target.cursor() as cur:
            cur.execute("SELECT version, reason FROM policy.document ORDER BY version DESC LIMIT 1")
            assert cur.fetchone() == (seeded, "unrestored target")
            cur.execute("SELECT (SELECT count(*) FROM identity.app_user), (SELECT count(*) FROM identity.service_account)")
            assert cur.fetchone() == (0, 0)
        _release(target)

        result = restore.run(dump, disaster=True, target_conninfo=target_ci, marker_path=marker, work_dir=work)
        assert result.ok and result.mode == "disaster"
        with pg_role_conn("sw_owner", dbname=target_db) as target, target.cursor() as cur:
            cur.execute("SELECT username FROM identity.app_user")
            assert cur.fetchall() == ([("recovered",)] if with_user else [])
            cur.execute("SELECT name, active FROM identity.service_account")
            assert cur.fetchall() == [("recovery-bot", False)]
    finally:
        sw_pg._drop_database(pg_cluster, target_db, psycopg, sql)


# ---------------------------------------------------------------- backup.py / backup_io.py / backup.sh tests (cross-platform)


@pytest.fixture
def kit_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "web"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_WEB_STATE", str(tmp_path / "web"))
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "hub1")
        monkeypatch.setattr(mod, "_emit_event", lambda *a, **k: None)

    native_inventory(tmp_path, monkeypatch)

    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": False}
    config.save(cfg)
    (tmp_path / "state" / "devices.json").write_text('[{"id": "d1"}]\n', encoding="utf-8")
    return tmp_path


def test_backup_password_required_when_enterprise_on(kit_env, tmp_path):
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)

    assert not backup.password_set()
    with pytest.raises(backup.BackupError, match="password is required"):
        backup.create()

    plain = tmp_path / "n.tar.gz"
    plain.write_bytes(b"payload")
    assert backup.nightly_encrypt(plain, tmp_path / "n.tar.gz.enc") == 1

    # With Enterprise off, plain backups remain allowed (rc == 2 for nightly_encrypt).
    cfg["modules"]["enterprise"] = False
    config.save(cfg)
    assert backup.nightly_encrypt(plain, tmp_path / "n2.tar.gz.enc") == 2
    z = backup.create()
    assert z.name.endswith(".zip")


def test_exclusions_enterprise_db_and_restore_pending(kit_env, tmp_path):
    ent_dir = kit_env / "etc" / "enterprise"
    db_dir = ent_dir / "db"
    db_dir.mkdir(parents=True)
    (db_dir / "service_r.key").write_bytes(b"SECRET-KEY\n")
    (db_dir / "ca.pem").write_bytes(b"CA-CERT\n")
    (ent_dir / "restore-pending.xml").write_bytes(b"<restore-pending/>\n")
    (ent_dir / "restore-pending.xml.tmp").write_bytes(b"<restore-pending/>\n")
    (ent_dir / "database.xml").write_bytes(b"<enterprise-database version='1'/>\n")

    z = backup.create()
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
    assert "files/etc/filament-kit/enterprise/database.xml" in names
    assert not any("enterprise/db" in n for n in names)
    assert not any("restore-pending.xml" in n for n in names)

    # An unfinished Enterprise database restore is never swapped away: the zip restore waits for it.
    said: list[str] = []
    assert backup.restore(z, yes=True, run=lambda _cmd: 0, out=said.append) == 1
    assert (ent_dir / "restore-pending.xml").is_file() and "has not finished" in said[-1]
    (ent_dir / "restore-pending.xml").unlink()

    # The placeholder above tests archive inclusion, not a configured live database.
    (ent_dir / "database.xml").unlink()
    # Restore carries host's enterprise/db/* across folder swap.
    assert backup.restore(z, yes=True, run=lambda _cmd: 0) == 0
    assert (db_dir / "service_r.key").read_bytes() == b"SECRET-KEY\n"
    assert (db_dir / "ca.pem").read_bytes() == b"CA-CERT\n"


def test_b05_policy_matches_perms_table_for_enterprise_files():
    acme = backup.Item("etc/filament-kit", "enterprise/acme_csr_key.pem", "file", 0o640, "root", "filament-kit")
    lock = backup.Item("etc/filament-kit", "enterprise/anything.lock", "file", 0o640, "root", "filament-kit")
    mtls = backup.Item("etc/filament-kit", "enterprise/mtls_ca.pem", "file", 0o640, "root", "filament-kit")

    assert backup._policy(acme) == ("root", "root", 0o600)
    assert backup._policy(lock) == ("root", "root", 0o600)
    assert backup._policy(mtls) == ("root", "filament-kit", 0o644)

    for key, item in (
        ("etc/enterprise/acme_csr_key.pem", acme),
        ("etc/enterprise/anything.lock", lock),
        ("etc/enterprise/mtls_ca.pem", mtls),
    ):
        p = perms.lookup(key)
        assert p is not None
        assert backup._policy(item) == (p.owner, p.group, p.mode)


def test_b07_from_daily_reads_config_xml_only_host(kit_env, tmp_path):
    xml_cfg = statexml.dumps("config", {"modules": {"spoolman": True, "server": True, "web": True}})
    tar_path = tmp_path / "2026-11-29.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        ti = tarfile.TarInfo("etc/filament-kit/config.xml")
        ti.size = len(xml_cfg)
        ti.mode = 0o640
        tf.addfile(ti, io.BytesIO(xml_cfg))

    zip_buf = io.BytesIO()
    backup.from_daily(tar_path, zip_buf)
    zip_buf.seek(0)
    with zipfile.ZipFile(zip_buf) as zf:
        root = ET.fromstring(zf.read("manifest.xml"))
    mods = sorted(el.get("name") for el in root.iterfind("modules/module"))
    assert mods == ["server", "web"]                      # the old Spoolman module name is dropped


def test_backup_sh_retention_covers_spoolwarden_backup_prefix():
    script = (ROOT / "install" / "backup.sh").read_text(encoding="utf-8")
    assert "spoolwarden-backup-*.zip" in script
    assert "spoolwarden-backup-*.zip.enc" in script
    code_lines = [ln for ln in script.splitlines() if not ln.strip().startswith("#")]
    assert not any("master.key" in ln or "backup_password" in ln for ln in code_lines)


def test_f100_cli_restore_uses_pinned_copy_not_mutated_source(kit_env, tmp_path, monkeypatch):
    good = backup.create()
    (kit_env / "state" / "devices.json").write_text('[{"id": "tampered"}]\n', encoding="utf-8")
    bad = backup.create(tmp_path / "other")
    (kit_env / "state" / "devices.json").write_text('[{"id": "current"}]\n', encoding="utf-8")

    real_verify = backup.verify

    def swap_after_verify(path, **kw):
        m = real_verify(path, **kw)
        good.write_bytes(bad.read_bytes())
        return m

    for mod in (backup, backup.restore_flow):
        monkeypatch.setattr(mod, "verify", swap_after_verify)
    assert backup.restore(good, yes=True, run=lambda _cmd: 0) == 0
    assert "d1" in (kit_env / "state" / "devices.json").read_text(encoding="utf-8")


@posix_only
def test_f098_f101_f104_hardlink_and_symlink_defenses(kit_env, tmp_path):
    secret = tmp_path / "root-secret"
    secret.write_text("SECRET-CONTENT\n", encoding="utf-8")
    os.chmod(secret, 0o600)

    # F-098: hard link in state is excluded from nightly_tar.
    os.link(secret, kit_env / "state" / "evil\nname.json")
    out_tar = tmp_path / "nightly.tar.gz"
    out_tar.write_bytes(b"")
    backup.nightly_tar(out_tar, tmp_path)
    with tarfile.open(out_tar) as tf:
        blob = b"".join(tf.extractfile(m).read() for m in tf.getmembers() if m.isfile())
    assert b"SECRET-CONTENT" not in blob

    # F-104: hard-linked upload is refused by pin_upload.
    z = backup.create()
    up = backup.uploaded()
    up.parent.mkdir(parents=True, exist_ok=True)
    os.link(z, up)
    with pytest.raises(backup.BackupError):
        backup.pin_upload()
    assert not backup.pending().exists()

    # F-101: symlinked Spoolman DB is refused.
    sp = kit_env / "native" / "inventory.db"
    sp.unlink()
    sp.symlink_to(secret)
    with pytest.raises(backup.BackupError):
        backup.create()


def test_pg_a_record_can_be_added_after_inventory_rows_are_restored(pg_cluster, pg_db, pg_role_conn, tmp_path):
    """The loaded rows keep their ids; the next insert must get a free one."""
    import psycopg

    inserts = {  # one insert for each inventory table that numbers its own rows
        "inventory.vendor": "INSERT INTO inventory.vendor (payload) VALUES ('{}')",
        "inventory.filament": "INSERT INTO inventory.filament (payload) VALUES ('{}')",
        "inventory.spool": "INSERT INTO inventory.spool (filament_id, payload) VALUES (1, '{}')",
        "inventory.import_report": "INSERT INTO inventory.import_report (kind, finished, source_kind, source_version,"
                                   " vendors, filaments, spools, fields, settings, anomalies)"
                                   " VALUES ('file', now(), 'native', '1', 1, 1, 1, '{}', '{}', '{}')",
    }
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner, toggles_on=["multiuser_login", "local_accounts"])
    _seed_local_user(owner, user_id="usr_idrows000001", username="admin1", role_id="administrator")
    _release(owner)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as db:
        for statement in inserts.values():
            for _ in range(3):
                db.execute(statement)

    dump = tmp_path / "inventory.dump"
    _dump_as_backup(pg_role_conn, dump)
    target = _conninfo(pg_cluster, pg_db, "sw_owner")
    assert restore.run(dump, target_conninfo=target, live_conninfo=target, marker_path=tmp_path / "marker.xml",
                       work_dir=tmp_path / "work").ok

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as db:
        db.execute("SET ROLE sw_inventory_w")
        for table, statement in inserts.items():
            assert db.execute(statement + " RETURNING id").fetchone()[0] == 4, table
