"""Audit trail and SIEM forwarding (findings F-007, F-008, F-014, F-015, F-024, F-025, F-046, F-059 e).

Each test names the finding it proves. The SIEM targets are replaced by a recording sender, so nothing leaves the
machine; the forwarder's thread is not started (the tests drive delivery with `siem.flush`)."""
from __future__ import annotations

import argparse
import ast
import contextlib
import csv
import hashlib
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import enterprise_seal
import sw_pg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from test_backup import native_inventory
from spoolwarden import (backup, cli, config, datastore_mode, enterprise_removal, event_kinds, event_sink, events, pairing, helper as setup_helper, setup_page,
                          status, watch)
from spoolwarden import secret_input
from spoolwarden.cli import cmd_enterprise, enterprise_ops
from spoolwarden.helper import _jobs as helper_jobs, tx as helper_tx
from spoolwarden.enterprise import policy, scheduler, sessions, siem, users
from spoolwarden.enterprise.siem import (config as siem_config, formatters as siem_formatters,
                                          pump as siem_pump, transport as siem_transport)
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store, health
from spoolwarden.enterprise.store.repos import siem as siem_repo
from spoolwarden.setup_console import history_tab
from spoolwarden.events import schema as events_schema

PKG = Path(event_sink.__file__).parent
HOOK = "https://siem.example.test/ingest"
ADMIN = {"type": "user", "id": "usr_x", "name": "boss"}
PASSWORD = "correct-horse-battery-staple-9"


def _export_audit() -> dict:
    """The audit decision the export's route passes (F-076: the store shows security events only with one)."""
    from spoolwarden import audit_read
    return {"audit": audit_read.decide(None, module_on=False)} if hasattr(audit_read, "shows_security") else {}


_EXPORT_AUDIT = _export_audit()


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_cluster, pg_db, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    # the harness database.xml goes with FK_ETC: without it every store open fails closed
    sw_pg.write_database_xml(tmp_path / "etc", pg_cluster, pg_db)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    monkeypatch.setattr(siem_pump, "_retry_at", 0.0, raising=False)
    monkeypatch.setattr(siem_pump, "_last_anchor", 0.0, raising=False)
    monkeypatch.setattr(siem_pump, "_since_hint", None, raising=False)
    helper_client.set_transport(setup_helper.handle)
    event_sink.set_sink(event_sink.StoreSink())
    yield
    helper_client.set_transport(None)
    event_sink.set_sink(None)


@pytest.fixture
def collector(monkeypatch):
    """The SIEM webhook, recorded: `sent` holds (event, target url); `down[0]` True makes every send fail."""
    sent: list[tuple[dict, str]] = []
    down = [False]

    def fake_send(event, cfg):
        if down[0]:
            raise OSError("collector unreachable")
        sent.append((dict(event), cfg.get("webhook_url")))
    monkeypatch.setattr(siem_transport, "_send_webhook", fake_send)
    return sent, down


def _forwarding(on=True, **siem_cfg):
    pol = policy.load_policy()
    pol["toggles"]["siem_forwarding"] = on
    pol["siem"].update({"webhook_url": HOOK, **siem_cfg})
    policy.save_policy(pol)


def _deliver_all() -> None:
    """Let the forwarder send what it can now."""
    if hasattr(siem, "flush"):
        siem.flush(timeout=0)
    else:                                   # the in-memory queue of the old forwarder, drained here
        q = getattr(siem, "_QUEUE", None)
        while q is not None and not q.empty():
            ev, cfg = q.get()
            siem_transport._deliver_event(ev, cfg)
            q.task_done()


def _old_partition_event(pg_role_conn, month: datetime, action: str) -> tuple[str, int]:
    """One security event in a monthly audit.event partition of `month` (storage design 6.3: partitions on
    `stored_at`, dropped whole by the retention run), written as the owner the way an old Hub would hold it.
    Returns the partition's name and the event's id (the next id of the chain)."""
    start = month.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    part = f"event_y{start:%Y}m{start:%m}"
    ev_hash = hashlib.sha256(f"old-{action}".encode("utf-8")).digest()
    with pg_role_conn("sw_owner") as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(f"CREATE TABLE IF NOT EXISTS audit.{part} PARTITION OF audit.event "
                            f"FOR VALUES FROM ('{start:%Y-%m-%d} 00:00:00+00') TO ('{end:%Y-%m-%d} 00:00:00+00')")
                cur.execute("SELECT last_id, chain_hash FROM audit.chain_head")
                last_id, prev = cur.fetchone()
                ev_id = int(last_id) + 1
                at = start + timedelta(days=1)
                cur.execute(
                    "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id, "
                    "subject_name, actor_type, actor_id, actor_name, security, value_names, value_values, "
                    "chain_version, prev_hash, hash) VALUES (%s, %s, %s, 'enterprise.sso_changed', 'info', 'hub', "
                    "'x', '', 'hub', '', '', true, %s, %s, 2, %s, %s)",
                    (ev_id, at, at, ["provider", "action"], ["saml", action], prev or b"\x00" * 32, ev_hash),
                )
                cur.execute("UPDATE audit.chain_head SET last_id = %s, chain_id = GREATEST(chain_id, %s), "
                            "chain_hash = %s", (ev_id, ev_id, ev_hash))
    return f"audit.{part}", ev_id


def _stored(kind_prefix=""):
    return [e for e in events.read(limit=1000, **_EXPORT_AUDIT)["events"] if e["kind"].startswith(kind_prefix)]


def _admin_client():
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True})
    policy.save_policy(pol)
    users.create_user("boss_g7", "administrator", password=PASSWORD)
    tok, _ = enterprise_seal.seal_local_browser_session("boss_g7", PASSWORD)
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    c.cookies.set(sessions.SESSION_COOKIE, tok)
    return c


ORIGIN = {"Origin": "https://workshop-hub:8710"}


# ---------------------------------------------------------------- F-008

SECURITY_EMITS = {
    "enterprise.role_changed": {"role": "auditor", "action": "updated"},
    "enterprise.user_changed": {"target": "bob", "action": "updated", "role": "administrator"},
    "enterprise.service_account_changed": {"target": "sa1", "action": "created", "role": "viewer"},
    "enterprise.sso_changed": {"provider": "saml", "action": "saved"},
    "enterprise.session_revoked": {"target": "bob", "session_id": "s1", "reason": "admin"},
    "cert.changed": {"action": "uploaded", "subject": "CN=hub"},
}


