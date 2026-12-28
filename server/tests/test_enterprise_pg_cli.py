"""Proving tests for the unified Enterprise & DB CLI, db upgrade, audit export,
admins_local_only, context-key rotation, LDAP claim via PG/helper, and DB-down behaviour."""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import io
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import cli, config, event_sink, output
from spoolwarden.cli import enterprise_ops, help_text
from spoolwarden.enterprise import db_cli
from spoolwarden.enterprise.store import admin_ops
from spoolwarden.enterprise.store.errors import (
    RestorePendingError,
    RoleCheckError,
    StoreUnavailable,
)
from spoolwarden.enterprise.store.types import (
    ChainHeadRecord,
    ClusterInfo,
    DrillResult,
    EventRecord,
    MaintenanceReport,
    RestoreResult,
)


def _run_cli(monkeypatch, capsys, argv: list[str], *, root: bool = True):
    from spoolwarden.enterprise.auth import helper_client

    monkeypatch.setattr(cli.context, "_is_root", lambda: root)
    # the helper-role paths ask helper_client.root_process (the euid), not the command line's own check
    monkeypatch.setattr(helper_client, "root_process", lambda: root)
    rc = cli.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


# ---------------------------------------------------------------- 1. Parser, help table & hygiene

def test_new_enterprise_subcommands_parse_and_cover_command_table():
    ap, _, _ = cli._build_parser()
    cases = [
        ["enterprise", "db", "status"],
        ["enterprise", "db", "start"],
        ["enterprise", "db", "migrate"],
        ["enterprise", "db", "migrate", "--to", "4", "--no-render"],
        ["enterprise", "db", "maintain"],
        ["enterprise", "db", "maintain", "--drill"],
        ["enterprise", "db", "restore", "/tmp/x.dump", "--allow-wider", "-y"],
        ["enterprise", "db", "restore", "--resume", "-y"],
        ["enterprise", "db", "restore", "--abandon", "-y"],
        ["enterprise", "db", "drill"],
        ["enterprise", "db", "drill", "--dump", "/tmp/x.dump"],
        ["enterprise", "db", "upgrade", "--drop-old", "--target-major", "18", "-y"],
        ["enterprise", "db", "rotate-context-key", "-y"],
        ["enterprise", "db", "dba-script"],
        ["enterprise", "break-glass", "clear", "-y"],
        ["enterprise", "audit", "export", "--out", "/tmp/a.jsonl", "--format", "jsonl", "--since", "10", "--until", "50", "--kind", "auth.", "--security-only", "--limit", "25"],
        ["enterprise", "policy", "set", "admins_local_only", "on", "-y"],
        ["enterprise", "policy", "set", "admins_local_only", "off", "-y"],
        ["enterprise", "policy", "repair"],
        ["enterprise", "policy", "repair", "-y", "--allow-list", "192.168.1.0/24,10.0.0.0/8"],
    ]
    for argv in cases:
        ns = ap.parse_args(argv)
        assert ns.cmd == "enterprise"

    # Mutually exclusive: --resume and --abandon cannot be combined.
    with pytest.raises(SystemExit) as excinfo:
        ap.parse_args(["enterprise", "db", "restore", "--resume", "--abandon"])
    assert excinfo.value.code == output.USAGE

    # Every new leaf under `enterprise` must appear in cli._COMMAND_TABLE.
    import re

    table_spans = [re.sub(r"\s+", " ", sp) for row in help_text._COMMAND_TABLE for sp in re.findall(r"`([^`]+)`", row[0])]
    expected_leaves = [
        "enterprise db status",
        "enterprise db start",
        "enterprise db migrate",
        "enterprise db maintain",
        "enterprise db restore",
        "enterprise db drill",
        "enterprise db upgrade",
        "enterprise db rotate-context-key",
        "enterprise db dba-script",
        "enterprise break-glass clear",
        "enterprise audit export",
        "enterprise policy set",
        "enterprise policy repair",
    ]
    for leaf in expected_leaves:
        words = leaf.split()
        assert any(
            len(tc.replace("\\|", "|").replace("[", "").replace("]", "").split()) >= len(words)
            and all(
                w == n or w in n.split("|")
                for w, n in zip(words, tc.replace("\\|", "|").replace("[", "").replace("]", "").split())
            )
            for tc in table_spans
        ), f"missing from _COMMAND_TABLE: {leaf}"


@pytest.mark.parametrize(
    "argv",
    [
        ["enterprise", "db", "status"],
        ["enterprise", "db", "start"],
        ["enterprise", "db", "migrate"],
        ["enterprise", "db", "maintain"],
        ["enterprise", "db", "restore", "--resume", "-y"],
        ["enterprise", "db", "drill"],
        ["enterprise", "db", "upgrade", "-y"],
        ["enterprise", "db", "rotate-context-key", "-y"],
        ["enterprise", "db", "dba-script"],
        ["enterprise", "break-glass", "clear", "-y"],
        ["enterprise", "audit", "export"],
        ["enterprise", "policy", "set", "admins_local_only", "on", "-y"],
        ["enterprise", "policy", "repair", "-y"],
    ],
)
def test_new_enterprise_commands_require_root(monkeypatch, capsys, argv):
    rc, _out, err = _run_cli(monkeypatch, capsys, argv, root=False)
    assert rc == output.NEEDS_SUDO
    assert "sudo" in err


