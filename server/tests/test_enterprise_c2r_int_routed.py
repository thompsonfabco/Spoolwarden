"""The cross-file changes after the cycle-2 merge: each test names in its docstring what it saw before.

The Kit API's factor route refuses redirect sign-ins (RG-003); the PKCE exchange requires the code's redirect
(RG-017); the service's maintenance task clears one account's markers, never by prefix (RG-049); account reads carry
`scim_managed` (RG-005); the delegated-key cap is a policy section the Hub stores and only the built-in
administrator changes (RG-031); `enterprise audit verify` prints its notes (RG-013); the audit columns the writers
rely on are in the schema, newest-first reads use the newest-first view, and `clear_refused` reads back (RG-035,
RG-037, RG-040); the owner's own writers keep storage times in id order (RG-037); refused spool files show in Checks
(RG-012); `spoolwarden undo` finds the command line's changes under its pairing with Enterprise on; an undo reads a
bounded window (RG-036); the auth and SCIM routes refresh the proxy cache off the event loop (RG-034)."""
from __future__ import annotations

import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_enterprise_c2r_polnet_network import BASE, ent_on  # noqa: F401  (ent_on is a fixture)
from test_enterprise_pg_health import _base_snapshot
from test_enterprise_r12_helper_ops import (  # noqa: F401  (enterprise_env is a fixture)
    ADMIN_PW,
    CODE,
    OPS_PW,
    _call,
    _multiuser,
    _role_user,
    enterprise_env,
)
from test_enterprise_surfaces_api_hub import _build_app, _fake_store

from spoolwarden import event_kinds, events, history_cli, helper as setup_helper, setup_page, undo
from spoolwarden.enterprise import db_cli, policy, siem, users
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import admin_ops, audit_spool, event_import, health, restore
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.enterprise.store.repos import lockout as lockout_repo
from spoolwarden.enterprise.store.repos import users as users_repo
from spoolwarden.web.slots import CLI_DEVICE

ISS = "https://idp.example.test"
CB = "http://127.0.0.1:9999/cb"


# ---------------------------------------------------------------- RG-003: the Kit API factor route


@pytest.mark.parametrize("provider", ["saml", "oidc"])
def test_rg003_the_kit_api_factor_route_refuses_a_redirect_sign_in(monkeypatch, provider):
    """Before: the Kit API's /api/auth/factor/verify handed a captured RelayState or code to the engine."""
    app = _build_app(monkeypatch, helper_fn=lambda req: {"ok": True})
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": _fake_store())
    ran: list = []
    monkeypatch.setattr(signin, "continue_step", lambda *a, **k: ran.append(a))
    emitted: list = []
    monkeypatch.setattr("spoolwarden.event_sink.emit", lambda kind, subject, data=None, **kw: emitted.append(
        (kind, dict(data or {}))))
    with TestClient(app) as client:
        r = client.post("/api/auth/factor/verify",
                        json={"pending_ref": "captured-ref", "provider": provider, "proof": {"SAMLResponse": "x"}})
    assert r.status_code == 400 and r.json()["error"] == "factor_not_applicable", r.text
    assert ran == []
    assert any(k == "auth.login_failed" and d.get("reason") == "factor_not_applicable" and d.get("method") == provider
               for k, d in emitted), emitted


# ---------------------------------------------------------------- RG-017: the exchange requires the redirect


def test_rg017_a_federated_code_exchanged_without_its_redirect_is_spent(enterprise_env):
    """Before: api.pkce_exchange took a NULL redirect as "not checked" and minted a session."""
    ctx = ClientContext(kind="client", surface="pkce", client_type="client", client_ip="127.0.0.1")
    fed = users.create_user("fed_rg017", "operator", source="oidc", issuer=ISS, subject="sub-rg017")
    verifier = secrets.token_urlsafe(48)
    code = enterprise_seal.create_test_pkce_code(fed, "pc-sync", enterprise_seal.s256_challenge(verifier), CB,
                                                 auth_method="oidc", amr=("fed",))
    out = signin.exchange_pkce(code, verifier, None, ctx)
    assert out.state == "REFUSED" and out.error_code == "invalid_code", out
    assert signin.exchange_pkce(code, verifier, CB, ctx).state == "REFUSED"      # spent
    code2 = enterprise_seal.create_test_pkce_code(fed, "pc-sync", enterprise_seal.s256_challenge(verifier), CB,
                                                  auth_method="oidc", amr=("fed",))
    assert signin.exchange_pkce(code2, verifier, "http://127.0.0.1:1/other", ctx).state == "REFUSED"
    code3 = enterprise_seal.create_test_pkce_code(fed, "pc-sync", enterprise_seal.s256_challenge(verifier), CB,
                                                  auth_method="oidc", amr=("fed",))
    assert signin.exchange_pkce(code3, verifier, CB, ctx).state == "COMPLETE"