def test_f008_activity_audit_off_still_records_and_forwards_security_events(monkeypatch):
    """B's PoC: with activity_audit off every security kind is recorded and forwarded; only activity kinds follow it."""
    pol = policy.load_policy()
    pol["toggles"]["activity_audit"] = False
    pol["toggles"]["siem_forwarding"] = True
    pol["siem"]["webhook_url"] = HOOK
    policy.save_policy(pol)
    forwarded = []
    monkeypatch.setattr(siem, "enqueue", lambda ev=None: forwarded.append(ev["kind"]))
    for kind, data in SECURITY_EMITS.items():
        event_sink.emit(kind, {"type": "hub", "id": "x"}, data, actor=ADMIN)
    event_sink.emit("spool.moved", {"type": "spool", "id": "1"}, {"spool": "1"}, actor=ADMIN)
    recorded = {k: any(e["kind"] == k for e in _stored()) for k in SECURITY_EMITS}
    assert all(recorded.values()), f"security events dropped: {recorded}"
    assert sorted(forwarded) == sorted(SECURITY_EMITS), forwarded
    assert not _stored("spool."), "the switch still governs activity kinds"


def test_f008_the_activity_audit_hint_says_security_events_are_always_recorded():
    root = PKG.parents[1]
    en = json.loads((root / "strings" / "en.json").read_text(encoding="utf-8"))
    hint = en["ent_toggle_activity_audit_hint"]
    assert "always recorded" in hint and "certificate" in hint
    assert hint in (PKG / "shared_static" / "strings.js").read_text(encoding="utf-8")


# ---------------------------------------------------------------- F-007

def test_f007_turning_forwarding_off_is_sent_to_the_siem_before_it_stops(collector):
    """A's PoC through the route: the change that turns forwarding off reaches the SIEM, with what changed."""
    sent, _ = collector
    c = _admin_client()
    _forwarding(True)
    r = c.post("/setup/api/enterprise/toggles", headers=ORIGIN, json={"toggles": {"siem_forwarding": False}})
    assert r.status_code == 200, r.text
    assert policy.load_policy()["toggles"]["siem_forwarding"] is False
    notices = [e for e, _url in sent if e["kind"] == "enterprise.policy_changed"]
    print("forwarded for the change that turned forwarding off:", len(notices))
    assert len(notices) == 1, sent
    assert notices[0]["data"]["state"] == "disabling"
    assert "toggles.siem_forwarding: true -> false" in notices[0]["data"]["changes"]


def test_f007_policy_changed_names_old_and_new_values_and_redacts_secrets():
    c = _admin_client()
    r = c.post("/setup/api/enterprise/toggles", headers=ORIGIN, json={"toggles": {"mfa_enabled": True}})
    assert r.status_code == 200, r.text
    changes = [e["data"].get("changes", "") for e in _stored("enterprise.policy_changed")]
    assert any("toggles.mfa_enabled: false -> true" in ch for ch in changes), changes
    text = siem.policy_changes({"siem": {"webhook_url": "https://a/x?token=1"}, "ldap": {"bind_pw": "s3"}},
                               {"siem": {"webhook_url": "https://b/y"}, "ldap": {"bind_pw": "s4"}})
    assert "s3" not in text and "token=1" not in text and "(redacted)" in text


def test_f007_moving_forwarding_tells_the_old_target_and_then_the_new_one(collector):
    sent, _ = collector
    c = _admin_client()
    _forwarding(True)
    new = "https://siem2.example.test/ingest"
    r = c.post("/setup/api/enterprise/siem", headers=ORIGIN, json={"webhook_url": new})
    assert r.status_code == 200, r.text
    siem.flush(timeout=0)
    old_notice = [e for e, url in sent if url == HOOK and e["data"].get("state") == "retargeting"]
    new_notice = [e for e, url in sent if url == new and e["kind"] == "enterprise.policy_changed"]
    assert old_notice, f"the old target never heard of the move: {sent}"
    assert "siem.webhook_url: https://siem.example.test -> https://siem2.example.test" in old_notice[0]["data"]["changes"]
    assert new_notice, f"the new target never heard of the move: {sent}"


def test_f007_helper_and_backup_events_reach_the_siem(collector):
    """Helper and backup events were written to the store directly and never forwarded."""
    sent, _ = collector
    _forwarding(True)
    event_sink.emit("enterprise.sso_changed", {"type": "hub", "id": "x"}, {"provider": "ldap", "action": "saved"})
    _deliver_all()
    sent.clear()
    event_sink.set_sink(None)                 # the root helper and the backup job run with no sink given
    helper_tx._helper_event("enterprise.policy_changed", {"type": "hub"}, {"setting": "network", "state": "saved"},
                            {"type": "page"})
    backup._emit_event("backup.finished", "hub", {"file": "b.zip", "bytes": "1", "encrypted": "yes"})
    event_sink.set_sink(event_sink.StoreSink())
    _deliver_all()
    kinds = [e["kind"] for e, _url in sent]
    assert "enterprise.policy_changed" in kinds and "backup.finished" in kinds, kinds


# ---------------------------------------------------------------- F-024

def test_f024_a_security_event_the_schema_refuses_is_recorded_as_a_refusal():
    ev = event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "x"}, {"setting": "acme", "nope": "1"})
    assert ev is not None, "a refused security event vanished"
    rejected = _stored("enterprise.audit_rejected")
    assert rejected and rejected[0]["data"]["rejected"] == "enterprise.policy_changed"


def test_f024_cert_expiring_matches_the_schema_and_is_retried_until_written(monkeypatch):
    alert = {"days_left": 5, "threshold": 7, "subject": "CN=hub", "not_after": "2026-12-04T00:00:00Z"}
    monkeypatch.setattr(scheduler.certs, "check_cert_expiry_alerts", lambda: dict(alert))
    scheduler._SENT_CERT_ALERTS.clear()
    monkeypatch.setattr(event_sink, "emit", lambda *a, **k: None)     # nothing written: the day is not yet sent
    scheduler._check_cert_expiry()
    monkeypatch.setattr(event_sink, "emit", _real_emit)
    scheduler._check_cert_expiry()
    got = _stored("cert.expiring")
    assert got, "cert.expiring was dropped (schema) or never retried (dedupe filled first)"
    assert got[0]["severity"] == "bad" and got[0]["data"]["days_left"] == "5"
    assert not _stored("enterprise.audit_rejected")