def test_enterprise_status_does_not_call_migrate_mfa_markers(monkeypatch, capsys):
    from spoolwarden.enterprise import policy, sessions, users

    called = []
    monkeypatch.setattr(users, "migrate_mfa_markers", lambda: called.append(True), raising=False)
    monkeypatch.setattr(policy, "load_policy", lambda: {"toggles": {"multiuser_login": False}})
    monkeypatch.setattr(users, "list_users", lambda: [])
    monkeypatch.setattr(sessions, "list_sessions", lambda: [])
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True}})

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "status"], root=True)
    assert rc == 0
    assert called == []
    assert "Enterprise: on" in out


def test_db_restore_argument_validation(monkeypatch, capsys):
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", "-y"])
    assert rc == output.USAGE
    assert "dump" in err.lower() or "--resume" in err

    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", "--abandon", "--allow-wider", "-y"])
    assert rc == output.USAGE
    assert "--allow-wider" in err

    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", "/no/such/file.dump", "-y"])
    assert rc == 1
    assert "no such file" in err


# ---------------------------------------------------------------- 2. DB-down behaviour (§10.2)

def test_emergency_unlock_refuses_but_break_glass_clear_works_with_db_down(monkeypatch, capsys, tmp_path):
    from spoolwarden.enterprise import policy, sessions, store as store_mod, users
    from spoolwarden.enterprise.store import audit_spool, break_glass

    bg_calls: list[tuple[str, dict]] = []
    spooled: list[dict] = []

    monkeypatch.setattr(
        break_glass,
        "set_login_off",
        lambda *, reason, actor: bg_calls.append(("set_login_off", {"reason": reason, "actor": actor})),
    )
    # the real clear runs on a stand-in override file: it audits itself, and with the database down that is the spool
    override = tmp_path / "break-glass.xml"
    override.write_text('<break-glass version="1" login="off"/>', encoding="utf-8")
    monkeypatch.setattr(break_glass, "break_glass_path", lambda: override)
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True}})
    monkeypatch.setattr(store_mod, "get", lambda proc="service": (_ for _ in ()).throw(StoreUnavailable("pg down")))
    monkeypatch.setattr(policy, "load_policy", lambda **kw: (_ for _ in ()).throw(StoreUnavailable("pg down")))
    monkeypatch.setattr(
        event_sink,
        "emit_stored",
        lambda *a, **kw: (_ for _ in ()).throw(StoreUnavailable("pg down")),
    )
    monkeypatch.setattr(
        audit_spool,
        "spool_event",
        lambda **kw: spooled.append(kw),
    )

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "emergency-unlock", "--yes", "--json"])
    # a failed database recovery cannot be replaced by switching HTTP sign-in off.
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False and doc["error"] == "ent_db_unavailable"
    assert not bg_calls
    assert any(ev["kind"] == "enterprise.break_glass" and ev["source"] == "root" for ev in spooled)

    spooled.clear()
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "disable-login", "--yes", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False and "reset-password" in doc["error"]
    assert not bg_calls and not spooled

    spooled.clear()
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "break-glass", "clear", "--yes", "--json"])
    assert rc == 0
    doc = json.loads(out)
    assert doc["ok"] is True
    assert doc["cleared"] is True
    assert doc["break_glass"] is False
    assert not override.exists()
    assert any(ev["kind"] == "enterprise.break_glass" and ev["source"] == "root" for ev in spooled)


def test_emergency_unlock_with_db_reachable_revokes_and_clears(monkeypatch, capsys):
    from spoolwarden.enterprise import policy, sessions, users
    from spoolwarden.enterprise.store import break_glass

    actions: list[str] = []
    pol = {"toggles": {"multiuser_login": True}}
    monkeypatch.setattr(break_glass, "set_login_off", lambda *, reason, actor: actions.append(f"bg:{reason}"))
    monkeypatch.setattr(policy, "load_policy", lambda **kw: pol)
    monkeypatch.setattr(policy, "save_policy", lambda p: actions.append(f"save:{p['toggles']['multiuser_login']}") or p)
    monkeypatch.setattr(sessions, "revoke_all_sessions", lambda: actions.append("revoke_all") or 3)
    monkeypatch.setattr(sessions, "clear_seals", lambda *a, **kw: actions.append("clear_seals"))
    monkeypatch.setattr(users, "clear_user_fails", lambda: actions.append("clear_fails"), raising=False)
    monkeypatch.setattr(sessions, "clear_rate_limits", lambda: actions.append("clear_rates"), raising=False)
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, *a, **kw: actions.append(f"ev:{kind}"))
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True}})

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "emergency-unlock", "--yes", "--json"])
    assert rc == 0
    doc = json.loads(out)
    assert doc["db_reachable"] is True
    assert doc["unlocked"] is True and doc["break_glass"] is False
    assert "reset-password" in doc["message"]
    assert "bg:emergency_unlock" not in actions
    assert "clear_fails" in actions and "clear_rates" in actions
    assert not [a for a in actions if a.startswith("save:")]
    assert "revoke_all" in actions
    assert "clear_seals" in actions
    assert "ev:enterprise.break_glass" in actions
    assert "ev:enterprise.session_revoked" in actions


