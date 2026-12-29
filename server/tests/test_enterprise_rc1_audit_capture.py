"""Audit capture on PostgreSQL: spools drained by their own writer, refused events kept, value names, refused helper
operations, SCIM changes written by the helper, bounded feed reads, the SIEM cursor and the notes root trusts."""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import enterprise_seal
import pytest

from spoolwarden import audit_read, config, event_sink, events, pairing, setup_code, helper as setup_helper
from spoolwarden.helper import ops_enterprise_policy
from spoolwarden.enterprise import policy, scheduler, scim, secrets_store, siem, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.signin import lockout as signin_lockout
from spoolwarden.enterprise.siem import config as siem_config, pump as siem_pump, transport as siem_transport
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import audit_spool, health
from spoolwarden.enterprise.store.errors import ConstraintViolation, PermissionDenied, StoreError
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.enterprise.store.repos import federation as fed_repos
from spoolwarden.enterprise.store.repos import ops as ops_repo
from spoolwarden.enterprise.store.repos import siem as siem_repo

CODE = "24681357"
SCIM_TOKEN = "scim-token-rc1"


@pytest.fixture
def ent(pg_store, tmp_path, monkeypatch, provision_audit_parent):
    """Enterprise on over the test database, the helper reached in-process, a baseline policy saved."""
    for name in ("state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    etc = Path(os.environ["FK_ETC"])            # where pg_db wrote database.xml (root maintenance reads it)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    provision_audit_parent()
    pairing.make_cert("fkhost", [], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    setup_code.write(CODE)
    secrets_store._load_or_create_kek(create=True)
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    event_sink.set_sink(None)
    setup_helper._REPLY_EVENTS.clear()
    _save_policy(pg_store)
    _join_service_drain()
    try:
        yield pg_store
    finally:
        _join_service_drain()
        event_sink.set_sink(None)
        helper_client.set_transport(None)


def _save_policy(pg_store, *, toggles: dict | None = None, siem_cfg: dict | None = None,
                 saml_issuer: str = "") -> None:
    with pg_store["helper"].write.helper() as tx:
        pol = policy._normalize_policy(policy.DEFAULTS)
        pol["toggles"]["admins_local_only"] = False
        pol["toggles"].update(toggles or {})
        pol["siem"].update(siem_cfg or {})
        if saml_issuer:
            pol["saml"]["idp_entity_id"] = saml_issuer
        ops_enterprise_policy._pg_save_policy(tx, pol, actor_type="installer", actor_id="test", actor_name="test",
                                     reason="test")


def _join_service_drain() -> None:
    t = getattr(audit_spool, "_service_drain_thread", None)
    if t is not None:
        t.join(timeout=30)


def _events(pg_store, kind: str) -> list:
    with pg_store["helper"].read.helper() as tx:
        return [e for e in events_repo.read(tx, since_id=0, limit=1000) if e.kind == kind]


def _written_by(pg_role_conn, event_id: int) -> str:
    with pg_role_conn("postgres") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT written_by FROM audit.event WHERE id = %s", (event_id,))
            return str(cur.fetchone()[0])


# ---------------------------------------------------------------- RF-023: the service drains its own spool


def test_service_spool_drains_after_a_service_write_and_on_the_scheduler_tick(ent, monkeypatch):
    t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    audit_spool.spool_event(
        kind="auth.login_failed", severity="warn",
        subject={"type": "hub", "id": "auth", "name": "auth"}, actor={"type": "hub", "id": "", "name": ""},
        data={"username": "outage-1", "reason": "store_down"}, at=t0, source="service",
    )
    assert audit_spool.backlog_count(source="service") == 1

    # the store is back: the first write of the service drains what it spooled meanwhile
    with ent["service"].write.task("maintenance"):
        pass
    _join_service_drain()
    assert audit_spool.backlog_count(source="service") == 0
    got = [e for e in _events(ent, "auth.login_failed") if e.values.get("username") == "outage-1"]
    assert len(got) == 1 and got[0].values.get("spooled") == "1"

    # and the scheduler's tick drains it too, with no write in between
    audit_spool.spool_event(
        kind="auth.login_failed", severity="warn",
        subject={"type": "hub", "id": "auth", "name": "auth"}, actor={"type": "hub", "id": "", "name": ""},
        data={"username": "outage-2", "reason": "store_down"}, at=t0 + timedelta(seconds=1), source="service",
    )
    monkeypatch.setattr(scheduler, "_root", lambda: False)
    assert scheduler._drain_service_spool() == 1
    assert audit_spool.backlog_count(source="service") == 0
    assert [e.values.get("spooled") for e in _events(ent, "auth.login_failed")
            if e.values.get("username") == "outage-2"] == ["1"]


# ---------------------------------------------------------------- RF-024: one refused file never wedges maintenance


def _partitions(pg_role_conn) -> set[str]:
    with pg_role_conn("postgres") as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE i.inhparent = 'audit.event'::regclass"
            )
            return {str(r[0]) for r in cur.fetchall()}


def _month_name(dt: datetime) -> str:
    return f"event_y{dt.year:04d}m{dt.month:02d}"


def test_maintenance_defers_root_spool_while_restore_holds_gate(ent, monkeypatch):
    from spoolwarden.enterprise.store.health import pg_checks

    monkeypatch.setattr(pg_checks, "_monthly_drill_due", lambda conn, now: False)
    folder = audit_spool.spool_dir("root")

    def contents():
        return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}

    def replayed():
        return [e.values.get("state") for e in _events(ent, "enterprise.break_glass")
                if e.values.get("spooled") == "1"]

    now = datetime.now(timezone.utc)
    for offset, state in enumerate(("on", "off")):
        audit_spool.spool_event(
            kind="enterprise.break_glass", severity="warn",
            subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
            actor={"type": "cli", "id": "root", "name": "root"},
            data={"state": state}, at=now - timedelta(seconds=10 - offset), source="root",
        )
    assert audit_spool.backlog_count(source="root") == 2
    before = contents()
    with audit_spool.restore_guard():
        busy = health.run_maintenance()
        assert any(e.values.get("action") == "maintain" for e in _events(ent, "enterprise.db_state"))
        assert (busy.spool_drained, busy.spool_broken) == (0, 0)
        assert contents() == before
        assert not replayed()

    released = health.run_maintenance()
    assert (released.spool_drained, released.spool_broken) == (2, 0)
    assert audit_spool.backlog_count(source="root") == 0
    assert audit_spool.refused_count(source="root") == 0
    assert sorted(replayed()) == ["off", "on"]