# ---------------------------------------------------------------- RG-049: one account's markers, never a prefix


def test_rg049_the_service_revokes_one_accounts_device_markers(enterprise_env, monkeypatch):
    """Before: the service's maintenance task deleted by prefix, now refused (42501), and the broad except made
    the revocation a silent 0 with the markers kept."""
    from spoolwarden.enterprise.auth import helper_client
    vic = users.create_user("victor", "operator", password=OPS_PW)
    other = users.create_user("olga", "operator", password=OPS_PW)
    monkeypatch.setattr(helper_client, "root_process", lambda: False)     # the kit server's own path
    until = datetime.now(timezone.utc) + timedelta(days=1)
    with get_store("service").write.task("signin") as tx:
        lockout_repo.marker_set(tx, f"known:{vic['id']}|10.0.0.0/24", until)
        lockout_repo.marker_set(tx, f"known:{other['id']}|10.0.0.0/24", until)
    assert users.revoke_device_markers(vic["id"]) >= 1
    with get_store("service").write.task("signin") as tx:
        assert lockout_repo.marker_live(tx, f"known:{vic['id']}|10.0.0.0/24") is None
        assert lockout_repo.marker_live(tx, f"known:{other['id']}|10.0.0.0/24") is not None


# ---------------------------------------------------------------- RG-005: scim_managed in account reads


def test_rg005_account_reads_carry_scim_managed(enterprise_env):
    """Before: the account dicts had no `scim_managed`, so the sync could not leave a SCIM-managed role alone."""
    with get_store("helper").write.helper() as tx:
        rec = users_repo.create_external(tx, source="scim", issuer="scim", subject="ext-1", username="sam",
                                         display_name="Sam", email="", role_id="viewer", scim_managed=True)
    assert rec.scim_managed is True
    assert users.get_user(rec.id)["scim_managed"] is True
    assert next(u for u in users.list_users() if u["id"] == rec.id)["scim_managed"] is True
    plain = users.create_user("pat", "viewer", password=OPS_PW)
    assert users.get_user(plain["id"])["scim_managed"] is False


# ---------------------------------------------------------------- RG-031: the delegated-key cap through the Hub


def _stored_cap(pg_role_conn) -> int:
    with pg_role_conn("postgres", autocommit=True) as su:
        return int(su.execute("SELECT service_accounts_delegated_max_days FROM policy.document "
                              "ORDER BY version DESC LIMIT 1").fetchone()[0])