@pytest.mark.parametrize(
    "argv",
    [
        ["enterprise", "reset-password", "alice"],
        ["enterprise", "reset-mfa", "alice"],
        ["enterprise", "create-admin", "boss"],
        ["enterprise", "mfa-enrol-code", "alice"],
        ["enterprise", "rotate-master-key", "--yes"],
        ["enterprise", "enable-local-accounts", "--yes"],
        ["enterprise", "ldap-claim", "old.example.test", "--yes"],
        ["enterprise", "policy", "set", "admins_local_only", "on", "--yes"],
    ],
)
def test_db_dependent_commands_refuse_clearly_when_db_down(monkeypatch, capsys, argv):
    from spoolwarden.enterprise import policy, users

    monkeypatch.setattr(enterprise_ops, "_ask_new_password", lambda prompt="": "LongEnoughPassphrase-99!")
    monkeypatch.setattr(users, "get_by_username", lambda _u: (_ for _ in ()).throw(StoreUnavailable("pg down")))
    monkeypatch.setattr(users, "create_user", lambda *a, **kw: (_ for _ in ()).throw(StoreUnavailable("pg down")))
    monkeypatch.setattr(users, "list_users", lambda: (_ for _ in ()).throw(StoreUnavailable("pg down")))
    monkeypatch.setattr(users, "rotate_secrets_master_key", lambda: (_ for _ in ()).throw(StoreUnavailable("pg down")))
    monkeypatch.setattr(policy, "load_policy", lambda: (_ for _ in ()).throw(StoreUnavailable("pg down")))

    rc, _out, err = _run_cli(monkeypatch, capsys, argv)
    assert rc == 1
    assert db_cli.DB_UNAVAILABLE_MSG in " ".join(err.split())


def test_key_import_refuses_when_enterprise_db_down(monkeypatch, capsys, tmp_path):
    from spoolwarden.enterprise import store as store_mod

    etc = tmp_path / "etc"
    (etc / "enterprise").mkdir(parents=True)
    (etc / "enterprise" / "database.xml").write_text('<enterprise-database version="1"><server mode="local"/></enterprise-database>', encoding="utf-8")
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(etc=etc, state=tmp_path / "state"))
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True}})
    monkeypatch.setattr(store_mod, "get", lambda proc="helper": (_ for _ in ()).throw(StoreUnavailable("down")))

    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "key-import", str(tmp_path / "k.exp"), "--yes"])
    assert rc == 1
    assert db_cli.DB_UNAVAILABLE_MSG in " ".join(err.split())


def test_restore_pending_error_gives_resume_or_abandon_message(monkeypatch, capsys):
    import contextlib

    from spoolwarden.enterprise import policy, store as store_mod

    @contextlib.contextmanager
    def helper():
        yield object()

    fake_store = SimpleNamespace(write=SimpleNamespace(helper=helper))
    monkeypatch.setattr(store_mod, "get", lambda proc="helper": fake_store)
    from spoolwarden.enterprise.store.repos import policy as policy_repo
    monkeypatch.setattr(policy_repo, "lock_saves", lambda tx: None)     # the fake transaction has no database
    monkeypatch.setattr(policy, "load_policy", lambda **kw: (_ for _ in ()).throw(RestorePendingError("step=loaded")))
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "enable-local-accounts", "--yes"])
    assert rc == 1
    assert db_cli.RESTORE_INCOMPLETE_MSG in " ".join(err.split())


def test_setup_code_fallback_off_works_with_db_down_and_spools(monkeypatch, capsys):
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.store import audit_spool

    written: list[bool] = []
    spooled: list[dict] = []
    monkeypatch.setattr(policy, "set_setup_code_fallback_break_glass", lambda on: written.append(on))
    monkeypatch.setattr(event_sink, "emit_stored", lambda *a, **kw: (_ for _ in ()).throw(StoreUnavailable("down")))
    monkeypatch.setattr(audit_spool, "spool_event", lambda **kw: spooled.append(kw))
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True}})     # a base install refuses (RG-045)

    rc, _out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "setup-code-fallback", "on", "--yes"])
    assert rc == 1 and not written and not spooled
    rc, _out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "setup-code-fallback", "off"])
    assert rc == 0
    assert written == [False]
    assert len(spooled) == 1 and spooled[0]["kind"] == "enterprise.setup_code_fallback" and spooled[0]["source"] == "root"


# ---------------------------------------------------------------- 3. db {status,start,migrate,maintain,restore,drill}