def test_refused_root_spool_file_is_set_aside_and_maintenance_goes_on(ent, pg_db, pg_role_conn):
    now = datetime.now(timezone.utc)
    # the store refuses a value longer than 4000 characters (audit.values_ok)
    audit_spool.spool_event(
        kind="enterprise.break_glass", severity="warn",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "on", "reason": "x" * 5000}, at=now - timedelta(seconds=10), source="root",
    )
    audit_spool.spool_event(
        kind="enterprise.break_glass", severity="warn",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "off"}, at=now - timedelta(seconds=5), source="root",
    )

    rep1 = health.run_maintenance(include_drill=False)
    assert rep1.spool_drained == 1
    assert rep1.spool_broken == 1
    assert audit_spool.backlog_count(source="root") == 0
    root_dir = audit_spool.spool_dir("root")
    assert len([p for p in root_dir.iterdir() if p.name.endswith(audit_spool.REFUSED_SUFFIX)]) == 1
    assert [e.values.get("state") for e in _events(ent, "enterprise.break_glass")] == ["off"]
    broken = _events(ent, "audit.spool_broken")
    assert [e.values.get("reason") for e in broken] == ["refused:ConstraintViolation"]

    rep2 = health.run_maintenance(include_drill=False)
    assert (rep2.spool_drained, rep2.spool_broken) == (0, 0)
    assert _month_name(now) in _partitions(pg_role_conn)