_real_emit = event_sink.emit
SECURITY = ("auth.", "enterprise.", "cert.", "siem.", "audit.")   # event_kinds.SECURITY_PREFIXES (checked below)

# the positions of kind, subject, actor and data in each emitting call (None: not passed)
_CALLS = {"emit": (1, None, 2), "_emit": (1, None, 2), "emit_stored": (1, None, 2), "_emit_stored": (1, None, 2),
          "write": (1, 2, 3), "_emit_event": (None, 1, 2), "_enterprise_audit": (None, None, 1),
          "_helper_event": (1, 3, 2)}


def _literal(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) for k in node.keys):
        out = {}
        for k, v in zip(node.keys, node.values):
            out[k.value] = v.value if isinstance(v, ast.Constant) else "1"
        return out
    return None


def _security_calls():
    for path in sorted(PKG.rglob("*.py")):
        if "_vendor" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str) and node.args[0].value.startswith(SECURITY)):
                continue
            fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if fn not in _CALLS:
                continue
            yield path, node, fn


def _choice_safe(kind: str, data: dict) -> dict:
    k = event_kinds.get(kind)
    for name, allowed in (k.choices if k else ()):
        if name in data and data[name] not in allowed:
            data[name] = allowed[0]
    return data


def test_f024_every_literal_security_emit_in_the_tree_passes_the_store_schema(tmp_path):
    """A walk of server/spoolwarden: every call that emits or writes a security kind by name, pushed through the
    store's validation with the subject, actor and value names it uses."""
    store = events.EventStore(tmp_path / "ev")
    failures, seen = [], 0
    for path, node, fn in _security_calls():
        kind = node.args[0].value
        s_pos, a_pos, d_pos = _CALLS[fn]
        args = node.args
        kws = {k.arg: k.value for k in node.keywords if k.arg}
        subject = _literal(args[s_pos]) if s_pos is not None and len(args) > s_pos else {"type": "hub"}
        actor = _literal(kws["actor"]) if "actor" in kws else None
        if a_pos is not None and len(args) > a_pos:
            actor = _literal(args[a_pos])
        if d_pos == "kw":
            data = {k: "1" for k in kws}
        elif d_pos is not None and len(args) > d_pos:
            data = _literal(args[d_pos])
        else:
            data = _literal(kws["data"]) if "data" in kws else {}
        subject = subject if isinstance(subject, (dict, str)) else {"type": "hub"}
        actor = actor if isinstance(actor, (dict, str)) else {"type": "hub"}
        data = _choice_safe(kind, dict(data)) if isinstance(data, dict) else {}
        seen += 1
        try:
            store._prepare(kind, subject, actor, data, None, None, None)
        except events.EventError as e:
            failures.append(f"{path.relative_to(PKG)}:{node.lineno} {kind}: {e}")
    assert seen >= 60, f"the walk found only {seen} security emits"
    assert not failures, "\n".join(failures)
    assert event_kinds.SECURITY_PREFIXES == SECURITY


# ---------------------------------------------------------------- F-046

READ_ONLY = {"status", "db status", "audit export", "audit verify", "passkey list"}
# the cluster commands run PostgreSQL itself (pg_ctl, pg_dump, pg_upgrade): test_enterprise_pg_cli.py drives them
CLUSTER = "db "
# `devices` only shows its settings without options; the state-changing form is the one that must leave an event
CHANGING_FORM = {"devices": ["--legacy", "block"]}
# positional values where the first choice is not one this test's Hub can take (no local administrator here)
POSITIONAL = {"policy set": ["admins_local_only", "off"]}
# commands that write nothing while the policy reads (this test's policy does): test_enterprise_policy_repair_pg.py
# drives the one that repairs a damaged policy and checks its event
NOTHING_TO_DO = {"policy repair"}