def test_db_status_healthy_and_fail_and_db_down(monkeypatch, capsys):
    from spoolwarden.enterprise.store import audit_spool, break_glass, cluster, health

    cinfo = ClusterInfo(
        major=16,
        name="spoolwarden",
        socket_dir=Path("/run/spoolwarden-db"),
        port=5433,
        data_dir=Path("/var/lib/postgresql/16/spoolwarden"),
        running=True,
        installed_by_kit=True,
    )
    monkeypatch.setattr(cluster, "cluster_info", lambda: cinfo)
    monkeypatch.setattr(break_glass, "is_active", lambda: False)
    monkeypatch.setattr(audit_spool, "backlog_count", lambda source="all": 0)
    monkeypatch.setattr(
        health,
        "status_row",
        lambda: {"state": "ok", "text": "Enterprise database connected (PostgreSQL 16, schema 4, pool 1/6)", "fix": "", "key": "hub.enterprise-db"},
    )
    monkeypatch.setattr(
        health,
        "db_panel_summary",
        lambda: {"mode": "local", "connected": True, "pg_major": 16, "schema_version": 4, "restore_incomplete": False},
    )

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "status", "--json"])
    assert rc == 0
    doc = json.loads(out)
    assert doc["ok"] is True
    assert doc["cluster"]["major"] == 16
    assert doc["spool_backlog"] == 0
    assert doc["break_glass"] is False

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "status"])
    assert rc == 0
    assert "Emergency access requires a root terminal" in out
    assert "Break-glass override" not in out

    # Fail state when DB unreachable still produces diagnostic JSON and returns 1.
    monkeypatch.setattr(health, "status_row", lambda: (_ for _ in ()).throw(StoreUnavailable("connection refused")))
    monkeypatch.setattr(health, "db_panel_summary", lambda: (_ for _ in ()).throw(StoreUnavailable("connection refused")))
    monkeypatch.setattr(break_glass, "is_active", lambda: True)
    monkeypatch.setattr(audit_spool, "backlog_count", lambda source="all": 4)

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "status", "--json"])
    assert rc == 1
    doc = json.loads(out)
    assert doc["ok"] is False
    assert doc["break_glass"] is True
    assert doc["spool_backlog"] == 4


def test_db_start_local_and_refuses_remote(monkeypatch, capsys):
    from spoolwarden.enterprise.store import cluster

    started = []
    monkeypatch.setattr(admin_ops, "read_database_config", lambda path=None: {"mode": "local", "server": {}, "roles": {}})
    monkeypatch.setattr(cluster, "start_cluster", lambda: started.append(True))
    monkeypatch.setattr(cluster, "cluster_info", lambda: ClusterInfo(16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), True, True))
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: started.append((kind, data)))

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "start", "--json"])
    assert rc == 0
    assert json.loads(out)["started"] is True
    assert started[0] is True
    assert started[1][0] == "enterprise.db_state"

    monkeypatch.setattr(admin_ops, "read_database_config", lambda path=None: {"mode": "remote", "server": {}, "roles": {}})
    rc, _out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "start"])
    assert rc == 1
    assert "Remote PostgreSQL" in err


def test_db_migrate_passes_to_and_no_render(monkeypatch, capsys):
    calls: list[dict] = []
    monkeypatch.setattr(
        admin_ops,
        "run_db_migrate",
        lambda *, to_version=None, render=True, pre_dump=None, **kw: calls.append(
            {"to_version": to_version, "render": render, "pre_dump": pre_dump}
        )
        or (to_version or 4),
    )
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: None)

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "migrate", "--to", "4", "--no-render", "--json"])
    assert rc == 0
    assert calls == [{"to_version": 4, "render": False, "pre_dump": False}]
    assert json.loads(out)["rendered"] is False

    calls.clear()
    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "migrate", "--json"])
    assert rc == 0
    assert calls == [{"to_version": None, "render": True, "pre_dump": True}]
    assert json.loads(out)["schema_version"] == 4


def test_db_maintain_and_drill_dispatch(monkeypatch, capsys):
    from spoolwarden.enterprise.store import drill, health

    now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    seen: list[bool] = []
    monkeypatch.setattr(
        health,
        "run_maintenance",
        lambda *, include_drill=False: seen.append(include_drill)
        or MaintenanceReport(
            spool_drained=2,
            spool_broken=0,
            partitions_dropped=("audit.event_y2025m01",),
            flows_cleaned=15,
            bloat_percent=3.2,
            disk_percent=21.5,
            analyzed=True,
            drill=DrillResult(True, now, 1.4, 0, {"accounts": 1}) if include_drill else None,
        ),
    )

    rc, out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "maintain", "--drill", "--json"])
    assert rc == 0
    assert seen == [True]
    doc = json.loads(out)
    assert doc["spool_drained"] == 2
    assert doc["drill"]["ok"] is True

    monkeypatch.setattr(
        drill,
        "run_drill",
        lambda *, dump_path=None: DrillResult(False, now, 0.9, 2, {}, reason="row count mismatch"),
    )
    rc, out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "drill", "--json"])
    assert rc == 1
    assert json.loads(out)["ok"] is False
    assert "row count mismatch" in err