def test_rg031_the_hub_stores_the_delegated_key_cap(enterprise_env, pg_role_conn):
    """Before: the Hub's policy merge dropped the section (the cap went back to 90), and a save from the Hub
    stored the column's default while the document held another value."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = enterprise_seal.seal_local_browser_session("boss", ADMIN_PW)
    r = _call("enterprise_policy_set", tok, code=CODE, service_accounts={"delegated_max_days": 30})
    assert r.get("ok") is True, r
    assert policy.load_policy()["service_accounts"]["delegated_max_days"] == 30
    assert _stored_cap(pg_role_conn) == 30
    # a later save of another section keeps it
    assert siem.merged_policy(policy.load_policy(), {"sessions": {}})["service_accounts"]["delegated_max_days"] == 30
    assert "service_accounts" in siem.NON_DELIVERY_SECTIONS


def test_rg031_a_delegated_toggles_role_cannot_move_the_cap(enterprise_env, pg_role_conn):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _role_user("toggler", {"enterprise.toggles": 2}, "tina")
    r = _call("enterprise_policy_set", tok, code=CODE, service_accounts={"delegated_max_days": 3650})
    assert r.get("ok") is False and r["status"] == 403, r
    assert policy.load_policy()["service_accounts"]["delegated_max_days"] == 90


def test_rg031_the_delegated_value_is_declared_on_both_kinds(tmp_path):
    """Before: a file-store or spool validator refused the undeclared value `delegated`."""
    st = events.EventStore(tmp_path)
    now = datetime.now(timezone.utc)
    for kind in ("enterprise.user_changed", "enterprise.service_account_changed"):
        assert "delegated" in event_kinds.get(kind).values
        ev = st._prepare(kind, {"type": "hub", "id": "x"}, {"type": "hub"},
                         {"target": "x", "action": "created", "delegated": "1"}, None, None, now)
        assert ev["data"]["delegated"] == "1"


# ---------------------------------------------------------------- RG-013: verify prints its notes


def test_rg013_audit_verify_prints_its_notes(monkeypatch, capsys):
    """Before: the CLI had no notes to print; the restored range was accepted silently."""
    res = admin_ops.AuditVerifyResult(ok=True, count=3, first_id=1, last_id=3, anchors=1, pruned_below=0,
                                      prune_log_unmatched=0, start_proven=True,
                                      notes=("anchored event 5 was erased by the restore recorded at event 9",))
    monkeypatch.setattr(admin_ops, "audit_verify", lambda **kw: res)
    assert db_cli._cmd_audit_verify(SimpleNamespace(anchors=None), err_line=lambda s: None) == 0
    out = capsys.readouterr()
    assert "erased by the restore recorded at event 9" in out.out + out.err


# ---------------------------------------------------------------- RG-035 / RG-037 / RG-040: schema and reads


def test_rg035_rg037_the_audit_columns_and_grant_are_in_the_schema(enterprise_env, pg_role_conn):
    """Before: 0001 had neither column, so api.event_append failed on them."""
    with pg_role_conn("postgres", autocommit=True) as su:
        cols = {(t, c) for t, c in su.execute(
            "SELECT table_name::text, column_name::text FROM information_schema.columns "
            "WHERE table_schema = 'audit' AND table_name IN ('condition', 'chain_head')").fetchall()}
        assert ("condition", "raised_by") in cols and ("chain_head", "last_stored_at") in cols
        assert su.execute("SELECT has_column_privilege('sw_api', 'audit.condition', 'raised_by', 'SELECT')"
                          ).fetchone()[0] is True


def test_rg040_newest_first_reads_use_the_newest_first_view(enterprise_env, monkeypatch):
    """Before: a newest-first page read the plain view, which sorts the whole trail."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    tok, _ = enterprise_seal.mint_test_session(boss, kind="browser")
    seen: list = []
    real = events_repo._relation_columns
    monkeypatch.setattr(events_repo, "_relation_columns", lambda tx, s, t: seen.append((s, t)) or real(tx, s, t))
    with get_store("service").read.user(hashlib.sha256(tok.encode("utf-8")).digest()) as (tx, row):
        assert row is not None
        events_repo.read(tx, order="desc", limit=5)
        events_repo.read(tx, order="asc", limit=5)
    assert seen[0][1] == "event_newest" and seen[0][0] != "audit", seen
    assert seen[1][1] == "event", seen


def test_rg035_a_refused_clear_reads_back_as_clear_refused():
    """Before: the state read back as None."""
    now = datetime.now(timezone.utc)
    row = (1, now, now, "check.ok", "ok", "hub", "x", "x", "hub", "", "", None, "check:x", "clear_refused", None,
           False, [], [], 2, None, None, None)
    assert events_repo._row_to_event_record(row).condition_state == "clear_refused"


# ---------------------------------------------------------------- RG-037: the owner's writers


def _head_ahead(pg_role_conn, seconds: int) -> datetime:
    with pg_role_conn("postgres", autocommit=True) as su:
        return su.execute("UPDATE audit.chain_head SET last_stored_at = clock_timestamp() + make_interval(secs => %s) "
                          "RETURNING last_stored_at", (seconds,)).fetchone()[0]


def _stored(pg_role_conn, nid: int) -> tuple:
    with pg_role_conn("postgres", autocommit=True) as su:
        at = su.execute("SELECT stored_at FROM audit.event WHERE id = %s", (nid,)).fetchone()[0]
        head = su.execute("SELECT last_stored_at FROM audit.chain_head").fetchone()[0]
        return at, head


def test_rg037_a_restore_record_is_stored_no_earlier_than_the_event_before_it(enterprise_env, pg_role_conn):
    """Before: the owner's restore record took the Python clock, behind a later-stored row of a lower id."""
    from spoolwarden.enterprise.store.restore import steps as restore_steps
    ahead = _head_ahead(pg_role_conn, 30)
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            nid = restore_steps._append_owner_security_event(
                cur, kind="audit.restored", severity="warn", subject=("hub", "restore", "restore"),
                actor=("cli", "restore", "restore"), values={"outcome": "refused"})
    at, head = _stored(pg_role_conn, nid)
    assert at == ahead and head == ahead