def test_maintenance_creates_the_missing_partition_before_it_drains(ent, pg_db, pg_role_conn):
    now = datetime.now(timezone.utc)
    current = _month_name(now)
    with pg_role_conn("postgres") as conn:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM audit.{current}")
            cur.execute(f"DROP TABLE audit.{current}")
        conn.commit()
    assert current not in _partitions(pg_role_conn)
    audit_spool.spool_event(
        kind="enterprise.break_glass", severity="warn",
        subject={"type": "hub", "id": "break_glass", "name": "break-glass"},
        actor={"type": "cli", "id": "root", "name": "root"},
        data={"state": "on"}, at=now, source="root",
    )

    rep = health.run_maintenance(include_drill=False)
    assert current in _partitions(pg_role_conn)
    assert rep.spool_drained == 1 and rep.spool_broken == 0
    assert [e.values.get("state") for e in _events(ent, "enterprise.break_glass")] == ["on"]


# ---------------------------------------------------------------- RF-026: a refusal other than "unavailable"


def test_a_security_event_the_store_refuses_is_recorded_as_audit_rejected(ent, monkeypatch):
    real = events_repo.append_via_api

    def refuse_login(tx, **kw):
        if kw.get("kind") == "auth.login":
            raise ConstraintViolation("no partition of relation \"event\" found for row", sqlstate="23514")
        return real(tx, **kw)

    monkeypatch.setattr(events_repo, "append_via_api", refuse_login)
    sink = event_sink.StoreSink()
    assert isinstance(sink.store, events.PgEventStore)
    sink.write("auth.login", {"type": "hub", "id": "dora"}, event_sink.HUB, {"method": "local", "ip": "192.0.2.5"})

    rejected = _events(ent, "enterprise.audit_rejected")
    assert len(rejected) == 1
    assert rejected[0].values.get("rejected") == "auth.login"
    assert "ConstraintViolation" in rejected[0].values.get("error", "")


def test_a_refused_audit_rejected_is_spooled_rather_than_lost(ent, monkeypatch):
    def refuse_all(tx, **kw):
        raise ConstraintViolation("no partition of relation \"event\" found for row", sqlstate="23514")

    monkeypatch.setattr(events_repo, "append_via_api", refuse_all)
    monkeypatch.setattr(audit_spool, "after_service_write", lambda: None, raising=False)
    event_sink.StoreSink().write("auth.login", {"type": "hub", "id": "dora"}, event_sink.HUB, {"method": "local"})

    spool = audit_spool.spool_dir("service")
    files = [p for p in spool.iterdir() if p.name.endswith(".xml") and not p.name.startswith(".")] \
        if spool.is_dir() else []
    assert len(files) == 1, "the refusal of a security event was neither stored nor spooled"
    text = files[0].read_text(encoding="utf-8")
    assert 'kind="enterprise.audit_rejected"' in text and "auth.login" in text


# ---------------------------------------------------------------- RF-059: the rate-limited failure


def test_rate_limited_sign_in_failure_is_written_with_the_kinds_own_value_names(ent, monkeypatch):
    event_sink.set_sink(event_sink.StoreSink())
    monkeypatch.setattr(signin_lockout, "_check_ip_rate_limit", lambda ip, bucket, pol: 30)
    out = signin.begin(
        "password", {"username": "mallory", "password": "not-it"},
        ClientContext(kind="browser", surface="hub", client_type="hub", client_ip="192.0.2.7"),
    )
    assert out.error_code == "rate_limited"
    assert _events(ent, "enterprise.audit_rejected") == []
    failed = [e for e in _events(ent, "auth.login_failed") if e.values.get("reason") == "rate_limited"]
    assert len(failed) == 1
    assert failed[0].values.get("username") == "mallory"
    assert failed[0].values.get("ip") == "192.0.2.7"
    from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
    assert failed[0].values.get("method") == signin_fd._event_method("password")
    assert set(failed[0].values) <= {"username", "method", "ip", "reason"}