def test_db_restore_dispatches_all_modes(monkeypatch, capsys, tmp_path):
    from spoolwarden.enterprise.store import drill, restore

    dump_file = tmp_path / "snap.dump"
    dump_file.write_bytes(b"PGDMP")
    calls: list[dict] = []

    def fake_run(dump_path, *, allow_wider=False, resume=False, abandon=False, expect_sha256=None, **kw):
        calls.append({"dump_path": dump_path, "allow_wider": allow_wider, "resume": resume, "abandon": abandon,
                      "expect_sha256": expect_sha256})
        return RestoreResult(
            ok=True,
            mode="abandoned" if abandon else "same_host",
            restore_id="rst_1",
            removed_accounts=("usr_old",),
            role_changes=("usr_demoted:admin->viewer",),
            kept_live_keys=("sa_live",),
            policy_carried=True,
            details="Restore complete.",
        )

    monkeypatch.setattr(restore, "run", fake_run)
    # --allow-wider lists what would come back first (revision 5 section 11.5): the drill on the same dump, whose
    # sha256 the restore then requires
    monkeypatch.setattr(
        drill,
        "never_wider_preview_pinned",
        lambda path: (
            DrillResult(True, datetime.now(timezone.utc), 0.1, 0, {}),
            ("account usr_old (deleted since the backup)",),
            "ab" * 32,
        ),
    )

    rc, out, _err = _run_cli(
        monkeypatch, capsys, ["enterprise", "db", "restore", str(dump_file), "--allow-wider", "-y", "--json"]
    )
    assert rc == 0
    assert calls[-1] == {"dump_path": dump_file, "allow_wider": True, "resume": False, "abandon": False,
                         "expect_sha256": "ab" * 32}
    doc = json.loads(out)
    assert doc["policy_carried"] is True
    assert doc["removed_accounts"] == ["usr_old"]

    rc, _out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", "--resume", "-y"])
    assert rc == 0
    assert calls[-1] == {"dump_path": None, "allow_wider": False, "resume": True, "abandon": False,
                         "expect_sha256": None}

    rc, _out, _err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "restore", "--abandon", "-y"])
    assert rc == 0
    assert calls[-1] == {"dump_path": None, "allow_wider": False, "resume": False, "abandon": True,
                         "expect_sha256": None}


def test_db_restore_requires_an_explicit_flag_to_select_disaster_mode(monkeypatch, capsys, tmp_path):
    from spoolwarden.enterprise.store import restore

    dump = tmp_path / "recovery.dump"
    dump.write_bytes(b"PGDMP")
    modes = []

    def fake_run(_dump, *, disaster, **_kwargs):
        modes.append(disaster)
        return RestoreResult(ok=True, mode="disaster" if disaster else "same_host", restore_id="rst_1")

    monkeypatch.setattr(restore, "run", fake_run)
    cmd = ["enterprise", "db", "restore", str(dump), "-y", "--json"]
    rc, out, _err = _run_cli(monkeypatch, capsys, cmd)
    assert rc == 0 and json.loads(out)["mode"] == "same_host"
    rc, out, _err = _run_cli(monkeypatch, capsys, cmd + ["--disaster"])
    assert rc == 0 and json.loads(out)["mode"] == "disaster"
    assert modes == [False, True]


# ---------------------------------------------------------------- 4. db upgrade (§7.6)