def _enterprise_subcommands():
    """Every `enterprise` command by name; a command group (db, break-glass, audit, policy) by each of its own."""
    _ap, sub, _ = cli._build_parser()
    ent = sub.choices["enterprise"]
    action = next(a for a in ent._actions if isinstance(a, argparse._SubParsersAction))
    out = {}
    for name, parser in action.choices.items():
        group = next((a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None)
        if group is None:
            out[name] = parser
        else:
            out.update({f"{name} {sub_name}": sub_parser for sub_name, sub_parser in group.choices.items()})
    return out


def _stand_in_removal(m, tmp_path):
    """`enterprise remove` with the split Hub, its cluster, its backup and the mode write stood in for."""
    folder = tmp_path / "removal"
    folder.mkdir()
    db_xml = folder / "database.xml"
    db_xml.write_text("<enterprise-database/>", encoding="utf-8")
    state = datastore_mode.ModeState(datastore_mode.LEGACY_SPLIT,
                                     record=datastore_mode.Record(mode=datastore_mode.LEGACY_SPLIT, generation=1))
    archive = folder / "backup.zip.enc"
    archive.write_bytes(b"backup")
    m.setattr(cmd_enterprise, "_remove_journal_path", lambda: folder / "journal.xml")
    m.setattr(cmd_enterprise, "_remove_enterprise_check_eligible", lambda: (state, db_xml, db_xml.read_bytes()))
    m.setattr(cmd_enterprise, "_remove_enterprise_prepare_cluster", lambda *_a: (None, False))
    m.setattr(cmd_enterprise, "_stop_and_disable_enterprise_units", lambda run=None: [])
    m.setattr(cmd_enterprise, "_verify_encrypted_db_backup", lambda _p, _pw: "ab" * 32)
    m.setattr(enterprise_removal, "unit_state", lambda run=None: ([], []))
    m.setattr(backup, "read_password", lambda: "StrongBackupPass-99")
    m.setattr(backup, "backups_dir", lambda: folder)
    m.setattr(backup, "create", lambda **_kw: archive)
    m.setattr(datastore_mode, "transition_lock", contextlib.nullcontext)
    m.setattr(datastore_mode, "write_record", lambda *_a, **_kw: None)
    if os.name == "nt":    # the record lock is a flock: stood in for, so the other commands stay covered on Windows
        m.setattr(datastore_mode, "record_lock", lambda **_kw: contextlib.nullcontext())


def test_f046_every_state_changing_enterprise_command_leaves_an_audit_event(monkeypatch, tmp_path, capsys):
    from spoolwarden.enterprise import store as ent_store
    from spoolwarden.enterprise.store import break_glass
    from spoolwarden.enterprise.store.repos import credentials as cred_repo

    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    # as root the command line writes its events through the helper role (the only writer of the command-line actor)
    monkeypatch.setattr(events.PgEventStore, "_open_write", staticmethod(lambda st: ent_store.get("helper").write.helper()))
    monkeypatch.setattr(enterprise_ops, "_ask_new_password", lambda prompt="": "another-long-passphrase-42")
    monkeypatch.setattr(secret_input, "ask", lambda prompt="": "another-long-passphrase-42")
    monkeypatch.setenv("SUDO_USER", "opsadmin")
    alice = users.create_user("alice_g7", "viewer", password=PASSWORD)
    pk_user = users.create_user("pk_user_g7", "viewer", password=PASSWORD)
    with ent_store.get("helper").write.helper() as tx:
        seeded_cred = cred_repo.create_webauthn_credential(
            tx,
            pk_user["id"],
            name="Seeded Passkey",
            cred_id=b"seeded-cred-id",
            public_key=b"seeded-pub-key",
            sign_count=0,
            rp_id="localhost",
            aaguid=None,
            transports=("internal",),
            uv=True,
            backup_eligible=False,
            backup_state=False,
        )
    # key-export writes the file key-import (parsed after it) reads
    key_file = str(tmp_path / "hub.key")
    forms = {**CHANGING_FORM, "key-export": ["--out", key_file]}
    files = {"key-import": key_file}
    positional_overrides = {**POSITIONAL, "passkey remove": ["pk_user_g7", seeded_cred.id]}
    pol = policy.load_policy()          # ldap-claim re-keys accounts to the configured directory: one must be set
    pol["ldap"]["url"] = "ldaps://dir.example.test"
    policy.save_policy(pol)
    commands = _enterprise_subcommands()
    assert READ_ONLY | NOTHING_TO_DO <= set(commands)
    missing = {}
    for name, parser in commands.items():
        if name in READ_ONLY or name in NOTHING_TO_DO or name.startswith(CLUSTER):
            continue
        positional = [a for a in parser._actions if not a.option_strings and a.dest != "help"]
        flags = ["--yes"] if any("--yes" in a.option_strings for a in parser._actions) else []
        flags += forms.get(name, [])
        if name == "break-glass clear":
            # Only older installations leave this override. Exclude its creation from the clear command's audit.
            break_glass.set_login_off(reason="legacy override", actor="fixture")
            assert break_glass.break_glass_path().is_file()
        before = events.last_id()
        # Retired login overrides must refuse before writing policy, a marker or an audit event.
        if name in ("disable-login", "setup-code-fallback"):
            from spoolwarden.enterprise.policy.break_glass import _setup_code_fallback_path
            marker = break_glass.break_glass_path() if name == "disable-login" else _setup_code_fallback_path()
            assert not marker.exists()
            original_policy = policy.load_policy()
            capsys.readouterr()
            extra = ["on"] if name == "setup-code-fallback" else []
            assert cli._main(["enterprise", name, *extra, *flags]) == 1
            assert "reset-password" in capsys.readouterr().err
            assert policy.load_policy() == original_policy and not marker.exists()
            assert events.last_id() == before
            if name == "disable-login":
                continue
            positional_overrides[name] = ["off"]
        if name == "remove":
            # this Hub is not a saved-off split one: the removal's steps are stood in for, its event is real
            with monkeypatch.context() as m:
                _stand_in_removal(m, tmp_path)
                assert cli._main(["enterprise", name, *flags]) == 0
        if name == "key-start-anew":
            # only a Hub without its master key starts anew, and the word is typed
            from spoolwarden import output
            from spoolwarden.enterprise import secrets_store
            with monkeypatch.context() as m:
                secrets_store._master_key_path().unlink()
                m.setattr(output, "confirm", lambda *_a, **_kw: None)
                assert cli._main(["enterprise", name, *flags]) == 0
        rc = 0 if name in ("remove", "key-start-anew") else None
        for who in [] if rc == 0 else ("alice_g7", f"new_{name.replace('-', '_')}"):
            # Use the first supported choice unless the command needs a particular state.
            values = positional_overrides.get(name) or [a.choices[0] if a.choices else files.get(name, who) for a in positional]
            argv = ["enterprise", *name.split(" ")] + list(values) + flags
            rc = cli._main(argv)
            if rc == 0 or not positional:
                break
        assert rc == 0, f"enterprise {name} failed ({rc})"
        evs = [e for e in events.read(since=before, limit=1000, **_EXPORT_AUDIT)["events"] if e["kind"].startswith("enterprise.")]
        ok = [e for e in evs if e["actor"]["type"] == "cli" and e["actor"]["name"] == "opsadmin"]
        if name == "break-glass clear":
            assert not break_glass.break_glass_path().exists()
            assert any(e["kind"] == "enterprise.break_glass" for e in ok)
        if not ok:
            missing[name] = [e["kind"] for e in evs]
    assert not missing, f"break-glass commands without an audit event: {missing}"


# ---------------------------------------------------------------- F-014

def test_f014_an_outage_delays_events_and_loses_none(collector):
    """B: the sender fails for 10 events, then works: all 10 reach the collector (A: or a gap event)."""
    sent, down = collector
    _forwarding(True)
    event_sink.emit("enterprise.sso_changed", {"type": "hub", "id": "x"}, {"provider": "ldap", "action": "saved"})
    _deliver_all()
    sent.clear()
    down[0] = True
    for i in range(10):
        event_sink.emit("enterprise.user_changed", {"type": "hub", "id": f"u{i}"},
                        {"target": f"u{i}", "action": "updated"}, actor=ADMIN)
        _deliver_all()
    assert not sent
    down[0] = False
    _deliver_all()
    got = [e["subject"]["id"] for e, _url in sent if e["kind"] == "enterprise.user_changed"]
    gaps = [e for e, _url in sent if e["kind"] == "siem.gap"]
    assert got == [f"u{i}" for i in range(10)] or gaps, f"delivered after the outage: {got}"


def test_f014_restart_resumes_from_the_stored_cursor(collector):
    sent, down = collector
    _forwarding(True)
    event_sink.emit("enterprise.sso_changed", {"type": "hub", "id": "x"}, {"provider": "ldap", "action": "saved"})
    siem.flush(timeout=0)
    down[0] = True
    event_sink.emit("enterprise.sso_changed", {"type": "hub", "id": "y"}, {"provider": "oidc", "action": "saved"})
    assert siem.flush(timeout=0) is False
    # kept in audit.siem_target, which replaces siem-cursor.xml (storage design 3.1, D-06): a restart starts here
    with get_store("service").read.task("siem", consistency="fresh") as tx:
        cursor = siem_repo.get_target(tx, "webhook")
    assert cursor is not None and cursor.failures == 1
    down[0] = False
    sent.clear()
    assert siem.flush(timeout=0) is True
    assert [e["subject"]["id"] for e, _u in sent] == ["y"]


def test_f014_events_pruned_before_they_were_sent_are_reported_as_a_gap(collector, pg_role_conn):
    """With Enterprise on the retention run never drops a partition holding an event a SIEM target has not been sent
    (storage design 6.3, step 1), so no event is pruned unsent and no gap arises; once it is sent, it may go."""
    _forwarding(True)
    siem.mark_start()                                      # the cursor starts at the events written from now on
    part, ev_id = _old_partition_event(pg_role_conn, datetime(2023, 1, 15, tzinfo=timezone.utc), "unsent")
    rep = health.run_maintenance(include_drill=False)
    assert part not in rep.partitions_dropped
    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (part,))
            assert cur.fetchone()[0] is not None
            cur.execute("SELECT count(*) FROM audit.event WHERE id = %s", (ev_id,))
            assert cur.fetchone()[0] == 1
    assert siem.dropped_count() == 0
    with pg_role_conn("sw_owner") as conn:          # the target has taken it now
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("UPDATE audit.siem_target SET last_id = %s WHERE target = 'webhook'", (ev_id,))
    assert part in health.run_maintenance(include_drill=False).partitions_dropped