# ---------------------------------------------------------------- RF-052: refused helper operations


def test_a_refused_helper_operation_is_audited_by_the_helper(ent, pg_role_conn, caplog):
    caplog.set_level("WARNING", logger="spoolwarden.setup_helper.security")
    r = setup_helper.handle({"op": "general", "key": "server_name", "value": "Hub", "code": "11111111",
                             "client": "192.0.2.44"})
    assert r["ok"] is False and r["status"] == 403
    denied = [e for e in _events(ent, "auth.denied") if e.values.get("path") == "general"]
    assert len(denied) == 1
    assert denied[0].values.get("ip") == "192.0.2.44"
    assert denied[0].values.get("method") == "filament_kit.helper"
    assert _written_by(pg_role_conn, denied[0].id) == "sw_helper_w"
    assert any("op=general refused status=403" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------- RF-015 / RF-079: SCIM changes, one role source


def _scim(action: str, **fields) -> dict:
    return setup_helper.handle({"op": "enterprise_scim_op", "auth": f"Bearer {SCIM_TOKEN}", "action": action,
                                "client": "192.0.2.9", **fields})


def test_scim_changes_are_written_by_the_helper_with_old_and_new_role(ent, pg_role_conn):
    _save_policy(ent, toggles={"scim_enabled": True}, saml_issuer="https://idp.example")
    with ent["helper"].write.helper() as tx:
        fed_repos.scim_token_set_hash(tx, hashlib.sha256(SCIM_TOKEN.encode("utf-8")).digest())

    r = _scim("create", payload={"schemas": [scim.SCIM_USER_SCHEMA], "userName": "erin", "externalId": "nameid-erin",
                                 "roles": [{"value": "viewer"}], "source": "saml"})
    assert r["ok"] is True, r
    uid = r["user"]["id"]
    r = _scim("patch", user_id=uid, payload={"schemas": [scim.SCIM_PATCH_SCHEMA],
                                              "Operations": [{"op": "replace", "path": "roles",
                                                              "value": [{"value": "operator"}]}]})
    assert r["ok"] is True and r["role_changed"] is True, r

    changed = {e.values.get("action"): e for e in _events(ent, "enterprise.user_changed")}
    created, updated = changed["scim_created"], changed["scim_updated"]
    assert (created.values.get("role"), created.values.get("ip")) == ("viewer", "192.0.2.9")
    assert updated.values.get("role") == "operator"
    assert updated.values.get("old_role") == "viewer"
    assert updated.values.get("active") == "1"
    assert updated.values.get("ip") == "192.0.2.9"
    assert updated.actor_type == "service" and updated.actor_id == "scim"
    assert _written_by(pg_role_conn, updated.id) == "sw_helper_w"

    r = _scim("delete", user_id=uid)
    assert r["ok"] is True and r["deleted"] is True
    gone = [e for e in _events(ent, "enterprise.user_changed") if e.values.get("action") == "scim_deleted"]
    assert len(gone) == 1 and gone[0].values.get("old_role") == "operator"


def test_a_scim_set_role_survives_sign_in_and_a_jit_account_still_remaps(ent):
    _save_policy(ent, saml_issuer="https://idp.example")
    created = scim.create_user_from_scim(
        {"schemas": [scim.SCIM_USER_SCHEMA], "userName": "erin", "externalId": "nameid-erin",
         "roles": [{"value": "operator"}]}, source="saml")
    assert created["roles"][0]["value"] == "operator"
    # the sign-in maps no groups (viewer): the role SCIM set stays
    signed = users.upsert_external_user("saml", "nameid-erin", "erin")
    assert signed["id"] == created["id"]
    assert users.get_user(created["id"])["role"] == "operator"

    # an account the sign-in made (JIT) takes its role from the group mapping, as before
    jit = users.upsert_external_user("saml", "nameid-fred", "fred")
    users.update_user(jit["id"], role="operator")
    users.upsert_external_user("saml", "nameid-fred", "fred")
    assert users.get_user(jit["id"])["role"] == jit["role"]


# ---------------------------------------------------------------- RF-055: feed reads apply the limit in the query


def test_feed_and_siem_reads_ask_the_database_for_one_page(ent, monkeypatch):
    event_sink.set_sink(event_sink.StoreSink())
    for i in range(30):
        events.write("enterprise.policy_changed", {"type": "hub", "id": "enterprise"}, event_sink.HUB,
                     {"setting": f"k{i}", "state": "saved"})
    fetched: list[int] = []
    real = events_repo.read

    def counting(tx, **kw):
        rows = real(tx, **kw)
        fetched.append(len(rows))
        return rows

    monkeypatch.setattr(events_repo, "read", counting)
    store = events.store()
    token = audit_read.token("siem-forwarder")

    page = store.read(since=0, limit=5, audit=token)
    assert [e["id"] for e in page["events"]] == [1, 2, 3, 4, 5]
    assert page["next"] == 5
    assert sum(fetched) <= 6

    fetched.clear()
    tail = store.read(since=0, newest=3, audit=token)
    top = store.last_id()
    assert [e["id"] for e in tail["events"]] == [top - 2, top - 1, top]
    assert sum(fetched) <= 3


# ---------------------------------------------------------------- RF-056 / RF-057: the SIEM cursor


def _forwarding(monkeypatch) -> None:
    monkeypatch.setattr(siem_config, "_is_root", lambda: False)
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    monkeypatch.setattr(siem_pump, "_retry_at", 0.0)
    monkeypatch.setattr(siem_pump, "_mem_cursor", None)
    monkeypatch.setattr(siem_pump, "_cursor_error", "")
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: {
        "toggles": {"siem_forwarding": True},
        "siem": {"syslog_host": "203.0.113.20", "syslog_port": 6514, "syslog_tls": True, "format": "json"},
    })