def test_db_upgrade_live_sequence_and_drop_old(monkeypatch, tmp_path):
    from spoolwarden.enterprise import store as store_mod
    from spoolwarden.enterprise.store import cluster, render, restore

    etc = tmp_path / "etc"
    (etc / "enterprise").mkdir(parents=True)
    db_xml = etc / "enterprise" / "database.xml"
    db_xml.write_text(
        '<enterprise-database version="1">\n'
        '  <server mode="local" cluster="spoolwarden" major="16" socket_dir="/run/spoolwarden-db" port="5433" dbname="spoolwarden"/>\n'
        "</enterprise-database>\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "paths",
                        lambda: SimpleNamespace(etc=etc, state=tmp_path / "state", web=tmp_path / "web"))

    steps: list[str] = []

    def fake_run(cmd, **kw):
        steps.append(" ".join(cmd))
        if cmd[:2] == ["systemctl", "is-active"]:
            active = cmd[2] in ("filament-kit.service", "filament-kit-web.service")
            return SimpleNamespace(returncode=0 if active else 3, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        cluster,
        "cluster_info",
        lambda: ClusterInfo(16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), True, True),
    )
    monkeypatch.setattr(cluster, "ensure_running", lambda: steps.append("cluster.ensure_running"))
    monkeypatch.setattr(cluster, "reapply_config", lambda: steps.append("cluster.reapply_config"))
    monkeypatch.setattr(cluster, "check_config_drift", lambda: steps.append("cluster.check_config_drift") or [])

    def fake_dump(out_path, *, conn=None):
        steps.append(f"restore.dump_to_file:{out_path.name}")
        out_path.write_bytes(b"PGDMP")
        return None

    monkeypatch.setattr(restore, "dump_to_file", fake_dump)
    monkeypatch.setattr(render, "apply_manifest", lambda conn: steps.append("render.apply_manifest"))
    monkeypatch.setattr(render, "check_rls_gate", lambda conn: steps.append("render.check_rls_gate"))
    monkeypatch.setattr(store_mod, "reset_for_tests", lambda: steps.append("store.reset"))
    monkeypatch.setattr(store_mod, "get", lambda proc="helper": SimpleNamespace(health=lambda: {"connected": True, "closed": False, "error": None}, write=None))
    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(admin_ops, "_emit_root_event", lambda kind, data, **kw: emitted.append((kind, data)))

    fake_conn = SimpleNamespace(commit=lambda: steps.append("conn.commit"), rollback=lambda: None, close=lambda: None)

    res = admin_ops.db_upgrade(
        target_major=18,
        drop_old=False,
        backups_dir=tmp_path / "backups",
        database_xml=db_xml,
        run=fake_run,
        installed_majors_fn=lambda: [16, 18],
        list_clusters_fn=lambda: [{"major": 16, "name": "spoolwarden", "port": 5433, "status": "online"}],
        owner_conn=fake_conn,
    )
    assert res.ok is True
    assert res.old_major == 16 and res.new_major == 18
    assert res.dropped_old is False
    assert res.dump_path is not None and res.dump_path.is_file()
    assert 'major="18"' in db_xml.read_text(encoding="utf-8")

    # Verify strict rev 5 §7.6 order: stop units -> dump -> pg_upgradecluster -> verify -> start units (no pg_dropcluster).
    idx_stop = steps.index("systemctl stop filament-kit.service")
    idx_dump = next(i for i, s in enumerate(steps) if s.startswith("restore.dump_to_file:pre-upgrade-16-to-18-"))
    idx_upg = steps.index("pg_upgradecluster -v 18 16 spoolwarden")
    idx_reapply = steps.index("cluster.reapply_config")
    idx_render = steps.index("render.apply_manifest")
    idx_rls = steps.index("render.check_rls_gate")
    idx_start = steps.index("systemctl start filament-kit.service")
    assert idx_stop < idx_dump < idx_upg < idx_reapply < idx_render < idx_rls < idx_start
    assert not any(s.startswith("pg_dropcluster") for s in steps)
    assert emitted and emitted[0][0] == "enterprise.db_upgraded"

    # Second call with --drop-old when current cluster is already 18 drops the stopped 16 cluster.
    steps.clear()
    emitted.clear()
    monkeypatch.setattr(
        cluster,
        "cluster_info",
        lambda: ClusterInfo(18, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/18/spoolwarden"), True, True),
    )
    res2 = admin_ops.db_upgrade(
        drop_old=True,
        database_xml=db_xml,
        run=fake_run,
        installed_majors_fn=lambda: [16, 18],
        list_clusters_fn=lambda: [
            {"major": 16, "name": "spoolwarden", "port": 5433, "status": "down"},
            {"major": 18, "name": "spoolwarden", "port": 5433, "status": "online"},
        ],
        owner_conn=fake_conn,
    )
    assert res2.ok is True and res2.dropped_old is True and res2.old_major == 16 and res2.new_major == 18
    assert "pg_dropcluster --stop 16 spoolwarden" in steps
    assert emitted and emitted[0][0] == "enterprise.db_upgraded" and emitted[0][1]["action"] == "drop_old"


def test_db_upgrade_refuses_remote_mode(tmp_path):
    db_xml = tmp_path / "database.xml"
    db_xml.write_text(
        '<enterprise-database version="1"><server mode="remote" host="pg.example"/></enterprise-database>',
        encoding="utf-8",
    )
    with pytest.raises(admin_ops.AdminOpError, match="Remote PostgreSQL"):
        admin_ops.db_upgrade(database_xml=db_xml)


@pytest.mark.parametrize("default, named", [(18, True), (16, False), (None, False)])
def test_db_upgrade_with_nothing_newer_installed_names_the_package_of_the_systems_default(tmp_path, monkeypatch,
                                                                                        default, named):
    from spoolwarden.enterprise.store import cluster
    from spoolwarden.enterprise.store.cluster import ClusterInfo
    monkeypatch.setattr(cluster, "cluster_info", lambda: ClusterInfo(
        16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), True, True))
    monkeypatch.setattr(cluster, "distro_default_major", lambda **kw: default)
    with pytest.raises(admin_ops.AdminOpError) as refused:
        admin_ops.db_upgrade(database_xml=tmp_path / "database.xml", installed_majors_fn=lambda: [16],
                             list_clusters_fn=lambda: [])
    said = str(refused.value)
    assert "already on PostgreSQL 16" in said
    order = "`sudo apt install postgresql-18`, then `sudo spoolwarden enterprise db upgrade`"
    assert (order in said) is named


# ---------------------------------------------------------------- 5. Context key rotation (§5.2)

def test_make_context_key_pads_matches_rfc2104_hmac_sha256():
    raw = bytes(range(32))
    ikey, okey = admin_ops.make_context_key_pads(raw)
    assert len(ikey) == 64 and len(okey) == 64
    msg = b"c1|user|usr_abc|administrator|2|ses_123||0|0|sw_service_r|42|1700000000000000"
    manual = hashlib.sha256(okey + hashlib.sha256(ikey + msg).digest()).digest()
    expected = hmac.new(raw, msg, hashlib.sha256).digest()
    assert manual == expected

    with pytest.raises(ValueError):
        admin_ops.make_context_key_pads(b"too-short")