def test_f014_repeated_failures_make_the_checks_row_need_a_look(collector):
    _sent, down = collector
    _forwarding(True)
    down[0] = True
    for i in range(siem._ALERT_AFTER):
        event_sink.emit("enterprise.sso_changed", {"type": "hub", "id": "x"}, {"provider": "ldap", "action": "saved"})
        siem.flush(timeout=0)
    st = siem.status()
    assert st["failing"] and st["failures"] >= siem._ALERT_AFTER and st["waiting"] >= 1
    rows = {r.key: r for r in status.siem_rows()}
    assert rows["hub.siem-forwarding"].state == status.FAIL
    down[0] = False
    siem.flush(timeout=0)
    assert {r.key: r for r in status.siem_rows()}["hub.siem-forwarding"].state == status.OK


# ---------------------------------------------------------------- F-015

def _export_rows():
    text = history_tab._export_enterprise_activity(days=30, **_EXPORT_AUDIT)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert rows and "payload" in rows[0], "the export does not carry the hashed fields"
    return rows


def _check(rows, anchor=None) -> bool:
    """An auditor's own check of an export (independent of siem.verify_chain)."""
    prev = None
    for r in sorted(rows, key=lambda r: int(r["id"])):
        if hashlib.sha256((r["prev_hash"] + r["payload"]).encode("utf-8")).hexdigest() != r["entry_hash"]:
            return False
        if prev is not None and r["prev_hash"] != prev["entry_hash"]:
            return False
        prev = r
    if anchor is not None:
        match = [r for r in rows if int(r["id"]) == anchor["head_id"]]
        if not match or match[0]["entry_hash"] != anchor["head_hash"]:
            return False
    return True


def _three_events():
    for who in ("alice", "bob", "carol"):
        event_sink.emit("enterprise.user_changed", {"type": "hub", "id": who},
                        {"target": who, "action": "updated", "role": "viewer"}, actor=ADMIN)


def test_f015_an_edited_stored_event_fails_verification(pg_role_conn):
    """Tamper with one stored event row in PostgreSQL audit.event; export verification fails."""
    _three_events()
    rows = _export_rows()
    assert siem.verify_chain(rows)
    with pg_role_conn("sw_owner") as conn:
        conn.execute("ALTER TABLE audit.event DISABLE TRIGGER USER")
        conn.execute("UPDATE audit.event SET subject_name = 'mallory' WHERE id = 2")
        conn.execute("ALTER TABLE audit.event ENABLE TRIGGER USER")
        conn.commit()
    rows2 = _export_rows()
    assert not siem.verify_chain(rows2)


def test_f015_a_rewritten_chain_fails_against_the_anchor_the_siem_holds(collector, pg_role_conn):
    """Export, anchor, forge a consistent chain in audit.event, export again: earlier SIEM anchor fails verification."""
    sent, _ = collector
    _forwarding(True)
    _three_events()
    siem_pump._maybe_anchor()
    siem.flush(timeout=0)
    anchors = [e["data"] for e, _u in sent if e["kind"] == "siem.anchor"]
    assert anchors, "no anchor was sent to the SIEM"
    anchor = {"head_id": int(anchors[0]["head_id"]), "head_hash": anchors[0]["head_hash"]}
    assert siem.verify_chain(_export_rows(), [anchor])
    with pg_role_conn("sw_owner") as conn:
        conn.execute("ALTER TABLE audit.event DISABLE TRIGGER USER")
        conn.execute("UPDATE audit.event SET subject_name = 'mallory' WHERE id = 2")
        # Recompute chain hashes in PG over the forged row
        evs = conn.execute(
            "SELECT id, at, kind, severity, ARRAY[subject_type, subject_id, subject_name], "
            "ARRAY[actor_type, actor_id, actor_name], "
            "CASE WHEN condition_key IS NULL THEN NULL ELSE ARRAY[condition_key, condition_state] END, "
            "undo_of, value_names, value_values FROM audit.event WHERE security ORDER BY id"
        ).fetchall()
        prev = bytes(32)
        for row in evs:
            payload = conn.execute(
                "SELECT audit.payload_v2(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", row
            ).fetchone()[0]
            new_h = hashlib.sha256(bytes(prev) + bytes(payload)).digest()
            conn.execute("UPDATE audit.event SET prev_hash = %s, hash = %s WHERE id = %s", (prev, new_h, row[0]))
            prev = new_h
        conn.execute("ALTER TABLE audit.event ENABLE TRIGGER USER")
        conn.commit()
    rows = _export_rows()
    assert siem.verify_chain(rows)
    assert not siem.verify_chain(rows, [anchor])


# ---------------------------------------------------------------- F-025