def test_an_unreadable_siem_cursor_is_not_treated_as_no_cursor(ent, monkeypatch):
    _forwarding(monkeypatch)
    event_sink.set_sink(event_sink.StoreSink())
    for i in range(3):
        events.write("enterprise.policy_changed", {"type": "hub", "id": "enterprise"}, event_sink.HUB,
                     {"setting": f"k{i}", "state": "saved"})
    siem.mark_start()
    with ent["service"].read.task("siem", consistency="fresh") as tx:
        before = siem_repo.get_target(tx, "syslog").last_id
    events.write("enterprise.policy_changed", {"type": "hub", "id": "enterprise"}, event_sink.HUB,
                 {"setting": "while-off", "state": "saved"})

    sent: list[dict] = []
    monkeypatch.setattr(siem_transport, "_deliver_event", lambda ev, cfg: sent.append(ev))
    real_get = siem_repo.get_target

    def broken(tx, target):
        raise StoreError("could not read the cursor")

    monkeypatch.setattr(siem_repo, "get_target", broken)
    assert siem._pump() is False
    siem.mark_start()
    assert sent == []

    monkeypatch.setattr(siem_repo, "get_target", real_get)
    with ent["service"].read.task("siem", consistency="fresh") as tx:
        assert siem_repo.get_target(tx, "syslog").last_id == before
    monkeypatch.setattr(siem_pump, "_retry_at", 0.0)
    assert siem._pump() is True
    kinds = [(e["kind"], (e.get("data") or {}).get("setting")) for e in sent]
    assert ("enterprise.policy_changed", "while-off") in kinds
    assert not any(k == "siem.gap" for k, _ in kinds)


def _siem_update(tx, target: str, last_id: int) -> None:
    siem_repo.update_target(tx, target, last_id=last_id, failures=0, gaps=0, anchored_at=None,
                            anchor_event_id=None, retry_at=None, stuck_id=None, stuck_n=0, last_error="")