def test_rotate_context_key_real_pg(pg_db, pg_store, pg_role_conn, monkeypatch, capsys):
    owner_conn = pg_role_conn("sw_owner")
    with owner_conn.cursor() as cur:
        cur.execute("SELECT ikey, okey FROM ctx.key WHERE singleton")
        before = cur.fetchone()
    assert before is not None

    monkeypatch.setattr(admin_ops, "open_owner_connection", lambda database_xml=None, **kw: pg_role_conn("sw_owner"))

    rc, out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "rotate-context-key", "--yes", "--json"])
    assert rc == 0, err
    doc = json.loads(out)
    assert doc["ok"] is True and doc["rotated"] is True
    assert "ikey" not in doc and "okey" not in doc

    with owner_conn.cursor() as cur:
        cur.execute("SELECT ikey, okey FROM ctx.key WHERE singleton")
        after = cur.fetchone()
    assert after is not None
    assert bytes(after[0]) != bytes(before[0])
    assert bytes(after[1]) != bytes(before[1])
    assert len(bytes(after[0])) == 64 and len(bytes(after[1])) == 64

    # Subsequent transactions open and verify contexts cleanly with the rotated key,
    # and the rotation event was recorded.
    from spoolwarden.enterprise.store.repos import events as events_repo

    with pg_store["helper"].read.helper() as tx:
        evs = events_repo.read(tx, since_id=0, limit=100, order="asc")
    assert any(e.kind == "enterprise.context_key_rotated" for e in evs)


# ---------------------------------------------------------------- 6. Audit export (§3.4)

def test_audit_export_formats_filters_and_symlink_refusal(monkeypatch, tmp_path):
    from spoolwarden.enterprise.store.repos import events as events_repo

    t1 = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 29, 10, 5, 0, tzinfo=timezone.utc)
    recs = [
        EventRecord(
            id=1, stored_at=t1, at=t1, kind="spool.moved", severity="info",
            subject_type="spool", subject_id="42", subject_name="PLA",
            actor_type="user", actor_id="usr_1", actor_name="=cmd",
            actor_user_id="usr_1", condition_key=None, condition_state=None,
            undo_of=None, security=False, values={"to": "Shelf A"},
            chain_version=2, prev_hash=None, hash=None,
        ),
        EventRecord(
            id=2, stored_at=t2, at=t2, kind="auth.login", severity="info",
            subject_type="user", subject_id="usr_1", subject_name="alice",
            actor_type="user", actor_id="usr_1", actor_name="alice",
            actor_user_id="usr_1", condition_key=None, condition_state=None,
            undo_of=None, security=True, values={"method": "local"},
            chain_version=2, prev_hash=b"\x00" * 32, hash=b"\xab" * 32,
        ),
    ]

    class _FakeCtx:
        def __enter__(self):
            return SimpleNamespace(cur=None)

        def __exit__(self, *a):
            return False

    fake_store = SimpleNamespace(read=SimpleNamespace(helper=lambda: _FakeCtx()))
    monkeypatch.setattr(events_repo, "chain_head", lambda tx: ChainHeadRecord(2, 2, b"\xab" * 32, 0, None))
    monkeypatch.setattr(
        events_repo,
        "read",
        lambda tx, *, since_id=0, before_id=None, kinds=(), limit=200, order="asc": [
            r for r in recs if r.id > since_id and (before_id is None or r.id < before_id)
        ][:limit],
    )

    out_jsonl = tmp_path / "audit.jsonl"
    res = admin_ops.audit_export(out_path=out_jsonl, fmt="jsonl", security_only=True, helper_store=fake_store)
    assert res.count == 1
    lines = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and lines[0]["kind"] == "auth.login" and lines[0]["entry_hash"] == "ab" * 32
    if os.name != "nt":
        assert stat.S_IMODE(out_jsonl.stat().st_mode) == 0o600

    res_csv = admin_ops.audit_export(fmt="csv", helper_store=fake_store)
    rows = list(csv.DictReader(io.StringIO(res_csv.text)))
    assert len(rows) == 2
    assert rows[0]["actor_name"] == "'=cmd"  # CSV injection prefix neutralized

    if os.name != "nt":
        target = tmp_path / "real.jsonl"
        target.write_text("keep", encoding="utf-8")
        link = tmp_path / "sym.jsonl"
        link.symlink_to(target)
        with pytest.raises(admin_ops.AdminOpError, match="symbolic link"):
            admin_ops.audit_export(out_path=link, fmt="jsonl", helper_store=fake_store)