def test_f025_audit_retention_is_applied_by_the_daily_prune(pg_role_conn):
    """D-07, F104: siem.retention_days decides the Enterprise retention when set (here shorter than events.keep_days), at least 365 days;
    the retention run drops a monthly audit.event partition wholly older than it (storage design 6.3; the month
    files of the base install are not used with Enterprise on)."""
    pol = policy.load_policy()
    pol["siem"]["retention_days"] = 365
    policy.save_policy(pol)
    assert watch.keep_days_now(config.load()) >= 365
    keep = config.keep_days(config.load())
    assert keep > 365 and health.effective_audit_keep_days(keep, 365) == 365
    now = datetime.now(timezone.utc)
    month = (now - timedelta(days=397)).replace(day=1)           # ends 366..397 days ago: inside keep_days, not 365
    end = (month + timedelta(days=32)).replace(day=1)
    assert now - timedelta(days=keep) < end < now - timedelta(days=365)
    part, _ev_id = _old_partition_event(pg_role_conn, month, "old")
    assert part in health.run_maintenance(include_drill=False).partitions_dropped, \
        "siem.retention_days was not applied (events.keep_days kept the month)"


# ---------------------------------------------------------------- F-059 (e)

def test_f059e_tls_syslog_uses_octet_counting_and_cef_src_is_an_address(monkeypatch):
    wire = []

    class _Sock:
        def settimeout(self, t):
            pass

        def sendall(self, b):
            wire.append(b)

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Ctx:
        def wrap_socket(self, sock, server_hostname=None):
            return _Sock()

    monkeypatch.setattr(siem_transport.socket, "create_connection", lambda *a, **k: _Sock())
    # direct mode resolves the name inside the egress wrapper (F-082, E15): the made-up host answers a public address
    monkeypatch.setattr(siem_transport.socket, "getaddrinfo", lambda host, *a, **k: [(siem_transport.socket.AF_INET, siem_transport.socket.SOCK_STREAM,
                                                                         6, "", ("203.0.113.9", 0))])
    monkeypatch.setattr(siem_transport, "_ssl_context", lambda: _Ctx())
    ev = {"kind": "auth.login", "at": "2026-01-01T12:00:00Z", "actor": {"type": "user", "name": "alice"},
          "subject": {"type": "hub", "id": "usr_1"}, "data": {"method": "local", "ip": "10.0.0.9"}}
    siem_transport._send_syslog(ev, {"syslog_host": "siem.example.test", "syslog_port": 6514, "syslog_tls": True})
    frame = wire[-1]
    length, _, msg = frame.partition(b" ")
    assert length.isdigit() and int(length) == len(msg) and msg.startswith(b"<134>1 ") and not msg.endswith(b"\n")
    siem_transport._send_syslog(ev, {"syslog_host": "siem.example.test", "syslog_port": 514, "syslog_tls": False})
    assert wire[-1].startswith(b"<134>1 ") and wire[-1].endswith(b"\n")
    cef = siem_formatters._format_payload(ev, "cef")
    assert " src=10.0.0.9 " in cef and "cs2=user cs2Label=actorType" in cef and "src=user" not in cef
    no_ip = siem_formatters._format_payload({**ev, "data": {"method": "local"}}, "cef")
    assert "src=" not in no_ip


def test_f059e_syslog_without_tls_is_allowed_but_the_status_view_warns():
    _forwarding(True, syslog_host="siem.example.test", syslog_tls=False, webhook_url="")
    assert "syslog_without_tls" in siem.status()["warnings"]
    rows = {r.key: r for r in status.siem_rows()}
    assert rows["hub.siem-tls"].state == status.FAIL


# ---------------------------------------------------------------- policy, restore and chain follow-ups

def _notices(sent, state="disabling"):
    return [e for e, _url in sent if e["kind"] == "enterprise.policy_changed" and e["data"].get("state") == state]


@pytest.mark.parametrize("body", [
    {"toggles": {"siem_forwarding": False}, "policy": {"toggles": {"siem_forwarding": True}}},   # precedence
    {"policy": {"toggles": {"siem_forwarding": "off"}}},                                        # a spelling
    {"policy": {"toggles": {"siem_forwarding": "0"}}},
], ids=["precedence", "off", "zero"])
def test_f007_r2_the_notice_follows_the_policy_the_helper_saves(collector, body):
    """F-007-1/2: the decision is taken from the normalized policy the helper will save."""
    sent, _ = collector
    c = _admin_client()
    _forwarding(True)
    r = c.post("/setup/api/enterprise/toggles", headers=ORIGIN, json=body)
    assert r.status_code == 200, r.text
    assert policy.load_policy()["toggles"]["siem_forwarding"] is False
    assert _notices(sent), f"forwarding was switched off with no notice: {[e['kind'] for e, _ in sent]}"


def test_f007_r2_switching_the_module_off_on_the_page_is_sent_first(collector, monkeypatch):
    """F-007-3, the setup page: the module goes off, forwarding with it; the SIEM hears of it before."""
    sent, _ = collector
    monkeypatch.setattr(helper_jobs, "_start_apply", lambda checked=False: None)     # no apply in a test
    c = _admin_client()
    _forwarding(True)
    r = c.post("/setup/api/modules", headers=ORIGIN, json={"name": "enterprise", "on": False})
    assert r.status_code == 200, r.text
    assert not (config.load().get("modules") or {}).get("enterprise")
    got = _notices(sent)
    assert got and got[0]["data"]["setting"] == "enterprise_module", [e["kind"] for e, _ in sent]


def test_f007_r2_any_save_that_switches_the_module_off_is_sent_first(collector):
    """F-007-3, every other path (`spoolwarden features off`, menus, presets): all save through config.save."""
    sent, _ = collector
    _forwarding(True)
    cfg = config.load()
    cfg["modules"] = {k: v for k, v in (cfg.get("modules") or {}).items() if k != "enterprise"}
    config.save(cfg)
    got = _notices(sent)
    assert got and "modules.enterprise: true -> false" in got[0]["data"]["changes"]
    sent.clear()
    config.save(cfg)                       # already off: nothing more to say
    assert not _notices(sent)