def test_rg037_an_imported_start_record_is_stored_no_earlier_than_the_event_before_it(enterprise_env, pg_role_conn):
    ahead = _head_ahead(pg_role_conn, 30)
    owner = pg_role_conn("sw_owner")
    with owner.transaction():
        with owner.cursor() as cur:
            event_import._append_files_pruned(cur, 0, "00" * 32, set(), None)
            nid = int(cur.execute("SELECT last_id FROM audit.chain_head").fetchone()[0])
    at, head = _stored(pg_role_conn, nid)
    assert at == ahead and head == ahead


# ---------------------------------------------------------------- RG-012: refused spool files in Checks


def test_rg012_refused_spool_files_show_in_checks(ent_on):
    """Before: a file set aside as `.refused` was counted nowhere."""
    d = audit_spool.spool_dir("service")
    d.mkdir(parents=True, exist_ok=True)
    (d / ("00000001-ev.xml" + audit_spool.REFUSED_SUFFIX)).write_bytes(b"<x/>")
    (d / ("00000002-ev.xml" + audit_spool.REFUSED_SUFFIX)).write_bytes(b"<x/>")
    assert audit_spool.refused_count(source="all") == 2
    row = health._row_from_snapshot(_base_snapshot(spool_refused=2))
    assert row["state"] == "warn" and "2 events the database refused" in row["text"], row
    assert "refused" not in health._row_from_snapshot(_base_snapshot())["text"]


# ---------------------------------------------------------------- `spoolwarden undo` and the CLI pairing


def test_plain_undo_finds_the_command_lines_change_under_its_pairing(monkeypatch):
    """Before: plain `undo` asked only for actor `cli`; with Enterprise on the command line's Hub changes are
    stored under its pairing (`device:<id>`), so the newest one was never found."""
    monkeypatch.setattr(history_cli, "_need_root", lambda command: None)
    monkeypatch.setattr("spoolwarden.config.load", lambda: {})
    monkeypatch.setattr("spoolwarden.modules.enabled", lambda cfg: {"server", "enterprise"})
    monkeypatch.setattr("spoolwarden.pairing.devices", lambda: [{"id": "dev-cli", "name": CLI_DEVICE}])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    asked: list[str] = []

    class Api:
        def get(self, url):
            asked.append(url)
            if "device%3Adev-cli" in url:
                return {"events": [{"id": 7, "at": now, "kind": "settings.changed", "undo": {"possible": False}}]}
            return {"events": [{"id": 3, "at": now, "kind": "settings.changed", "undo": {"possible": False}}]}

    emitted: list = []
    monkeypatch.setattr(history_cli.output, "emit", lambda doc: emitted.append(doc))
    assert history_cli.cmd_undo(Api(), lambda: None, yes=True) == 0
    assert any("actor=cli" in u for u in asked) and any("device%3Adev-cli" in u for u in asked), asked
    assert emitted[-1].get("id") == 7, emitted


# ---------------------------------------------------------------- RG-036: an undo reads a bounded window


def test_rg036_an_undo_reads_a_bounded_window_and_refuses_a_partial_one():
    """Before: an undo read the whole trail (`all_events`)."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ev = {"id": 5, "at": now, "kind": "spool.moved", "subject": {"type": "spool", "id": "1"},
          "data": {"spool": "1", "before_location": "A", "after_location": "B"}}

    class Store:
        def all_events(self, *a, **k):
            raise AssertionError("the whole trail was read")

        def undo_window(self, eid):
            assert eid == 5
            return ev, [ev], True

    with pytest.raises(undo.UndoError) as e:
        undo.undo_event(5, SimpleNamespace(get=lambda path: {"location": "B"}), store=Store())
    assert e.value.code == "changed_since"


# ---------------------------------------------------------------- RG-034: the auth and SCIM routes


@pytest.mark.parametrize("method,path", [("POST", "/auth/login"), ("GET", "/scim/v2/Users")])
def test_rg034_auth_and_scim_routes_read_no_policy_on_the_event_loop(ent_on, monkeypatch, method, path):
    """Before: the auth routes and the SCIM gate called `_lan` with a stale proxy cache on the event loop, which
    read the policy there."""
    on_loop: list[bool] = []
    pol = policy._normalize_policy({})

    def load(*a, **k):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return pol
    monkeypatch.setattr(policy, "load_policy", load)
    setup_page._proxy_cache["until"] = 0.0
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(Starlette(routes=page.routes()), client=("192.168.1.20", 1234), base_url="https://elsewhere:8710")
    c.request(method, path, json={} if method == "POST" else None, headers={"Origin": BASE})
    assert on_loop and True not in on_loop, on_loop