def test_audit_export_real_pg_works_when_enterprise_module_is_off(pg_db, pg_store, monkeypatch, capsys, tmp_path):
    # Append an event into PostgreSQL audit.event.
    with pg_store["helper"].write.helper() as tx:
        tx.event(
            "enterprise.policy_changed",
            {"type": "hub", "id": "enterprise", "name": "Enterprise"},
            {"type": "cli", "id": "0", "name": "root"},
            {"setting": "admins_local_only", "state": "on"},
        )

    # Explicitly switch the Enterprise module OFF in config.
    monkeypatch.setattr(config, "load", lambda: {"modules": {"server": True, "enterprise": False}})

    out_file = tmp_path / "export-while-off.jsonl"
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        ["enterprise", "audit", "export", "--out", str(out_file), "--security-only", "--json"],
    )
    assert rc == 0, err
    doc = json.loads(out)
    assert doc["ok"] is True and doc["count"] >= 1
    exported = [json.loads(ln) for ln in out_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(ev["kind"] == "enterprise.policy_changed" and ev.get("entry_hash") for ev in exported)


# ---------------------------------------------------------------- 7. admins_local_only CLI

def test_policy_set_admins_local_only_validates_and_saves(monkeypatch, capsys):
    import contextlib

    from spoolwarden.enterprise import policy, store as store_mod, users

    saved_pols: list[dict] = []
    audited: list[tuple[str, dict]] = []

    class _Tx:
        def event(self, kind, subject, actor, data, **kw):
            audited.append((kind, data))

    @contextlib.contextmanager
    def helper():
        yield _Tx()

    monkeypatch.setattr(store_mod, "get", lambda proc="helper": SimpleNamespace(write=SimpleNamespace(helper=helper)))
    from spoolwarden.enterprise.store.repos import policy as policy_repo
    locked: list = []
    monkeypatch.setattr(policy_repo, "lock_saves", locked.append)       # RTA-X0009: the save lock, before the read
    monkeypatch.setattr(policy, "load_policy", lambda **kw: {"toggles": {"local_accounts": True, "admins_local_only": False}})
    monkeypatch.setattr(users, "list_users", lambda **kw: [{"id": "usr_1", "source": "local", "role": "administrator", "active": True}])
    monkeypatch.setattr(policy, "validate_policy_change", lambda pol, us, **kw: None)
    monkeypatch.setattr(policy, "save_policy", lambda pol, **kw: saved_pols.append(pol) or pol)

    rc, out, _err = _run_cli(
        monkeypatch, capsys, ["enterprise", "policy", "set", "admins_local_only", "on", "--yes", "--json"]
    )
    assert rc == 0
    assert json.loads(out)["value"] is True
    assert saved_pols[-1]["toggles"]["admins_local_only"] is True
    assert len(locked) == 1 and isinstance(locked[0], _Tx)
    assert audited[-1][0] == "enterprise.policy_changed"
    assert audited[-1][1]["setting"] == "admins_local_only"
    assert audited[-1][1]["state"] == "on"

    # Refusal when validate_policy_change rejects (e.g. non-local admin exists).
    saved_pols.clear()
    monkeypatch.setattr(
        policy,
        "validate_policy_change",
        lambda pol, us, **kw: (_ for _ in ()).throw(policy.PolicyError("demote non-local admin bob first")),
    )
    rc, _out, err = _run_cli(
        monkeypatch, capsys, ["enterprise", "policy", "set", "admins_local_only", "on", "--yes"]
    )
    assert rc == 1
    assert "demote non-local admin bob first" in err
    assert saved_pols == []


# ---------------------------------------------------------------- 8. ldap-claim through helper/PG

def test_ldap_claim_real_pg(pg_db, pg_store, monkeypatch, capsys):
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.store.repos import events as events_repo, users as users_repo

    pol = policy.load_policy()
    pol["ldap"]["url"] = "ldaps://dc2.example.test:636"
    policy.save_policy(pol)

    with pg_store["helper"].write.helper() as tx:
        u = users_repo.create_external(
            tx,
            source="ldap",
            issuer="ldap:dc1.example.test",
            subject="uid=kim,dc=example,dc=test",
            username="kim",
            display_name="Kim",
            email="kim@example.test",
            role_id="viewer",
            active=True,
        )

    rc, out, err = _run_cli(
        monkeypatch, capsys, ["enterprise", "ldap-claim", "ldaps://dc1.example.test:636", "--yes", "--json"]
    )
    assert rc == 0, err
    doc = json.loads(out)
    assert doc["claimed"] == ["kim"]
    assert doc["claimed_ids"] == [u.id]

    with pg_store["helper"].read.helper() as tx:
        updated = users_repo.get_by_id(tx, u.id)
        evs = events_repo.read(tx, since_id=0, limit=100, order="asc")
    assert updated is not None and updated.issuer == "ldap:dc2.example.test"
    assert any(e.kind == "enterprise.sso_changed" for e in evs)
    assert any(e.kind == "enterprise.user_changed" and e.values.get("action") == "ldap_claimed" for e in evs)


def test_db_status_names_no_start_while_the_database_is_upgraded(monkeypatch, capsys):
    from spoolwarden.enterprise.store import cluster, health

    def down():
        raise StoreUnavailable("connection refused")

    monkeypatch.setattr(cluster, "cluster_info", lambda: None)
    monkeypatch.setattr(health, "status_row", down)
    monkeypatch.setattr(health, "db_panel_summary", down)
    monkeypatch.setattr(admin_ops, "upgrade_running", lambda: True)
    rc, out, err = _run_cli(monkeypatch, capsys, ["enterprise", "db", "status"])
    assert rc == 1, err
    assert "being upgraded" in out and "db start" not in out, out