def test_f007_r2_a_restore_that_stops_forwarding_tells_the_siem_set_before(collector, tmp_path, monkeypatch):
    """F-007-4: a backup whose policy has forwarding off cannot stop forwarding. The policy lives in the database
    now, and a restore carries the live policy over the restored history (storage design revision 5, 11.5,
    never-wider rules: "Policy and roles are always carried"), so forwarding stays on, the SIEM set before keeps
    receiving, and no restore notice claims it stopped."""
    import sqlite3
    sent, _ = collector
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    native_inventory(tmp_path, monkeypatch)
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    _forwarding(False)
    backup.write_password("restore-pw-1234")       # with Enterprise on a backup needs its password (storage design 11.3)
    z = backup.create()
    _forwarding(True)
    sent.clear()
    assert backup.restore(z, yes=True, run=lambda cmd: 0) == 0
    after = policy.load_policy()
    assert after["toggles"]["siem_forwarding"] is True, "the live policy is carried over the restored one"
    assert after["siem"]["webhook_url"] == HOOK
    assert not [e for e, _url in sent if e["kind"] == "enterprise.policy_changed"
                and e["data"].get("setting") == "restore"], "nothing stopped or moved forwarding"
    assert not [e for e in _stored("enterprise.policy_changed") if e["data"].get("setting") == "restore"]


def test_f007_a_database_restore_that_stops_forwarding_is_noticed_from_the_restored_state(collector, tmp_path,
                                                                                         monkeypatch):
    """F-007-4, a restore whose database puts forwarding off (disaster mode carries the backup's policy): the
    notice compares with the policy the Enterprise restore put in place, so it is taken after that restore, and the
    SIEM set before hears that forwarding stopped. The database restore is replaced by one that installs that policy;
    the notice taken before it would have found nothing changed."""
    import sqlite3
    from spoolwarden import backup_io
    sent, _ = collector
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    for mod in (backup, backup.archive, backup.policy, backup.restore_flow):
        monkeypatch.setattr(mod, "host", lambda: "kitbox")
    native_inventory(tmp_path, monkeypatch)
    cfg = config.load()
    cfg["modules"] = {"server": True, "enterprise": True}
    config.save(cfg)
    _forwarding(True)
    backup.write_password("restore-pw-1234")
    z = backup.create()
    order = []

    def restored_policy_off(dump_path, check_only=False):
        if check_only:                      # the zip restore's check before it swaps files: no refusal
            return ""
        order.append("enterprise_restore")
        _forwarding(False)                  # the policy the restored database holds

    real_notice = siem.notice_restore

    def notice(before):
        order.append("notice")
        return real_notice(before)

    monkeypatch.setattr(backup_io, "enterprise_restore", restored_policy_off)
    monkeypatch.setattr(siem, "notice_restore", notice)
    sent.clear()
    assert backup.restore(z, yes=True, run=lambda cmd: 0) == 0
    assert order == ["enterprise_restore", "notice"], order
    got = [e for e, url in sent if e["kind"] == "enterprise.policy_changed" and e["data"].get("setting") == "restore"]
    assert got and got[0]["data"]["state"] == "disabling", [e["kind"] for e, _u in sent]
    assert "toggles.siem_forwarding: true -> false" in got[0]["data"]["changes"]


def test_f007_audit_state_never_opens_the_store_with_the_module_off(monkeypatch):
    """Revision 5 15.2 and the Enterprise-off rule: with the module off the SIEM state reads no policy (the store is
    not opened), forwards nothing, and a restore that turned the module off is noticed from the module alone."""
    _forwarding(True)
    before = siem.audit_state()
    assert before["module"] is True and siem_config._forwards(before)
    cfg = config.load()
    cfg["modules"] = {k: v for k, v in (cfg.get("modules") or {}).items() if k != "enterprise"}
    monkeypatch.setattr(config, "load", lambda: cfg)       # as the restored files leave it

    def no_store(*a, **k):
        raise AssertionError("the policy was read with the module off")

    monkeypatch.setattr(policy, "load_policy", no_store)
    after = siem.audit_state()
    assert after == {"module": False, "policy": {}} and not siem_config._forwards(after)
    routes = []
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, to: routes.append((ev["data"], to.get("webhook_url"))))
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, subject, data, **kw: {"id": 1, "kind": kind,
                                                                                      "data": data})
    ev = siem.notice_restore(before)
    assert ev is not None and ev["data"]["state"] == "disabling"
    assert ev["data"]["changes"] == "modules.enterprise: true -> false"
    assert routes and routes[0][1] == HOOK, routes


def test_f007_r2_redaction_names_secret_fields_only():
    """F-007-5: security switches show their values; certificates show as fingerprints."""
    cert = "-----BEGIN CERTIFICATE-----\nTUlJQ2VydA==\n-----END CERTIFICATE-----"
    text = siem.policy_changes(
        {"toggles": {"allow_legacy_device_tokens": True}, "saml": {"idp_cert_pem": ""},
         "ldap": {"bind_pw": "s3"}, "siem": {"webhook_url": "https://u:pw@a.example/x?token=1"}},
        {"toggles": {"allow_legacy_device_tokens": False}, "saml": {"idp_cert_pem": cert},
         "ldap": {"bind_pw": "s4"}, "siem": {"webhook_url": "https://b.example/y"}})
    assert "toggles.allow_legacy_device_tokens: true -> false" in text
    assert re.search(r"saml\.idp_cert_pem: none -> sha256:[0-9a-f]{16}", text), text
    assert "ldap.bind_pw: (redacted) -> (redacted)" in text
    assert "siem.webhook_url: https://a.example -> https://b.example" in text
    assert "s3" not in text and "pw@" not in text and "token=1" not in text


@pytest.mark.parametrize("drop", [{3, 4}, {3}], ids=["truncated", "anchored-event-deleted"])
def test_f015_r2_a_forged_chain_without_the_anchored_event_fails(collector, drop, pg_role_conn):
    """F-015-1: edit event 2, delete the anchored event in PG, rebuild the chain: verification against anchor fails."""
    sent, _ = collector
    _forwarding(True)
    _three_events()
    siem_pump._maybe_anchor()
    siem.flush(timeout=0)
    a = next(e["data"] for e, _u in sent if e["kind"] == "siem.anchor")
    anchor = {"head_id": int(a["head_id"]), "head_hash": a["head_hash"]}
    assert anchor["head_id"] == 3 and siem.verify_chain(_export_rows(), [anchor])
    with pg_role_conn("sw_owner") as conn:
        conn.execute("ALTER TABLE audit.event DISABLE TRIGGER USER")
        conn.execute("UPDATE audit.event SET subject_name = 'mallory' WHERE id = 2")
        conn.execute("DELETE FROM audit.event WHERE id = ANY(%s)", (list(drop),))
        evs = conn.execute(
            "SELECT id, at, kind, severity, ARRAY[subject_type, subject_id, subject_name], "
            "ARRAY[actor_type, actor_id, actor_name], "
            "CASE WHEN condition_key IS NULL THEN NULL ELSE ARRAY[condition_key, condition_state] END, "
            "undo_of, value_names, value_values FROM audit.event WHERE security ORDER BY id"
        ).fetchall()
        prev = bytes(32)
        for row in evs:
            payload = conn.execute(
                "SELECT audit.payload_v2(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", row
            ).fetchone()[0]
            new_h = hashlib.sha256(bytes(prev) + bytes(payload)).digest()
            conn.execute("UPDATE audit.event SET prev_hash = %s, hash = %s WHERE id = %s", (prev, new_h, row[0]))
            prev = new_h
        conn.execute("ALTER TABLE audit.event ENABLE TRIGGER USER")
        conn.commit()
    rows = _export_rows()
    assert siem.verify_chain(rows)
    assert not siem.verify_chain(rows, [anchor])