def test_the_service_cannot_move_the_siem_cursor_freely(ent):
    event_sink.set_sink(event_sink.StoreSink())
    for i in range(4):
        events.write("enterprise.policy_changed", {"type": "hub", "id": "enterprise"}, event_sink.HUB,
                     {"setting": f"k{i}", "state": "saved"})
    top = events.store().last_id()
    svc = ent["service"]
    with pytest.raises(ConstraintViolation):
        with svc.write.task("siem") as tx:
            _siem_update(tx, "syslog", top + 1000)
    with svc.write.task("siem") as tx:
        _siem_update(tx, "syslog", top)
    with svc.write.task("siem") as tx:
        _siem_update(tx, "syslog", 0)
    with svc.read.task("siem", consistency="fresh") as tx:
        assert siem_repo.get_target(tx, "syslog").last_id == top


def _old_partition_with_event(pg_role_conn) -> None:
    old_dt = datetime(2023, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    ev_hash = hashlib.sha256(b"rc1-old-event").digest()
    with pg_role_conn("sw_owner") as oconn:
        with oconn.transaction():
            with oconn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS audit.event_y2023m01 PARTITION OF audit.event "
                    "FOR VALUES FROM ('2023-01-01 00:00:00+00') TO ('2023-02-01 00:00:00+00')"
                )
                cur.execute(
                    "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id, "
                    "subject_name, actor_type, actor_id, actor_name, security, value_names, value_values, "
                    "chain_version, prev_hash, hash) VALUES (10, %s, %s, 'auth.login', 'info', 'user', 'usr_old', "
                    "'old', 'user', 'usr_old', 'old', true, '{}', '{}', 2, %s, %s)",
                    (old_dt, old_dt, b"\x00" * 32, ev_hash),
                )
                cur.execute(
                    "UPDATE audit.chain_head SET last_id = GREATEST(last_id, 10), chain_id = GREATEST(chain_id, 10), "
                    "chain_hash = %s", (ev_hash,),
                )
                # the webhook target forwarding no longer sends to, stuck behind the partition
                cur.execute("INSERT INTO audit.siem_target (target, last_id) VALUES ('webhook', 5)")
                cur.execute("INSERT INTO audit.siem_target (target, last_id) VALUES ('syslog', 5)")


def test_retention_waits_for_active_siem_targets_only(ent, pg_db, pg_role_conn):
    _save_policy(ent, toggles={"siem_forwarding": True}, siem_cfg={"syslog_host": "203.0.113.20"})
    _old_partition_with_event(pg_role_conn)

    rep1 = health.run_maintenance(include_drill=False)
    assert "audit.event_y2023m01" not in rep1.partitions_dropped       # the active syslog target is behind

    with pg_role_conn("sw_owner") as oconn:
        with oconn.transaction():
            with oconn.cursor() as cur:
                cur.execute("UPDATE audit.siem_target SET last_id = 10 WHERE target = 'syslog'")
    rep2 = health.run_maintenance(include_drill=False)
    assert "audit.event_y2023m01" in rep2.partitions_dropped           # the stale webhook row holds nothing back


# ---------------------------------------------------------------- RF-061: notes root maintenance trusts


@pytest.mark.parametrize("name", ["db_last_drill", "db_last_analyze", "db_disk_percent", "db_bloat_percent",
                                  "anything_else"])
def test_the_service_cannot_set_the_notes_root_maintenance_trusts(ent, pg_role_conn, name):
    with pytest.raises(PermissionDenied):
        with ent["service"].write.task("signin") as tx:
            ops_repo.note_set(tx, name, "2999-01-01T00:00:00Z")
    with pg_role_conn("postgres") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM ops.note WHERE name = %s", (name,))
            assert cur.fetchone()[0] == 0
    # the one note the service keeps for itself still works
    with ent["service"].write.task("maintenance") as tx:
        ops_repo.note_set(tx, "forwarded_loopback", "127.0.0.1")