def test_f015_r2_a_rendered_column_that_disagrees_with_the_payload_fails():
    _three_events()
    rows = _export_rows()
    assert siem.verify_chain(rows)
    rows[0]["kind"] = "enterprise.role_changed"
    assert not siem.verify_chain(rows)


def test_f025_r2_turning_the_module_on_never_shortens_the_history():
    """D8/D-07: retention unset (0) follows events.keep_days (with Enterprise 365-day floor)."""
    assert policy.load_policy()["siem"]["retention_days"] == 0
    assert getattr(policy, "SIEM_RETENTION_DEFAULT_DAYS", None) == policy.DEFAULTS["siem"]["retention_days"] == 0
    assert watch.keep_days_now(config.load()) >= 365


# ---------------------------------------------------------------- input checks and signing follow-ups

@pytest.mark.parametrize("forwarding", [False, True], ids=["forwarding-off", "forwarding-on"])
def test_f007_r3_an_invalid_webhook_address_is_refused_and_the_attempt_recorded(collector, forwarding):
    """F-007-1: port 99999 gave a 500 and (forwarding off) a saved policy with no event."""
    c = _admin_client()
    _forwarding(forwarding)
    before = policy.load_policy()["siem"]["webhook_url"]
    r = c.post("/setup/api/enterprise/siem", headers=ORIGIN, json={"webhook_url": "https://siem.example.test:99999/x"})
    assert r.status_code == 400, r.text
    assert policy.load_policy()["siem"]["webhook_url"] == before, "an invalid address was saved"
    refused = [e for e in _stored("enterprise.policy_changed") if e["data"].get("state") == "refused"]
    assert refused and "99999" not in refused[0]["data"].get("changes", "")


def test_f007_r3_webhook_paths_and_queries_never_go_into_events():
    """F-007-2: collectors carry the token in the path."""
    text = siem.policy_changes({"siem": {"webhook_url": "https://hooks.example/services/T00/B00/s3cr3tPathToken?k=v"}},
                               {"siem": {"webhook_url": "https://hooks.example:8443/services/T00/B00/n3wPathToken"}})
    assert text == "siem.webhook_url: https://hooks.example -> https://hooks.example:8443", text
    assert siem.policy_changes({"siem": {"webhook_url": "https://x.example:99999/a"}}, {"siem": {"webhook_url": ""}})


def test_f007_r3_a_new_webhook_secret_is_announced_before_it_signs(collector, monkeypatch):
    """F-007-3: the secret changed after the save, and the only event was signed with the new one."""
    sent, _ = collector
    seen_secret = []
    real = siem_transport._send_webhook

    def recording(event, cfg):
        seen_secret.append((event["data"].get("setting"), users.get_secret("siem_webhook_secret")))
        real(event, cfg)
    monkeypatch.setattr(siem_transport, "_send_webhook", recording)
    c = _admin_client()
    users.set_secret("siem_webhook_secret", "old-secret")
    _forwarding(True)
    r = c.post("/setup/api/enterprise/siem", headers=ORIGIN, json={"webhook_secret": "new-secret"})
    assert r.status_code == 200, r.text
    assert users.get_secret("siem_webhook_secret") == "new-secret"
    assert ("siem_webhook_secret", "old-secret") in seen_secret, seen_secret
    notice = [e for e, _u in sent if e["data"].get("setting") == "siem_webhook_secret"]
    assert notice and "new-secret" not in json.dumps(notice[0]) and "old-secret" not in json.dumps(notice[0])


def test_f007_r3_a_new_ca_bundle_is_announced_before_it_is_trusted(collector, tmp_path):
    sent, _ = collector
    c = _admin_client()
    _forwarding(True)
    pem = (tmp_path / "etc" / "cert.pem").read_text()
    r = c.post("/setup/api/enterprise/certs/ca", headers=ORIGIN, json={"ca_pem": pem})
    assert r.status_code == 200, r.text
    notice = [e for e, _u in sent if e["kind"] == "enterprise.policy_changed" and e["data"].get("setting") == "ca_bundle"]
    assert notice and notice[0]["data"]["state"] == "changing"


def test_f007_r3_the_delivery_fields_are_one_list():
    # section.field since F-065 (the egress proxy is a delivery field too)
    assert set(siem.DELIVERY_POLICY_FIELDS) >= {"siem.syslog_host", "siem.syslog_port", "siem.syslog_tls",
                                                "siem.webhook_url", "siem.format", "network.egress_proxy"}
    assert set(siem.DELIVERY_SECRETS) == {"siem_webhook_secret", "ca_bundle"}


@pytest.mark.parametrize("column,value", [("actor_name", "mallory"), ("subject_name", "nobody"),
                                          ("details", "nothing happened"), ("id", "99"), ("at", "2020-01-01T00:00:00Z"),
                                          ("kind", "enterprise.role_changed")])
def test_f015_r3_an_edit_to_any_shown_column_fails_verification(column, value):
    """F-015: actor_name, subject_name and details were not checked against the payload."""
    _three_events()
    rows = _export_rows()
    assert siem.verify_chain(rows)
    rows[1][column] = value
    assert not siem.verify_chain(rows), f"an edited {column} still verifies"


def test_f015_r3_a_column_the_hash_does_not_cover_fails():
    _three_events()
    rows = _export_rows()
    rows[0]["note"] = "trust me"
    assert not siem.verify_chain(rows)
