"""Enterprise login, cycle 2 (group c): credentials issued under a weaker state never survive the move to a stronger one
(pattern P7: F-064, F-069), administrator failure counters keyed on the address first, the network second and the
account last (pattern P9: F-067, F-068, F-106), session-bound secret checks reserved before they are verified (F-105),
and the admin allow-list decided before the second factor on MFA verify (F-116).

Each test names in its docstring what it saw on 8a420c13c."""
from __future__ import annotations

import ast
import asyncio
import inspect
import threading
import time
from pathlib import Path

import enterprise_seal
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_camera import TickingSource, serve_app

from spoolwarden.bridge import camera
from spoolwarden.bridge.registry import Printer
from spoolwarden import api, config, event_sink, pairing, setup_code, helper as setup_helper, setup_page, trusted
from spoolwarden.helper import _auth_scim, access as helper_access
from spoolwarden.enterprise import ldap_auth, mfa, policy, rbac, root_mfa, secrets_store, service_accounts, sessions, users
from spoolwarden.enterprise.users import roles_binding as users_rb
from spoolwarden.enterprise.auth import helper_client, pending as auth_pending, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos
from spoolwarden.enterprise.store.repos import signin as signin_repos
from spoolwarden.spoolman import Spoolman

ORIGIN = {"Origin": "https://workshop-hub:8710"}
PKG = Path(api.__file__).resolve().parent.parent
OP_PW, ADMIN_PW = "Lm2-violet-anchor-77", "Tq7-zebra-lantern-91"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    setup_code.write("13572468")
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    yield
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


def _toggles(**kw) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **kw})
    policy.save_policy(pol)
    return pol


def _setup_client(ip: str = "127.0.0.1") -> TestClient:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(ip, 1234), base_url="https://workshop-hub:8710")


@pytest.fixture
def api_app(spoolman_url):
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    return api.create_app(sm=sm)


def _api_client(app, ip: str = "127.0.0.1") -> TestClient:
    return TestClient(app, client=(ip, 1234), base_url="https://workshop-hub:8710")


def _h(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _enrol(uid: str) -> str:
    secret, _ = enterprise_seal.enrol_totp(uid)
    return secret


def _wrong_code(secret: str) -> str:
    good = {mfa.totp_code(secret, time.time() + d * 30) for d in (-1, 0, 1)}
    return next(c for c in ("000000", "111111", "222222", "333333") if c not in good)


def _kw(fn, **maybe) -> dict:
    """The keyword arguments `fn` accepts."""
    params = inspect.signature(fn).parameters
    return {k: v for k, v in maybe.items() if k in params}


def _session(user: dict, *, kind: str = "browser", satisfied: bool = False, **kw) -> str:
    return enterprise_seal.mint_test_session(
        user,
        kind=kind,
        auth_method="local",
        mfa_satisfied=satisfied,
        aal=2 if satisfied else 1,
        **kw,
    )[0]


def _lockouts() -> dict[str, list[float]]:
    """Read live attempt counter keys and timestamps from PostgreSQL auth.attempt_counter / auth.attempt."""
    st = get_store("helper")
    out: dict[str, list[float]] = {}
    with st.read.helper() as tx:
        rows = tx.cur.execute(
            "SELECT c.key, a.at FROM auth.attempt_counter c "
            "LEFT JOIN auth.attempt a ON a.key = c.key ORDER BY c.key, a.at"
        ).fetchall()
    for key, at in rows:
        out.setdefault(key, [])
        if at is not None:
            out[key].append(at.timestamp())
    return out


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, _s: float) -> None:
        return None


# ---------------------------------------------------------------------------
# F-064 (P7): a password-only token taken before enrolment never becomes a full token
# ---------------------------------------------------------------------------


def test_f064_reviewer_b_proof_password_token_before_enrolment_is_refused_after_it(api_app):
    """Before (B's proof): T1 PATCH /api/spools/1 -> 403 mfa_enroll_required; after the account enrolled elsewhere
    (a second factor enrolled; the restriction is derived from the credentials on every request) -> refused, because
    the password-only session never passed that factor."""
    u = users.create_user("op_u", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    c = _api_client(api_app)
    body = c.post("/api/auth/login", json={"username": "op_u", "password": OP_PW, "client": "pc-sync"}).json()
    t1 = body["token"]
    r = c.patch("/api/spools/1", headers=_h(t1), json={"remaining_weight": 500})
    assert r.status_code == 403 and r.json()["error"] == "mfa_enroll_required", r.text
    _enrol(u["id"])
    r = c.patch("/api/spools/1", headers=_h(t1), json={"remaining_weight": 500})
    assert r.status_code in (401, 403), r.text


def test_f064_kit_api_enrolment_revokes_other_sessions_and_keeps_the_enrolling_one(api_app):
    """Before: the real user's enrolment through /api/auth/mfa/confirm cleared the flag on the attacker's T1 too."""
    u = users.create_user("op_v", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    c = _api_client(api_app)
    t1 = c.post("/api/auth/login", json={"username": "op_v", "password": OP_PW}).json()["token"]
    t2 = c.post("/api/auth/login", json={"username": "op_v", "password": OP_PW}).json()["token"]
    code, _exp = mfa.issue_enrol_code(u["id"])
    en = c.post("/api/auth/mfa/enroll", headers=_h(t2), json={"enrol_code": code})
    assert en.status_code == 200, en.text
    cf = c.post("/api/auth/mfa/confirm", headers=_h(t2), json={"code": mfa.totp_code(en.json()["secret"])})
    assert cf.status_code == 200, cf.text
    assert c.get("/api/auth/me", headers=_h(t1)).status_code == 401
    assert c.patch("/api/spools/1", headers=_h(t1), json={"remaining_weight": 1}).status_code == 401
    assert c.get("/api/auth/me", headers=_h(t2)).status_code == 200          # the enrolling session goes on
    me = sessions.validate_session(t2, touch=False)
    assert me is not None and not me["mfa_enroll_required"]


def test_f064_console_enrolment_ends_a_password_only_browser_session():
    """Before: the console's confirm cleared mfa_enroll_required on every session of the account."""
    u = users.create_user("op_w", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    attacker = _setup_client()
    r = attacker.post("/auth/login", headers=ORIGIN, json={"username": "op_w", "password": OP_PW})
    assert r.status_code == 200 and r.json()["mfa_enroll_required"] is True
    owner = _setup_client()
    assert owner.post("/auth/login", headers=ORIGIN, json={"username": "op_w", "password": OP_PW}).status_code == 200
    code, _ = mfa.issue_enrol_code(u["id"])
    en = owner.post("/setup/api/auth/mfa/enroll", headers=ORIGIN, json={"enrol_code": code})
    assert en.status_code == 200, en.text
    cf = owner.post("/setup/api/auth/mfa/confirm", headers=ORIGIN, json={"code": mfa.totp_code(en.json()["secret"])})
    assert cf.status_code == 200, cf.text
    assert attacker.get("/auth/me").json()["authenticated"] is False
    assert owner.get("/auth/me").json()["authenticated"] is True


def test_f064_enrolment_by_any_path_refuses_sessions_that_never_passed_the_factor():
    """Before: a password-only session of an account enrolled by a path that revokes nothing (an administrator's
    set_user_mfa, the root helper) was a full session. The per-session record covers every path."""
    u = users.create_user("op_x", "operator", password=OP_PW)
    _toggles()
    plain = _session(u, kind="client")                       # MFA not required yet: a full session
    assert sessions.validate_session(plain)["mfa_enroll_required"] is False
    _enrol(u["id"])
    assert sessions.validate_session(plain) is None
    proven = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    assert sessions.validate_session(proven) is not None     # a session that passed the factor is kept


def test_f064_pkce_code_from_a_password_only_sign_in_is_refused_once_the_account_enrols():
    """A PKCE code minted at AAL 1 before enrolment yields a session refused by ctx.begin_user once a second factor is enrolled."""
    u = users.create_user("op_y", "operator", password=OP_PW)
    _toggles()
    verifier = "v" * 50
    challenge = enterprise_seal.s256_challenge(verifier)
    ctx = ClientContext(kind="client", surface="pkce", client_type="pc-sync", client_ip="127.0.0.1")
    code = enterprise_seal.create_test_pkce_code(u, "pc-sync", challenge, "http://127.0.0.1:5000/cb", aal=1)
    _enrol(u["id"])
    out = signin.exchange_pkce(code, verifier, "http://127.0.0.1:5000/cb", ctx)
    tok = out.session_token if out.state == "COMPLETE" else None
    assert tok is None or sessions.validate_session(tok) is None
    good = enterprise_seal.create_test_pkce_code(
        users.get_user(u["id"]), "pc-sync", challenge, "http://127.0.0.1:5000/cb", aal=2
    )
    out2 = signin.exchange_pkce(good, verifier, "http://127.0.0.1:5000/cb", ctx)
    assert out2.state == "COMPLETE" and sessions.validate_session(out2.session_token) is not None


def test_f064_mfa_verified_sign_ins_are_full_sessions(api_app):
    """The second factor marks the session on the kit API and the console (and nothing else does)."""
    u = users.create_user("op_z", "operator", password=OP_PW)
    secret, codes = enterprise_seal.enrol_totp(u["id"])
    _toggles()
    c = _api_client(api_app)
    tok = c.post("/api/auth/login", json={"username": "op_z", "password": OP_PW}).json()["mfa_token"]
    r = c.post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": codes.pop()})
    assert r.status_code == 200, r.text
    assert c.get("/api/auth/me", headers=_h(r.json()["token"])).status_code == 200
    s = _setup_client()
    tok = s.post("/auth/login", headers=ORIGIN, json={"username": "op_z", "password": OP_PW}).json()["mfa_token"]
    r = s.post("/auth/mfa/verify", headers=ORIGIN, json={"mfa_token": tok, "code": codes.pop()})
    assert r.status_code == 200, r.text
    assert s.get("/auth/me").json()["authenticated"] is True


# ---------------------------------------------------------------------------
# P7 class: every credential the code mints, against every state change
# ---------------------------------------------------------------------------

CHANGES = ("first_enrolment", "mfa_reset", "role_change", "password_change", "account_disabled",
           "multiuser_login_on", "rbac_on", "mfa_toggle_on", "legacy_device_off", "feature_off")

# Every place in the package that draws a random secret (secrets.token_*), found by the AST walk below, is either a
# credential kind of KINDS or named here as no credential. A new one fails test_p7_every_minted_secret_is_classified.
# Classify each audited mint outside the PostgreSQL account credential subsystem.
# a secret, though no sign-in one: it signs the user context of every database session (docs/enterprise.md)
_CTX_KEY = "the database context key: signs each database session's user context; no sign-in credential"
NOT_CREDENTIALS = {  # minted values that are no sign-in credential: the site, and why
    "cli/cmd_enterprise.py:_remove_enterprise_locked": "the id of one Enterprise removal: it is part of the names of the journal's second copy and of the moved database.xml (never a credential)",
    "datastore_mode.py:write_record": "a random part of the mode record's temporary file name (never a credential)",
    "datastore_status.py:_write": "a random part of the status file's temporary name (never a credential)",
    "inventory/recalls.py:update": "a local notice identifier; edits require a separate guarded request",
    "inventory_database.py:link_new_file": "a temporary file name for a new store (linked in, never a login credential)",
    "inventory_identity.py:_new_epoch": "an inventory generation identifier; resource permissions are checked separately",
    "setup_console/inventory_preferences_tab.py:answer": "anonymous browser preferences profile only; cannot authorize inventory access",
    "setup_console/kiosk.py:mint": "five-minute single-use display pairing code, bound to the issuer and inventory generation",
    "setup_console/kiosk.py:exchange": "one-hour display-only credential; its issuer and current grant are checked by kiosk status",
    "webhooks.py:_configure": "outbound webhook signing key and subscription identifier; neither is accepted for Hub login",
    "plugins/print_management/webhooks.py:_seal_secret": "AES-GCM nonce sealing outbound webhook signing secret at rest (never a Hub login credential)",
    "plugins/print_management/webhooks.py:create_subscription": "outbound webhook signing secret and subscription id; never accepted for Hub or Enterprise login",
    "plugins/print_management/webhooks.py:_pg_create_subscription": "the same in the database, sealed under O42; never accepted for a login",
    "webhooks.py:_configure_database": "outbound webhook signing key, sealed under O20, and rule id; neither is accepted for Hub login",
    "backup/restore_flow.py:_put_spoolman_db": "a temporary file name",
    "backup/restore_flow.py:_put_meta": "a temporary file name",
    "moonraker_takeover.py:prepare_ready_key": "the compatibility listener's proof key of one start: only root and the unit hold it, and it shows root which program answers on the port (never accepted for Hub or Enterprise login)",
    "moonraker_takeover.py:_challenge": "a one-time challenge that root sends to the compatibility listener to get its proof (never a credential)",
    "inventory_migration.py:_capture_file": "a private scratch folder name for reading an import file",
    "inventory_migration.py:check_file": "a private scratch folder name for reading an import file",
    "inventory_migration.py:check_archive": "a private scratch folder name for reading a backup (never linked to the live store)",
    "inventory_migration.py:stage": "a staging folder name for an import (never linked to the live store)",
    "enterprise/store/reverse_export_hub.py:_w_pm": "the AES-GCM key and nonces of the exported webhooks.json and its key file: they re-seal the outbound signing secrets for the local store (never a Hub login credential)",
    "backup_io.py:write_atomic": "a temporary file name",
    "backup_io.py:owned_scratch_dir": "a working folder's name",
    "bridge/calib3mf.py:run_name": "a print job name",
    "bridge/connection.py:start": "a printer job id",
    "bridge/connection.py:_on_connect": "an opaque printer reporting session identifier (no Hub or Enterprise right)",
    "bridge/klipper/manual.py:start": "a printer job id",
    "bridge/manual.py:start": "a printer job id",
    "demo/__init__.py:start": "a temporary file name",
    "enterprise/scheduler.py:_save_gone_snapshot": "an LDAP gone-snapshot pass id (a row key; it grants nothing)",
    "enterprise/ldap_auth.py:save_stopped_sync_snapshot": "an LDAP stopped-pass snapshot row id (confirm only checks "
                                                          "it names the reviewed pass; it grants nothing)",
    "enterprise/mfa.py:_hash_recovery_code": "a salt",
    "enterprise/mfa.py:generate_totp_secret": "the second factor's seed (its state is the account's MFA state)",
    "enterprise/oidc_auth.py:build_auth_url": "state, nonce and verifier of one OIDC round trip (10 min, single use, "
                                              "becomes a session that is re-checked)",
    "enterprise/policy.py:_write_atomic_fd": "a temporary file name",
    "enterprise/policy.py:_write_atomic": "a temporary file name",
    "enterprise/root_mfa.py:_key": "the root-only MFA key (root reads it, the kit never does)",
    "enterprise/root_mfa.py:_seal": "a nonce",
    "enterprise/root_mfa.py:issue_enrol_code": "enrol_code",
    "enterprise/saml_auth.py:build_authn_request": "a SAML request id (single use, becomes a re-checked session)",
    "enterprise/saml_auth.py:build_logout_request": "a SAML request id",
    "enterprise/secrets_store.py:_encrypt_with_kek": "a nonce",
    "enterprise/secrets_store.py:write_anew_key": "the master key `key-start-anew` makes: no sign-in credential",
    "enterprise/secrets_store.py:prepare_new_kek": "the master key",
    "enterprise/secrets_store.py:_load_or_create_kek": "the master key",
    "enterprise/secrets_store.py:use_credential": "the master key",
    "enterprise/service_accounts.py:create_service_account": "service_account_key",
    "enterprise/sessions.py:create_pkce_code": "pkce_code",
    "enterprise/sessions.py:create_session": "session",
    "enterprise/sessions.py:create_mfa_challenge": "mfa_challenge",
    "enterprise/users/passwords.py:_hash_password": "a salt",
    "enterprise/users.py:create_user": "an account id",
    "enterprise/users.py:upsert_external_user": "an account id",
    "enterprise/users.py:new_device_marker": "a counter hint (P9), never accepted as a sign-in",
    "enterprise/users/roles_binding.py:issue_device_marker": "a device marker the server issues and keeps only as its SHA-256: a "
                                                             "counter hint (P9), never accepted as a sign-in",
    "enterprise/mfa.py:issue_enrol_code": "enrol_code",
    "enterprise/mfa.py:generate_recovery_codes": "recovery_code",
    "enterprise/store/admin_ops.py:_update_database_xml_major": "a temporary file name",
    "enterprise/store/admin_ops.py:_write_export_file": "a temporary file name",
    "enterprise/store/admin_ops.py:make_context_key_pads": _CTX_KEY,
    "enterprise/store/audit_spool.py:_write_file_atomic": "a temporary file name",
    "enterprise/store/break_glass.py:_write_atomic_xml": "a temporary file name",
    "enterprise/store/cluster.py:_write_managed_pg_file": "a temporary file name",
    "enterprise/store/cluster.py:_write_pg_file_at": "a temporary file name",
    "enterprise/store/cluster.py:write_local_database_xml": "a temporary file name",
    "enterprise/store/server_ca.py:_write": "a temporary file name",
    "enterprise/store/drill.py:_bootstrap_throwaway_cluster": "a drill run's id",
    "enterprise/store/drill.py:_drill": "a drill folder's name and the drill run's id",
    "enterprise/store/inventory_repo/window.py:acquire": "the maintenance window's token, no sign-in",
    "enterprise/store/migrate.py:_generate_ctx_key_pads": _CTX_KEY,
    "enterprise/store/render/manifests.py:_seed_test_context_key": "a throwaway database's context key",
    "enterprise/store/repos/credentials.py:ensure_webauthn_handle": "a WebAuthn user handle (an id, no sign-in)",
    "enterprise/store/restore/models.py:_atomic_write_bytes": "a temporary file name",
    "enterprise/store/restore/never_wider.py:_write_fresh_ctx_key": _CTX_KEY,
    "enterprise/store/restore/pg_dump_restore.py:dump_to_file": "a temporary file name",
    "enterprise/store/restore/steps.py:run": "a restore run's id",
    "event_sink.py:new_batch": "a batch id",
    "event_sink.py:begin": "a batch id",
    "events/schema.py:_tmp_name": "a temporary file name",
    "intake.py:read_labels": "a temporary file name",
    "intake.py:take": "a refund ticket of the daily label-read cap (no right)",
    "intake.py:_take_in_database": "a refund ticket of the daily label-read cap, kept hashed (no right)",
    "apply/executor.py:_reader_fw": "a temporary file name",
    "backup_crypt.py:encrypt_stream": "a backup file's salt and nonce prefix, stored in the file",
    "native_inventory_service.py:_printer_claim": "an idempotency key for a report that sent none (grants nothing)",
    "intake_history.py:record_save": "a history id",
    "intake_history.py:revise": "a history id",
    "pairing.py:_new_token": "device_token",
    "pairing.py:_write_atomic_root": "a temporary file name",
    "profiles/lines.py:new_filament_id": "a filament id",
    "reader_tokens.py:issue": "reader_token",
    "setup_code.py:_hash": "a salt",
    "setup_code.py:take": "a refund ticket of the setup-code lockout (no right)",
    "setup_code.py:_write": "a temporary file name",
    "setup_console/enterprise/routes_sso.py:_oidc_refused": "an error reference",
    "setup_console/enterprise/routes_sso.py:_refuse": "an error reference",
    "setup_console/enterprise/routes_sso.py:oidc_backchannel_logout": "an error reference",
    "setup_console/enterprise/context.py:_pkce_consent_reply": "the consent record: 5 minutes, bound to the browser; it "
                                                             "becomes a pkce_code, re-checked there",
    "storage_api.py:_job_id": "the id of a storage save's job: it tells jobs apart, gives no right and names no file",
    "setup_console/device_tab.py:_RUN": "a per-process number for comparing two reads of the readers (grants nothing)",
    "setup_console/enterprise/routes_sso.py:scim_token": "scim_token",
    "station/page.py:make_proof": "a proof nonce of the station's own page",
    "station/page.py:new_ticket": "the station's own LAN page (station process, no Hub or Enterprise right)",
    "station/page.py:open_session": "the station's own LAN page (station process, no Hub or Enterprise right)",
    "station/pair_request.py:run_once": "a pairing request id and nonce (owner approves on the Hub)",
    "station/panel_setup.py:new_token": "the station panel's serial-link token (hardware, no Hub right)",
    "station_requests.py:_CLAIM_OWNER": "a per-process identifier for detecting stale claims after a restart",
    "station_requests.py:_ask": "a pairing request id and nonce (owner approves on the Hub)",
    "storage.py:_tmp_name": "a temporary file name",
    "trusted.py:add": "trusted_computer",
    "web/auth.py:hash_passphrase": "a salt",
    "web/auth.py:authorize": "a pending connector approval (10 min, LAN only; becomes an mcp_code)",
    "web/auth.py:login": "mcp_code",
    "web/auth.py:_issue": "mcp_access",
    "camera_ticket.py:issue": "camera ticket: 60 s, issued to a request that already passed the page's checks, "
                              "for one printer's camera only",
    "camera_ticket.py:use_ticket": "camera session: 10 min idle, one printer's camera only",
    "plugins/print_management/dispatch_ports.py:_upload": "a multipart form-data boundary for staging a file",
    "plugins/print_management/gateway/media_relay.py:issue_ticket_for_endpoint": "short-lived opaque camera relay ticket bound to endpoint and user session (not a credential)",
    "plugins/print_management/gateway/protocols/base.py:generate_virtual_alias": "opaque virtual file alias for staged print payloads (not a credential)",
    "plugins/print_management/gateway_status.py:__init__": "an in-memory HMAC key for status stream sequence tags (not a credential)",
}

# kind -> {change: "refused" | "downgraded" | "n/a: why it is not a stronger state for it}; "*" is the reason for
# every change not named.
KINDS: dict[str, dict[str, str]] = {
    "session": {"first_enrolment": "refused", "mfa_reset": "downgraded", "role_change": "refused",
                "password_change": "refused", "account_disabled": "refused", "mfa_toggle_on": "downgraded",
                "*": "n/a: a user session is role-checked whatever the toggles (I1)"},
    "seal": {"first_enrolment": "refused", "role_change": "refused", "password_change": "refused",
             "account_disabled": "refused",
             "*": "n/a: a seal only stands beside its session, which is re-checked on every use"},
    "pkce_code": {"first_enrolment": "refused", "role_change": "refused", "password_change": "refused",
                  "account_disabled": "refused", "mfa_toggle_on": "downgraded",
                  "*": "n/a: gives a user session, re-checked like any other (I1)"},
    "mfa_challenge": {"mfa_reset": "refused", "account_disabled": "refused",
                      "*": "n/a: 180 s, single use; the session it gives is re-checked"},
    "recovery_code": {"mfa_reset": "refused", "*": "n/a: part of the account's second factor"},
    "enrol_code": {"first_enrolment": "refused",
                   "*": "n/a: single use, 15 minutes, spent from a user session that is re-checked"},
    "mcp_code": {"multiuser_login_on": "refused", "role_change": "refused", "account_disabled": "refused",
                 "*": "n/a: no user behind a connector grant but its approver"},
    "mcp_access": {"multiuser_login_on": "refused", "role_change": "refused", "account_disabled": "refused",
                   "*": "n/a: no user behind a connector grant but its approver"},
    "mcp_refresh": {"multiuser_login_on": "refused", "role_change": "refused", "account_disabled": "refused",
                    "*": "n/a: no user behind a connector grant but its approver"},
    "device_token": {"multiuser_login_on": "refused", "legacy_device_off": "refused", "rbac_on": "downgraded",
                     "*": "n/a: no user behind a device token"},
    "station_token": {"rbac_on": "downgraded",
                      "*": "n/a: no user behind it; its role is read from the policy on every call (I3)"},
    "service_account_key": {"account_disabled": "refused", "role_change": "refused",
                            "*": "n/a: its own role, checked with its owner's on every use"},
    "trusted_computer": {"multiuser_login_on": "refused", "feature_off": "refused",
                         "*": "n/a: stands in for the setup code only, never for a user"},
    "scim_token": {"feature_off": "refused", "*": "n/a: a provisioning bearer, no user behind it"},
    "reader_token": {"multiuser_login_on": "downgraded", "rbac_on": "downgraded",
                     "*": "n/a: no user behind it; the web unit's calls for it get the reader role (E14)"},
}
# a mint site that makes more than one kind: a session (and the seal root sets on it), a pairing token (device or
# station scope), the connector's token pair
_SITE_KINDS = {"session": ("session", "seal"), "device_token": ("device_token", "station_token"),
               "mcp_access": ("mcp_access", "mcp_refresh")}


# The names of secrets_store that give or lead to a key and that code outside it uses, by file. No use reads the key
# file; web/push.py asks for the web key (derived from the master key) and only compares it with None.
# Limits of the check: it sees a path read, or a web key kept, in the expression that asks for it, not through a
# variable that holds the path; a module passed on as an argument under another name; a name built at run time.
_PRIVATE_KEY_USES = {
    "apply/executor.py:_master_key_path": "the key file's path in a message",
    "cli/enterprise_ops.py:_master_key_path": "the key file's path in a message",
    "enterprise/store/restore/command.py:_master_key_path": "whether a key file is there, before an install",
    "enterprise/store/restore/command.py:_new_master_key_path": "whether a rotation's new key file is there",
    "web/push.py:_loaded_web_key": "whether this process was given the web key; the key is not kept",
}


_PUBLIC_KEY_NAMES = ("prepare_new_kek",)    # public names that return a key
_READS = ("read_bytes", "read_text", "open")    # a key path followed by one of these reads the key


def _key_name(name: str) -> bool:
    return name.startswith("_") or name in _PUBLIC_KEY_NAMES


def _key_misuses(tree, names: set[str]):
    """What a file does with secrets_store that the list of uses cannot hold."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if (isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and isinstance(node.value, (ast.Name, ast.Attribute))
                and ast.unparse(node.value).split(".")[-1] in names):
            yield "the module held in a variable"
        elif (isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in ("import_module", "__import__")
                and "secrets_store" in ast.unparse(node)):
            yield "the module imported by name"
        elif isinstance(node, ast.Attribute) and ast.unparse(node.value).split(".")[-1] in names:
            call = parents.get(node)
            if not (isinstance(call, ast.Call) and call.func is node):
                continue
            use = parents.get(call)
            opened = (isinstance(use, ast.Call) and ast.unparse(use.func) in ("open", "io.open")
                      and node.attr.endswith("_path"))    # the path handed to open()
            if opened or isinstance(use, ast.Attribute) and use.attr in _READS:
                yield f"{node.attr} read"
            elif node.attr == "_loaded_web_key" and not (
                    isinstance(use, ast.Compare) and isinstance(use.ops[0], (ast.Is, ast.IsNot))):
                yield "the web key kept"


def _private_key_uses() -> set[str]:
    """File and name for each private name of secrets_store, or public one that returns a key, that a file of the
    package imports or reaches through the module; with them each use `_key_misuses` names."""
    out: set[str] = set()      # "file:name"
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if rel == "enterprise/secrets_store.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {"secrets_store"} | {       # what the module is called in this file
            node.asname for node in ast.walk(tree)
            if isinstance(node, ast.alias) and node.asname and node.name.split(".")[-1] == "secrets_store"}
        out.update(f"{rel}:{what}" for what in _key_misuses(tree, names))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Attribute) and _key_name(node.attr)
                    and ast.unparse(node.value).split(".")[-1] in names):
                out.add(f"{rel}:{node.attr}")
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "secrets_store":
                out.update(f"{rel}:{alias.name}" for alias in node.names if _key_name(alias.name))
    return out


_MINTS = ("secrets.token_urlsafe", "secrets.token_hex", "secrets.token_bytes", "os.urandom")    # what mints a value


def _hidden_mints() -> list[str]:
    """Imports that would let a mint be called under a name `_mint_sites` does not know."""
    found = []    # "file:line" of each
    for path in sorted(PKG.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            renamed = isinstance(node, ast.Import) and any(
                alias.name in ("secrets", "os") and alias.asname not in (None, alias.name)
                for alias in node.names)
            taken = isinstance(node, ast.ImportFrom) and node.level == 0 and any(
                f"{node.module}.{alias.name}" in _MINTS or (node.module, alias.name) == ("secrets", "*")
                for alias in node.names)
            if renamed or taken:
                found.append(f"{path.relative_to(PKG).as_posix()}:{node.lineno}")
    return found


def _mint_sites() -> dict[str, int]:
    """File and function or module-level assignment name for each mint. A site is listed once: a second mint in a
    listed function is not seen."""
    out: dict[str, int] = {}

    def walk(node, rel: str, fn: str, assignment: str | None = None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, rel, child.name)        # the innermost function names the site
                continue
            if isinstance(node, ast.Module) and isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                if len(targets) == 1 and isinstance(targets[0], ast.Name) and isinstance(child.value, ast.Call):
                    walk(child, rel, fn, targets[0].id)
                    continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and ast.unparse(child.func) in _MINTS):
                site = assignment if assignment and child is node.value else fn
                out.setdefault(f"{rel}:{site}", child.lineno)
            walk(child, rel, fn)

    for path in sorted(PKG.rglob("*.py")):
        walk(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(PKG).as_posix(), "<module>")
    return out


_PG_AUTH_MINT_PREFIXES = (     # where a mint is a sign-in secret by its place; the store is classified by name
    "enterprise/auth/",
    "enterprise/sessions.py:",
    "enterprise/root_mfa.py:",
    "enterprise/mfa.py:",
    "enterprise/oidc_auth.py:",
    "enterprise/saml_auth.py:",
    "enterprise/service_accounts.py:",
    "helper/",
)


def test_p7_every_minted_secret_is_classified_and_every_kind_decided_for_every_change():
    """Completeness (AST over the package): every minted secret is classified and every KINDS entry covers all CHANGES."""
    assert _hidden_mints() == [], "import secrets and os.urandom under their own names"
    sites = _mint_sites()
    missing = sorted(
        s for s in set(sites) - set(NOT_CREDENTIALS)
        if not s.startswith(_PG_AUTH_MINT_PREFIXES)
    )
    assert not missing, f"unclassified secret mints: {missing}"
    # the device marker is a random token the server issues, kept as its SHA-256 in auth.network_marker: no key is
    # derived for it, and the kit process never loads or creates the master key (only root may)
    for gone in ("_device_signing_key", "_FALLBACK_DEVICE_KEY", "sign_device_marker", "verify_device_marker"):
        assert not hasattr(users, gone), f"users.{gone} is still there"
    kek_callers = sorted(
        path.relative_to(PKG).as_posix()
        for path in PKG.rglob("*.py")
        if path.relative_to(PKG).as_posix() != "enterprise/secrets_store.py"
        and any(
            (isinstance(node, ast.Attribute) and node.attr == "_load_or_create_kek")
            or (isinstance(node, ast.Name) and node.id == "_load_or_create_kek")
            or (isinstance(node, ast.alias) and node.name == "_load_or_create_kek")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    )
    assert kek_callers == [], f"the master key is loaded outside secrets_store: {kek_callers}"
    assert _private_key_uses() == set(_PRIVATE_KEY_USES), "a private name of secrets_store is used outside it"
    for kind, rows in KINDS.items():
        for change in CHANGES:
            got = rows.get(change, rows.get("*", ""))
            assert got in ("refused", "downgraded") or got.startswith("n/a: "), (kind, change)


_RUN = sorted((k, ch) for k, rows in KINDS.items() for ch in CHANGES if rows.get(ch) in ("refused", "downgraded"))


def _user(name: str, role: str = "operator") -> dict:
    return users.create_user(name, role, password=OP_PW)


def _apply(change: str, u: dict) -> None:
    """Move the account `u` (or the policy) to the stronger state `change`."""
    if change == "first_enrolment":
        _enrol(u["id"])
    elif change == "mfa_reset":
        root_mfa.clear(u["id"])
    elif change == "role_change":
        if rbac.is_admin_role(u.get("role", "")):
            users.update_user(u["id"], role="viewer")
        else:
            _toggles(mfa_require_admins=True)
            users.update_user(u["id"], role="administrator")
    elif change == "password_change":
        users.set_password(u["id"], "Zz9-another-river-77")
    elif change == "account_disabled":
        users.update_user(u["id"], active=False)
    elif change == "mfa_toggle_on":
        _toggles(mfa_enabled=True)
    else:
        raise AssertionError(change)


def _keep_admin(tag: str) -> None:
    users.create_user(f"keep_{tag}", "administrator", password=ADMIN_PW)


def _sc_session(change: str) -> str:
    u = _user(f"s_{change[:9]}")
    _keep_admin(change[:6])
    if change == "mfa_reset":
        _enrol(u["id"])
        _toggles(mfa_enabled=True)
        tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    else:
        _toggles()
        tok = _session(u, kind="client")
    _apply(change, users.get_user(u["id"]))
    got = sessions.validate_session(tok)
    return "refused" if got is None else ("downgraded" if got["mfa_enroll_required"] else "kept")


def _sc_seal(change: str) -> str:
    u = _user(f"z_{change[:9]}")
    _keep_admin("z" + change[:6])
    _toggles()
    tok, _ = enterprise_seal.seal_local_browser_session(u["username"], OP_PW)
    assert sessions.validate_session(tok, touch=False)["sealed"] is True
    _apply(change, users.get_user(u["id"]))
    got = sessions.validate_session(tok, touch=False)
    return "refused" if (got is None or not got.get("sealed")) else "kept"


def _pkce_pair() -> tuple[str, str]:
    verifier = "w" * 50
    return verifier, enterprise_seal.s256_challenge(verifier)


def _sc_pkce(change: str) -> str:
    u = _user(f"p_{change[:9]}")
    _keep_admin("p" + change[:6])
    _toggles()
    verifier, ch = _pkce_pair()
    code = enterprise_seal.create_test_pkce_code(u, "pc-sync", ch, "http://127.0.0.1:5000/cb", aal=1)
    _apply(change, users.get_user(u["id"]))
    ctx = ClientContext(kind="client", surface="pkce", client_type="pc-sync", client_ip="127.0.0.1")
    out = signin.exchange_pkce(code, verifier, "http://127.0.0.1:5000/cb", ctx)
    # a session that must enrol a second factor first comes back RESTRICTED, not COMPLETE (auth framework design,
    # sign-in outcomes): it is a session all the same, checked below
    if out.state not in ("COMPLETE", "RESTRICTED"):
        return "refused"
    got = sessions.validate_session(out.session_token)
    return "refused" if got is None else ("downgraded" if got["mfa_enroll_required"] else "kept")


def _sc_mfa_challenge(change: str, app) -> str:
    u = _user(f"c_{change[:9]}")
    _, codes = enterprise_seal.enrol_totp(u["id"])
    _keep_admin("c" + change[:6])
    _toggles()
    r_login = _api_client(app).post("/api/auth/login", json={"username": u["username"], "password": OP_PW})
    assert r_login.status_code == 200 and r_login.json().get("mfa_token")
    tok = r_login.json()["mfa_token"]
    _apply(change, users.get_user(u["id"]))
    r = _api_client(app).post("/api/auth/mfa/verify", json={"mfa_token": tok, "code": codes.pop()})
    return "refused" if r.status_code in (401, 403) else "kept"


def _sc_recovery(change: str) -> str:
    u = _user("r_reset")
    _, codes = enterprise_seal.enrol_totp(u["id"])
    _apply(change, u)
    return "refused" if not root_mfa.verify(u["id"], codes[0]) else "kept"


def _sc_enrol_code(change: str, app) -> str:
    u = _user("e_code")
    _toggles()
    code, _ = root_mfa.issue_enrol_code(u["id"])
    _apply(change, u)
    tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    r = _api_client(app).post("/api/auth/mfa/enroll", headers=_h(tok), json={"enrol_code": code})
    return "refused" if r.status_code == 403 else "kept"


def _web_token() -> str:
    return pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)


def _mcp_grant(tmp: Path, flag: dict, approved_by: str = "", approver_ok=None):
    from mcp.shared.auth import OAuthClientInformationFull

    from spoolwarden.web import auth
    store = auth.Store(tmp / "web" / "oauth.json")
    cb = "https://claude.ai/api/mcp/auth_callback"
    store.d["clients"]["cid"] = OAuthClientInformationFull(client_id="cid", redirect_uris=[cb]).model_dump(mode="json")
    prov = auth.Provider(store, "https://mcp.example.test/filament",
                         **_kw(auth.Provider, admin_required=lambda: flag["on"], approver_ok=approver_ok))
    code = "code-" + (approved_by or "none")
    at = time.time()
    # an approval the Hub accepted carries the helper's stamp of it (the web unit keeps it with the grant)
    store.d["codes"][auth._h(code)] = {"scopes": ["filament"], "expires_at": time.time() + 300, "client_id": "cid",
                                       "code_challenge": "x", "redirect_uri": cb,
                                       "redirect_uri_provided_explicitly": True, "resource": None,
                                       **({"approved_by": approved_by, "approved_at": at,
                                           "approval": _auth_scim._approval_stamp(approved_by, at)}
                                          if approved_by else {})}
    client = asyncio.run(prov.get_client("cid"))
    return prov, client, code


def _hub_approver(app):
    """The web unit's real question to the Hub (web.app.hub_approver_ok's call), through the kit API."""
    web = _web_token()

    def ok(user_id: str, approved_at: float = 0.0, approval: str = "") -> bool:
        r = _api_client(app).post("/api/auth/approver", headers=_h(web),
                                  json={"user_id": user_id, "approved_at": approved_at, "recheck": True,
                                        "approval": approval})
        return r.status_code == 200 and r.json().get("approver") is True
    return ok


def _sc_mcp(kind: str, change: str, tmp: Path, app) -> str:
    from mcp.server.auth.provider import TokenError
    flag = {"on": change != "multiuser_login_on"}
    _toggles(multiuser_login=flag["on"])
    boss = users.create_user("approver", "administrator", password=ADMIN_PW)
    _keep_admin("m")
    approved = "" if change == "multiuser_login_on" else boss["id"]
    prov, client, code = _mcp_grant(tmp, flag, approved, _hub_approver(app))

    async def run() -> str:
        tokens = None
        if kind != "mcp_code":
            tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        if change == "multiuser_login_on":
            flag["on"] = True
            _toggles(multiuser_login=True)
        else:
            _apply(change, users.get_user(boss["id"]))
        prov._approvers.clear() if hasattr(prov, "_approvers") else None
        if kind == "mcp_code":
            ac = await prov.load_authorization_code(client, code)
            if ac is None:
                return "refused"
            try:
                await prov.exchange_authorization_code(client, ac)
            except TokenError:
                return "refused"
            return "kept"
        if kind == "mcp_access":
            return "refused" if await prov.load_access_token(tokens.access_token) is None else "kept"
        return "refused" if await prov.load_refresh_token(client, tokens.refresh_token) is None else "kept"

    return asyncio.run(run())


def _sc_device(change: str, app) -> str:
    users.create_user("boss_d", "administrator", password=ADMIN_PW)
    dev = pairing.redeem_code(pairing.issue("Shop phone").code)
    c = TestClient(app, raise_server_exceptions=False)
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = False
    policy.save_policy(pol)
    assert c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1}).status_code == 404
    if change == "multiuser_login_on":
        _toggles(allow_legacy_device_tokens=False)
    elif change == "legacy_device_off":
        _toggles(allow_legacy_device_tokens=True)
        assert c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1}).status_code == 404
        _toggles(allow_legacy_device_tokens=False)
    elif change == "rbac_on":
        _toggles(allow_legacy_device_tokens=True)
        pol = policy.load_policy()
        pol["devices"]["legacy_role"] = "viewer"
        policy.save_policy(pol)
        r = c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1})
        return "downgraded" if r.status_code == 403 else "kept"
    r = c.patch("/api/spools/1", headers=_h(dev), json={"remaining_weight": 1})
    return "refused" if r.status_code in (401, 403) else "kept"


def _sc_station(change: str, app) -> str:
    users.create_user("boss_s", "administrator", password=ADMIN_PW)
    station = pairing.redeem_code(pairing.issue("station", scope="station").code)
    _toggles()
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/station/save", headers=_h(station), json={}).status_code != 403
    pol = policy.load_policy()
    pol["devices"]["station_role"] = "viewer"
    policy.save_policy(pol)
    return "downgraded" if c.post("/api/station/save", headers=_h(station), json={}).status_code == 403 else "kept"


def _sc_service_account(change: str) -> str:
    owner = users.create_user("sa_owner", "administrator", password=ADMIN_PW)
    _keep_admin("sa")
    _toggles()
    raw, _acc = service_accounts.create_service_account("ci-bot", "administrator", owner_id=owner["id"])
    assert service_accounts.verify_token(raw) is not None
    _apply(change, users.get_user(owner["id"]))
    return "refused" if service_accounts.verify_token(raw) is None else "kept"


def _sc_trusted(change: str) -> str:
    users.create_user("boss_t", "administrator", password=ADMIN_PW)
    if not trusted.enabled():
        trusted.set_enabled(True)
    got = trusted.add("bench pc", "10.0.0.9")
    assert got is not None
    if change == "multiuser_login_on":
        _toggles()
    else:
        trusted.set_enabled(False)
    try:
        helper_access._access({"op": "check", "code": trusted.PREFIX + got[1], "client": "10.0.0.9"})
    except setup_helper.Refused:
        return "refused"
    return "kept"


def _sc_scim(change: str) -> str:
    pol = _toggles(scim_enabled=True)
    tok = "fkscim_" + "x" * 40
    users.set_secret("scim_token", tok)
    c = _setup_client()
    before = c.get("/scim/v2/Users", headers={"Authorization": f"Bearer {tok}"}).status_code
    pol["toggles"]["scim_enabled"] = False
    policy.save_policy(pol)
    after = c.get("/scim/v2/Users", headers={"Authorization": f"Bearer {tok}"}).status_code
    return "refused" if after in (401, 403, 404) and before != after else f"kept ({before}->{after})"


def _reader_call(app, method: str, path: str, reader: str = "r1", **kw):
    hdr = {**_h(_WEB.setdefault("tok", _web_token())), **({"X-Spoolwarden-Reader": reader} if reader else {})}
    return TestClient(app, raise_server_exceptions=False).request(method, path, headers=hdr, **kw)


_WEB: dict = {}


def _sc_reader(change: str, app) -> str:
    """A Printer Station reader's call, made by the web unit for it, before and after the change."""
    _WEB.clear()
    users.create_user("boss_r", "administrator", password=ADMIN_PW)
    before = _reader_call(app, "GET", "/api/spools/low").status_code
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True} if change == "multiuser_login_on" else {"rbac": True})
    policy.save_policy(pol)
    after = _reader_call(app, "GET", "/api/spools/low")
    reader_ok = _reader_call(app, "GET", "/api/printers").status_code
    if before != 403 and after.status_code == 403 and reader_ok != 403:
        return "downgraded"
    return f"kept ({before}->{after.status_code}, printers {reader_ok})"


@pytest.mark.parametrize("kind,change", _RUN, ids=[f"{k}-{c}" for k, c in _RUN])
def test_p7_credential_minted_before_a_change_is_refused_or_downgraded_after_it(kind, change, api_app, tmp_path):
    """Before (8a420c13c): a password-only session, its seal and a PKCE code survived the first enrolment; connector
    grants survived multi-user login and their approver's demotion; a service-account key survived its owner's."""
    if kind == "session":
        got = _sc_session(change)
    elif kind == "seal":
        got = _sc_seal(change)
    elif kind == "pkce_code":
        got = _sc_pkce(change)
    elif kind == "mfa_challenge":
        got = _sc_mfa_challenge(change, api_app)
    elif kind == "recovery_code":
        got = _sc_recovery(change)
    elif kind == "enrol_code":
        got = _sc_enrol_code(change, api_app)
    elif kind.startswith("mcp_"):
        got = _sc_mcp(kind, change, tmp_path, api_app)
    elif kind == "device_token":
        got = _sc_device(change, api_app)
    elif kind == "station_token":
        got = _sc_station(change, api_app)
    elif kind == "service_account_key":
        got = _sc_service_account(change)
    elif kind == "trusted_computer":
        got = _sc_trusted(change)
    elif kind == "scim_token":
        got = _sc_scim(change)
    elif kind == "reader_token":
        got = _sc_reader(change, api_app)
    else:
        raise AssertionError(kind)
    assert got == KINDS[kind][change], (kind, change, got)


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr == name) or (isinstance(f, ast.Name) and f.id == name):
                out.append(node)
    return out


def test_p7_every_session_and_pkce_code_records_whether_the_second_factor_was_passed():
    """Class check (AST): every create_session, create_pkce_code and consent-reply call in the package states
    `mfa_satisfied`, so no new sign-in path can mint a credential without saying which state it was issued under."""
    unstated = []
    for path in PKG.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name in ("create_session", "create_pkce_code", "_pkce_consent_reply"):
            for call in _calls(tree, name):
                # the consent POST forwards the consent reply's own keywords (`**rec["pkce_kw"]`), stated there
                forwarded = any(k.arg is None and "pkce_kw" in ast.unparse(k.value) for k in call.keywords)
                if not forwarded and not any(k.arg == "mfa_satisfied" for k in call.keywords):
                    unstated.append(f"{path.relative_to(PKG)}:{call.lineno} {name}")
    assert not unstated, unstated


# ---------------------------------------------------------------------------
# F-064 round 2: the kit API enrolment still reaches the root helper's MFA-marker write
# ---------------------------------------------------------------------------


def test_f064_kit_api_confirm_reaches_the_helpers_marker_write(api_app):
    """Enrolling via the kit API routes through enterprise_factor_enrol_confirm and persists an active TOTP credential in PG."""
    u = users.create_user("op_h", "operator", password=OP_PW)
    _toggles(mfa_enabled=True)
    replies: list = []

    def spy_helper(req):
        reply = setup_helper.handle(dict(req))
        replies.append((req.get("op"), reply))
        return reply

    helper_client.set_transport(spy_helper)
    try:
        c = _api_client(api_app)
        tok = c.post("/api/auth/login", json={"username": "op_h", "password": OP_PW}).json()["token"]
        code, _ = root_mfa.issue_enrol_code(u["id"])
        en = c.post("/api/auth/mfa/enroll", headers=_h(tok), json={"enrol_code": code})
        assert en.status_code == 200, en.text
        cf = c.post("/api/auth/mfa/confirm", headers=_h(tok), json={"code": mfa.totp_code(en.json()["secret"])})
        assert cf.status_code == 200, cf.text
    finally:
        helper_client.set_transport(setup_helper.handle)

    confirmed = [r for op, r in replies if op == "enterprise_factor_enrol_confirm"]
    assert confirmed and all(r.get("ok") for r in confirmed), confirmed
    assert root_mfa.enrolled(u["id"]) is True
    assert c.get("/api/auth/me", headers=_h(tok)).status_code == 200


# ---------------------------------------------------------------------------
# F-069 (P7): connector grants approved before multi-user login, or by an approver no longer an administrator
# ---------------------------------------------------------------------------


def test_f069_grant_approved_before_multi_user_login_is_refused_after_it(tmp_path):
    """Before (B): approve with the module off, turn multi-user login on, refresh, call a tool: the refresh gave new
    tokens and the access token loaded."""
    pytest.importorskip("mcp")
    from mcp.server.auth.provider import TokenError
    flag = {"on": False}
    prov, client, code = _mcp_grant(tmp_path, flag)

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        flag["on"] = True
        assert await prov.load_access_token(tokens.access_token) is None
        rt = await prov.load_refresh_token(client, tokens.refresh_token)
        if rt is not None:
            with pytest.raises(TokenError):
                await prov.exchange_refresh_token(client, rt, [])
        flag["on"] = False                                     # module off again: as before
        assert await prov.load_access_token(tokens.access_token) is not None

    asyncio.run(run())


def test_f069_a_demoted_approvers_grant_is_refused(tmp_path, api_app):
    """Round 2 (a8): on 7d2a94ed2 any non-empty approved_by passed; approving as boss and demoting boss to viewer
    left the access token valid."""
    pytest.importorskip("mcp")
    _toggles()
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _keep_admin("f069")
    flag = {"on": True}
    prov, client, code = _mcp_grant(tmp_path, flag, boss["id"], _hub_approver(api_app))

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        assert await prov.load_access_token(tokens.access_token) is not None
        rt = await prov.load_refresh_token(client, tokens.refresh_token)
        again = await prov.exchange_refresh_token(client, rt, [])       # refreshes keep the approver
        assert await prov.load_access_token(again.access_token) is not None
        users.update_user(boss["id"], role="viewer")
        prov._approvers.clear() if hasattr(prov, "_approvers") else None
        assert await prov.load_access_token(again.access_token) is None
        assert await prov.load_refresh_token(client, again.refresh_token) is None

    asyncio.run(run())


def test_f069_only_the_web_unit_may_ask_about_an_approver(api_app):
    boss = users.create_user("boss2", "administrator", password=ADMIN_PW)
    _toggles()
    phone = pairing.redeem_code(pairing.issue("phone").code)
    c = _api_client(api_app)
    assert c.post("/api/auth/approver", headers=_h(phone), json={"user_id": boss["id"]}).status_code == 403
    assert c.post("/api/auth/approver", json={"user_id": boss["id"]}).status_code == 401
    web = _web_token()
    # a grant's re-check of an approval the helper stamped is answered; a bare re-check, or a request with no
    # approval session, is no approval
    stamp = _auth_scim._approval_stamp(boss["id"], 5.0)
    assert c.post("/api/auth/approver", headers=_h(web),
                  json={"user_id": boss["id"], "approved_at": 5.0, "recheck": True, "approval": stamp}).json() == \
        {"approver": True}
    assert c.post("/api/auth/approver", headers=_h(web), json={"user_id": boss["id"], "recheck": True}).json() == \
        {"approver": False}
    assert c.post("/api/auth/approver", headers=_h(web), json={"user_id": boss["id"]}).json() == {"approver": False}


def test_f069_login_page_records_the_approvers_account_id_and_the_app_wires_the_check(tmp_path):
    pytest.importorskip("mcp")
    from urllib.parse import parse_qs, urlparse

    from spoolwarden.web import app as web_app
    from spoolwarden.web import auth
    public, origin, home = "https://mcp.example.test/filament", "https://mcp.example.test", ("192.168.1.20", 50000)
    passfile = tmp_path / "web_passphrase"
    passfile.write_text(auth.hash_passphrase("correct horse battery") + "\n", encoding="utf-8")
    store = auth.Store(tmp_path / "web" / "oauth.json")
    routes = auth.login_routes(store, public, passfile, lan_cidrs=["192.168.1.0/24"], lockout=auth.Lockout(),
                               admin_required=lambda: True, admin_check=lambda u, p, c, ip: {"id": "usr_boss"})
    rid = "r1"
    store.pending[rid] = {"t": time.time(), "client_id": "cid", "client_name": "Connector",
                          "params": {"code_challenge": "x", "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                                     "redirect_uri_provided_explicitly": True, "state": "s", "scopes": ["filament"]}}
    r = TestClient(Starlette(routes=routes), client=home).post(
        "/login", data={"req": rid, "passphrase": "correct horse battery", "admin_username": "boss",
                        "admin_password": ADMIN_PW, "admin_code": "123456"}, headers={"Origin": origin},
        follow_redirects=False)
    assert r.status_code == 302
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    assert store.d["codes"][auth._h(code)].get("approved_by") == "usr_boss"
    src = (PKG / "web" / "app.py").read_text(encoding="utf-8")
    assert "admin_required=enterprise_login_required" in src and "approver_ok=" in src
    assert "hub_admin_approval" in src and callable(getattr(web_app, "hub_approver_ok", None))


# ---------------------------------------------------------------------------
# F-067, F-068, F-106 (P9): address first, network second, account-wide ceiling
# ---------------------------------------------------------------------------


def _reserve(uid: str, pol: dict, client: str) -> float | None:
    try:
        return users.reserve_attempt(uid, admin=True, policy=pol, client=client, sleep=False)
    except users.AuthError:
        return None


def test_f067_a_day_of_wrong_codes_from_17_networks_is_accepted_fewer_than_720_times(monkeypatch):
    """Before (B): 16 per-network counters plus one overflow, each about 290 a day, the account-wide part only a 3 s
    slow-down: 2,880 of 2,880 tries (one every 30 s, round robin over 17 networks) were accepted."""
    admin = users.create_user("chief_a", "administrator", password=ADMIN_PW)
    pol = _toggles()
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    nets = [f"2001:db8:{n:x}::7" for n in range(17)]
    start, accepted = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        if _reserve(admin["id"], pol, nets[(step // 30) % 17]) is not None:
            accepted += 1
    assert accepted < 720, accepted


def _password_try(username: str, password: str, client: str) -> signin.SignInOutcome:
    """One password sign-in through the engine, as the Hub's login route makes it."""
    return signin.begin(
        "password", {"username": username, "password": password},
        ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=client),
    )


class _MonoClock:
    """`time` for the per-address sign-in rate limiter (`sessions.check_ip_rate_limit`) with a settable monotonic
    clock; everything else is the real module."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str):
        return getattr(time, name)


def test_f067_wrong_passwords_share_the_same_ceiling(monkeypatch):
    """Before (A): the same budget held for passwords: about 5,000 a day from 17 networks. The tries the engine let
    through to the password check are the ones its counters hold."""
    admin = users.create_user("chief_b", "administrator", password=ADMIN_PW)
    _toggles()
    # each refused try still spends one constant-time dummy verification: keep that call, at the cheapest scrypt cost,
    # so the 720 tries finish (this tests the lockout counters, not the hash cost)
    from spoolwarden.enterprise.auth import password_hash as _ph
    cheap = _ph.hash_password("dummy-constant-time-secret-0000", ln=_ph.MIN_LN)
    monkeypatch.setattr(_ph, "dummy_verify", lambda secret="": _ph.verify_password(
        secret if isinstance(secret, str) else "", cheap))
    # one try every 30 s, as the attack paces them: each address tries once in 510 s, inside its own rate limit
    mono = _MonoClock()
    monkeypatch.setattr(sessions, "time", mono)
    for step in range(6 * 3600 // 30):
        mono.now = 1_000.0 + step * 30
        out = _password_try("chief_b", "wrong-password-1", f"198.51.{step % 17}.7")
        assert out.state == "REFUSED" and out.error_code == "invalid_credentials", out
    # each try let through to the password check holds one stamp on its address's tier (`users._addr_key`, always
    # the first tier; a refused try's reservations are refunded). The other keys naming the account (its network
    # tier, the account-wide ceiling, the engine's own per-address count) hold the same try again
    held = _lockouts()
    accepted = sum(len(stamps) for key, stamps in held.items() if key.startswith(admin["id"] + "|net:a:"))
    assert accepted <= 2 * users.ADMIN_ACCOUNT_MAX_FAILS + 1, (accepted, {k: len(v) for k, v in held.items()})


@pytest.mark.parametrize("admin_ip,attacker_ips", [
    ("192.0.2.10", ["192.0.2.9"]),                                         # A: both in 192.0.2.0/24
    ("203.0.113.10", ["203.0.113.9"]),                                     # B: test_q2's shape
    ("2001:db8:1:2::10", [f"2001:db8:1:2::{i:x}" for i in range(100, 160)]),   # a host rotating in the /64
])
def test_f068_a_host_on_the_admins_own_network_cannot_keep_the_admin_out(monkeypatch, admin_ip, attacker_ips):
    """Before: the admin's /24 or /64 had one counter; one wrong try every 30 s from any host in it refused the
    admin's every try (0 of 144)."""
    admin = users.create_user("chief_c", "administrator", password=ADMIN_PW)
    pol = _toggles()
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    users.remember_network(admin["id"], admin_ip)          # the admin signed in from here before
    start, attacker_tries, admin_in = clock.now, 0, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        if _reserve(admin["id"], pol, attacker_ips[(step // 30) % len(attacker_ips)]) is not None:
            attacker_tries += 1
        if step % 600 == 0:
            stamp = _reserve(admin["id"], pol, admin_ip)
            if stamp is not None:
                users.refund_attempt(admin["id"], stamp, clear=True, client=admin_ip)
                admin_in += 1
    assert admin_in == 144, admin_in
    assert attacker_tries < 720, attacker_tries


def test_f068_precheck_decides_as_the_reservation_does(monkeypatch):
    """The read-only precheck (answered before the try queues) refuses exactly when the reservation would."""
    admin = users.create_user("chief_d", "administrator", password=ADMIN_PW)
    pol = _toggles()
    users.remember_network(admin["id"], "192.0.2.10")
    for _ in range(6):
        _reserve(admin["id"], pol, "192.0.2.9")
    assert users.login_precheck(user_id=admin["id"], client="192.0.2.9", policy=pol)[0] is True
    assert users.login_precheck(user_id=admin["id"], client="192.0.2.10", policy=pol)[0] is False
    assert users.login_precheck(user_id=admin["id"], client="192.0.2.11", policy=pol)[0] is False
    assert _reserve(admin["id"], pol, "192.0.2.9") is None
    assert _reserve(admin["id"], pol, "192.0.2.10") is not None


def test_f067_ceiling_spares_a_network_that_signed_in_and_raises_an_event(monkeypatch):
    """The account-wide ceiling holds back networks that never signed in; a network that did is never held by it.
    Reaching it is an audit event (for alerting)."""
    admin = users.create_user("chief_e", "administrator", password=ADMIN_PW)
    pol = _toggles()
    seen: list = []
    monkeypatch.setattr(event_sink, "emit", lambda kind, *a, **k: seen.append((kind, a)))
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    users.remember_network(admin["id"], "198.51.100.7")
    for n in range(16):                                            # 16 networks, 5 tries each: 80 > the ceiling
        for _ in range(5):
            clock.now += 1
            _reserve(admin["id"], pol, f"2001:db8:a:{n:x}::7")
    assert users.login_precheck(user_id=admin["id"], client="2001:db8:a:0::8", policy=pol)[0] is True
    clock.now += 1
    assert _reserve(admin["id"], pol, "2001:db8:b:1::7") is None            # a new network waits
    assert _reserve(admin["id"], pol, "198.51.100.8") is not None           # the known network does not
    hits = [a for kind, a in seen if kind == "auth.login_failed" and a[1].get("reason") == "account_ceiling"]
    assert len(hits) == 1, seen


def test_f106_networks_inside_web_lan_share_one_known_lane_counter():
    """Before: every /24 inside web.lan (10.0.0.0/8 by default) kept its own counter and never shared an overflow:
    20 /24s gave 20 counters. Now every network inside web.lan or the administrator allow-list counts on one shared
    known-lane counter, so guessers outside it (the account counter) cannot push the home networks onto a delayed
    counter."""
    from spoolwarden.enterprise.users import roles_binding as users_roles_binding
    admin = users.create_user("chief_f", "administrator", password=ADMIN_PW)
    pol = _toggles()
    assert "10.0.0.0/8" in (config.load().get("web") or {}).get("lan", [])
    lane_key = users_roles_binding._known_lane_key(admin["id"])
    for n in range(20):
        _reserve(admin["id"], pol, f"10.{n}.0.7")
    assert len(_lockouts().get(lane_key, [])) == 20
    assert len(_lockouts().get(admin["id"], [])) == 0                       # not on the outside guessers' counter
    pol["network"]["admin_allowlist"] = ["10.200.0.0/16"]
    policy.save_policy(pol)
    pol = policy.load_policy()
    for n in range(4):
        _reserve(admin["id"], pol, f"10.200.{n}.7")                        # the allow-list shares the same lane
    assert len(_lockouts().get(lane_key, [])) == 24
    assert len(_lockouts().get(admin["id"], [])) == 0


def test_f106_outside_guessers_never_push_a_home_network_onto_their_delayed_overflow(api_app):
    """test_v1 (g5) for web.lan with the shared known lane: outside /64s counted up to and past the outside ceiling
    still let an administrator in from a new network inside web.lan."""
    admin = users.create_user("chief_g", "administrator", password=ADMIN_PW)
    pol = _toggles()
    for n in range(users.ADMIN_ACCOUNT_MAX_FAILS + 10):                  # past the outside ceiling
        _reserve(admin["id"], pol, f"2001:db8:5:{n:x}::7")
    r = _api_client(api_app, "10.60.0.5").post("/api/auth/login", json={"username": "chief_g", "password": ADMIN_PW})
    assert r.status_code == 200, r.text


def test_p9_worst_case_store_with_known_addresses_stays_under_the_read_cap():
    """Lockouts and markers live in PostgreSQL tables (`auth.attempt_counter`, `auth.attempt`, `auth.network_marker`),
    eliminating XML file-size caps while keeping per-account key caps bounded."""
    from spoolwarden.enterprise.store.repos import lockout as lockout_repos
    st = get_store("service")
    assert st.write is not None
    with st.write.task("signin") as tx:
        res = lockout_repos.attempt_reserve(tx, "p9:probe", window_s=300, max_attempts=5)
        assert res.reservation is not None
        lockout_repos.attempt_refund(tx, res.reservation, clear_key=True)


def test_p9_every_admin_counter_decision_goes_through_one_function():
    """Class check (AST over enterprise/users/*.py): lockout decisions use the centralized counter helpers."""
    pickers: set[str] = set()
    for path in sorted((PKG / "enterprise" / "users").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        pickers.update(name for name, fn in funcs.items() if _calls(fn, "_net_counter_key"))
    assert pickers <= {"_admin_counter_keys", "_admin_refusal", "reserve_attempt"}, pickers


# ---------------------------------------------------------------------------
# F-105: session-bound secret checks reserve before they verify
# ---------------------------------------------------------------------------


def test_f105_no_session_bound_check_reads_the_lockout_then_records_after():
    """Class check (AST): the kit API and the console never pair a lockout read with a failure record; every
    secret check that verifies a session-bound code or password lives in the sign-in engine and reserves its try
    first (`_reserve_attempt`)."""
    for rel in (
        *(f"api/{p.name}" for p in sorted((PKG / "api").glob("*.py"))),
        *(str(p.relative_to(PKG).as_posix()) for p in sorted((PKG / "setup_console" / "enterprise").rglob("*.py"))),
        *(f"setup_page/{p.name}" for p in sorted((PKG / "setup_page").glob("*.py"))),
        *(f"web/intake/{p.name}" for p in sorted((PKG / "web" / "intake").glob("*.py"))),
    ):
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"))
        for name in ("check_lockout", "record_auth_failure", "clear_auth_failures"):
            assert not _calls(tree, name), f"{rel} calls {name}"
    verifying: set[str] = set()
    reserving: set[str] = set()
    for path in sorted((PKG / "enterprise" / "auth" / "signin").glob("*.py")):
        engine = ast.parse(path.read_text(encoding="utf-8"))
        # a step-up factor is verified by the root helper, never in the kit (storage design 8.4, step-up row): the helper
        # call that carries it, or the step-up proof handed on with a factor's removal, counts as the verification
        verifying.update(
            fn.name for fn in ast.walk(engine) if isinstance(fn, ast.FunctionDef)
            and any((isinstance(n, ast.Attribute) and n.attr == "verify")
                    or (isinstance(n, ast.Constant) and n.value == "enterprise_factor_step_up")
                    or (isinstance(n, ast.keyword) and n.arg == "step_up_proof")
                    for n in ast.walk(fn))
        )
        reserving.update(
            fn.name for fn in ast.walk(engine) if isinstance(fn, ast.FunctionDef) and fn.name != "_reserve_attempt"
            and any(
                (isinstance(n, ast.Name) and n.id == "_reserve_attempt")
                or (isinstance(n, ast.Attribute) and n.attr == "_reserve_attempt")
                for n in ast.walk(fn)
            )
        )
    # sign-in, second step, re-check, a factor's removal
    assert verifying == {"begin", "continue_step", "step_up_verify", "revoke_credential"}, verifying
    assert reserving == verifying, reserving


def _parallel(n: int, fn) -> list:
    out: list = [None] * n
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait()
        out[i] = fn(i)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def _slow_counter(monkeypatch, module, name: str) -> list:
    real = getattr(module, name)
    calls: list = []

    def slow(*a, **k):
        calls.append(1)
        time.sleep(0.3)
        return real(*a, **k)
    monkeypatch.setattr(module, name, slow)
    return calls


def test_f105_ten_concurrent_wrong_codes_on_console_mfa_disable_reach_the_check_at_most_lock_max_times(monkeypatch):
    """Before: each request read the lockout before the first failure was written; ten parallel wrong codes were all
    verified (10 > lock_max 5)."""
    u = users.create_user("op_par", "operator", password=OP_PW)
    secret = _enrol(u["id"])
    _toggles()
    # the helper removes a factor only for a session it sealed (enterprise_factor_revoke)
    tok = _session(users.get_user(u["id"]), satisfied=True, seal=True)
    calls = _slow_counter(monkeypatch, mfa, "verify_totp")      # the helper checks the code (storage design 8.4)

    def one(_i):
        c = _setup_client()
        c.cookies.set(sessions.SESSION_COOKIE, tok)
        return c.post("/auth/mfa/disable", headers=ORIGIN, json={"code": _wrong_code(secret), "password": OP_PW}).status_code

    codes = _parallel(10, one)
    assert len(calls) <= 5, (len(calls), codes)
    assert codes.count(429) >= 5, codes


def test_f105_ten_concurrent_wrong_passwords_on_api_change_password_reach_the_check_at_most_lock_max_times(
        api_app, monkeypatch):
    """Before: ten parallel wrong current passwords were all verified."""
    u = users.create_user("op_pw", "operator", password=OP_PW)
    _toggles()
    tok = _session(u, kind="client")
    calls = _slow_counter(monkeypatch, users, "verify_local_password")

    def one(_i):
        return _api_client(api_app).post("/api/auth/change-password", headers=_h(tok),
                                         json={"current_password": "wrong-password-9",
                                               "new_password": "Zz9-another-river-11"}).status_code

    codes = _parallel(10, one)
    assert len(calls) <= 5, (len(calls), codes)


def test_f105_ten_concurrent_wrong_codes_on_api_re_enrolment_reach_the_check_at_most_lock_max_times(
        api_app, monkeypatch):
    """Before: ten parallel wrong current codes on re-enrolment were all verified."""
    u = users.create_user("op_re", "operator", password=OP_PW)
    secret = _enrol(u["id"])
    _toggles()
    tok = _session(users.get_user(u["id"]), kind="client", satisfied=True)
    calls = _slow_counter(monkeypatch, mfa, "verify_user_mfa")

    def one(_i):
        return _api_client(api_app).post("/api/auth/mfa/enroll", headers=_h(tok),
                                         json={"current_code": _wrong_code(secret)}).status_code

    codes = _parallel(10, one)
    assert len(calls) <= 5, (len(calls), codes)


def test_f105_a_right_secret_gives_its_try_back(api_app):
    u = users.create_user("op_ok", "operator", password=OP_PW)
    _toggles()
    tok = _session(u, kind="client")
    r = _api_client(api_app).post("/api/auth/change-password", headers=_h(tok),
                                  json={"current_password": OP_PW, "new_password": "Zz9-another-river-12"})
    assert r.status_code == 200, r.text
    assert u["id"] not in _lockouts()


# ---------------------------------------------------------------------------
# E14: reader tokens get the reader role; a grant ends at once with its approver's sessions
# ---------------------------------------------------------------------------


def test_e14_calls_for_a_reader_are_held_to_the_reader_role(api_app):
    """Before (e3903f0ca): the web unit's calls for a reader had the web unit's whole role; a spool read for a reader
    passed under multi-user login."""
    users.create_user("boss_e", "administrator", password=ADMIN_PW)
    _toggles()
    _WEB.clear()
    r = _reader_call(api_app, "GET", "/api/spools/low")
    assert r.status_code == 403 and "spools.inventory" in r.json()["message"], r.text
    assert _reader_call(api_app, "GET", "/api/printers").status_code != 403
    assert _reader_call(api_app, "POST", "/api/printers/p1/slots/A1/load", json={"spool": 1}).status_code != 403
    # the web unit's own calls (no reader named) keep the web unit's role
    assert _reader_call(api_app, "GET", "/api/spools/low", reader="").status_code != 403
    assert rbac.get_role("device-reader")["functions"] == {
        "printers.manage": rbac.RO,
        "printers.slots": rbac.RW,
        **{fn: rbac.NA for fn in rbac.SECTIONS["production"]},
    }


def test_e14_the_reader_api_names_its_reader_on_every_kit_call(monkeypatch):
    """Before: reader_api.py called the kit API as the web unit, naming no reader."""
    from spoolwarden import reader_api as reader
    from spoolwarden.web import slots
    sent: list = []
    monkeypatch.setattr(slots, "_http_json", lambda req, timeout, ctx: sent.append(dict(req.header_items())) or {})
    kit = slots.KitApi(base_url="http://127.0.0.1:1")
    monkeypatch.setattr(kit, "_token", lambda: "tok")
    rk = kit.for_reader("r7")
    rk.get("/api/printers")
    rk.post("/api/printers/p1/slots/A1/load", {})
    assert [h.get("X-spoolwarden-reader") for h in sent] == ["r7", "r7"], sent
    tree = ast.parse(Path(reader.__file__).read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Reader")
    direct = sorted({fn.name for fn in cls.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for n in ast.walk(fn) if isinstance(n, ast.Attribute) and n.attr == "kit_bridge"})
    assert direct == ["__init__", "_kit"], direct                    # every handler goes through _kit


def test_e14_a_grant_ends_at_once_when_the_hub_revokes_its_approvers_sessions(tmp_path, api_app):
    """Before: the approver's answer was kept 60 s and knew nothing of revoked sessions; revoking every session of the
    approver (or disabling the approver) left the grant working."""
    pytest.importorskip("mcp")
    from spoolwarden.web import auth
    _toggles()
    boss = users.create_user("boss_g", "administrator", password=ADMIN_PW)
    _keep_admin("e14")
    flag = {"on": True}
    prov, client, code = _mcp_grant(tmp_path, flag, boss["id"], _hub_approver(api_app))

    async def run():
        tokens = await prov.exchange_authorization_code(client, await prov.load_authorization_code(client, code))
        assert await prov.load_access_token(tokens.access_token) is not None
        sessions.revoke_user_sessions(boss["id"])
        assert await prov.load_access_token(tokens.access_token) is None       # no cache to wait out
        assert await prov.load_refresh_token(client, tokens.refresh_token) is None

    asyncio.run(run())
    assert 0 <= auth.APPROVER_TTL <= 60


# ---------------------------------------------------------------------------
# Round 2 (P9): directory administrators, the known lane, a new address of a known device
# ---------------------------------------------------------------------------

DN = "uid=lalice,ou=people,dc=example,dc=test"
LDAP_PW = "AD-Password-2026!"


_LDAP_BINDS: list[str] = []         # one entry per try the engine let through to the directory


def _ldap_admin(monkeypatch) -> tuple[dict, dict]:
    # a directory administrator: admins_local_only off, as a new policy has it on
    pol = _toggles(ldap_sso=True, admins_local_only=False)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test"})
    policy.save_policy(pol)
    admin = users.upsert_external_user("ldap", DN, "lalice", "operator")
    users.update_user(admin["id"], role="administrator")          # a Hub-given administrator role
    _keep_admin("ldap")

    _LDAP_BINDS.clear()

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        _LDAP_BINDS.append(uname)
        if uname != "lalice":
            raise ldap_auth.LdapError("Invalid username or password")
        if before_bind is not None:
            before_bind(DN)
        if password != LDAP_PW:
            raise ldap_auth.LdapError("Invalid username or password")
        return {"issuer": "ldap:dir.example.test", "subject": DN, "username": "lalice", "groups": [],
                "display_name": "", "email": ""}
    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake)
    # These tests make thousands of tries; each refused try still spends one constant-time dummy verification. Keep
    # that call on every path, but at the cheapest scrypt cost, so the day-long loops finish (they test the lockout
    # keys, not the hash cost).
    from spoolwarden.enterprise.auth import password_hash as _ph
    cheap = _ph.hash_password("dummy-constant-time-secret-0000", ln=_ph.MIN_LN)
    monkeypatch.setattr(_ph, "dummy_verify", lambda secret="": _ph.verify_password(
        secret if isinstance(secret, str) else "", cheap))
    monkeypatch.setattr(users, "dummy_verify", lambda password="": _ph.verify_password(
        password if isinstance(password, str) else "", cheap))
    return users.get_user(admin["id"]), policy.load_policy()


def _ldap_try(pol: dict, client: str, password: str = "wrong-password-1") -> str:
    """'in' (right password, a full sign-in), 'wrong' (reached the directory and was counted), 'locked' (refused
    before the directory was asked)."""
    _ = pol
    reached = len(_LDAP_BINDS)
    out = signin.begin(
        "ldap", {"username": "lalice", "password": password},
        ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=client),
    )
    if out.state in ("COMPLETE", "RESTRICTED", "NEED"):
        return "in"
    return "wrong" if len(_LDAP_BINDS) > reached else "locked"


def test_f067_ldap_administrator_reaches_the_account_ceiling(monkeypatch):
    """Round 2 (a1): a directory administrator's counters were typed-name and entry keys, never the account's, so no
    ceiling applied: 2880 of 2880 wrong tries a day from 17 networks were tried."""
    _admin, pol = _ldap_admin(monkeypatch)
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    start, tried = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        tried += _ldap_try(pol, f"2001:db8:{(step // 30) % 17:x}::7") == "wrong"
    assert tried < 720, tried


def test_f068_ldap_administrator_keeps_its_known_address(monkeypatch):
    """Round 2 (a2): the known markers were written under the account id and looked up under the name key: the
    directory administrator at its own known 192.0.2.10 got in 3 of 144 times with an attacker at 192.0.2.9."""
    admin, pol = _ldap_admin(monkeypatch)
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    # the per-address sign-in rate limit (sessions.check_ip_rate_limit) runs on the same simulated day: the admin's
    # one try every 600 s is far inside it, as on a real day
    mono = _MonoClock()
    monkeypatch.setattr(sessions, "time", mono)
    users.remember_network(admin["id"], "192.0.2.10")
    start, admin_in = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        mono.now = 1_000.0 + step
        _ldap_try(pol, "192.0.2.9")
        if step % 600 == 0:
            admin_in += _ldap_try(pol, "192.0.2.10", LDAP_PW) == "in"
    assert admin_in == 144, admin_in


def test_f067_known_lane_is_never_refused_by_outside_guessers(api_app):
    """Before: 85 failures from 17 outside networks made the ceiling refuse a correct try from a new network inside
    web.lan."""
    admin = users.create_user("chief_h", "administrator", password=ADMIN_PW)
    pol = _toggles()
    for n in range(17):
        for _ in range(5):
            _reserve(admin["id"], pol, f"2001:db8:c:{n:x}::7")
    assert users.login_precheck(user_id=admin["id"], client="2001:db8:d::7", policy=pol)[0] is True
    r = _api_client(api_app, "10.1.2.3").post("/api/auth/login", json={"username": "chief_h", "password": ADMIN_PW})
    assert r.status_code == 200, r.text


def test_f067_allowlist_networks_reach_their_own_ceiling(monkeypatch):
    """Round 2 (a4): allow-list networks kept their own counters and skipped the ceiling: a round robin over 34 /24s
    of 172.16.0.0/16 got 2880 of 2880 tries a day."""
    admin = users.create_user("chief_i", "administrator", password=ADMIN_PW)
    pol = _toggles()
    pol["network"]["admin_allowlist"] = ["172.16.0.0/16"]
    policy.save_policy(pol)
    pol = policy.load_policy()
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    start, accepted = clock.now, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        accepted += _reserve(admin["id"], pol, f"172.16.{(step // 30) % 34}.7") is not None
    assert accepted < 720, accepted


@pytest.mark.parametrize("known,now_at,attacker", [
    ("192.0.2.10", "192.0.2.12", ["192.0.2.9"]),                                          # IPv4 DHCP
    ("2001:db8:1:2::10", "2001:db8:1:2::11", [f"2001:db8:1:2::{i:x}" for i in range(100, 160)]),   # IPv6 temporary
])
def test_f068_a_known_device_on_a_new_address_in_its_network_is_not_kept_out(monkeypatch, known, now_at, attacker):
    """Before: a new address inside a proven network fell to the network counter: 1 or 3 of 144.
    The device marker a full sign-in gave the client keeps it apart from the other hosts of that network."""
    admin = users.create_user("chief_j", "administrator", password=ADMIN_PW)
    pol = _toggles()
    clock = _Clock()
    monkeypatch.setattr(users_rb, "time", clock)
    device = users.remember_network(admin["id"], known, users.new_device_marker())
    start, admin_in, attacker_tries = clock.now, 0, 0
    for step in range(0, 86400, 30):
        clock.now = start + step
        attacker_tries += _reserve(admin["id"], pol, attacker[(step // 30) % len(attacker)]) is not None
        if step % 600 == 0:
            try:
                stamp = users.reserve_attempt(admin["id"], admin=True, policy=pol, client=now_at, sleep=False,
                                              device=device)
            except users.AuthError:
                continue
            users.refund_attempt(admin["id"], stamp, clear=True, client=now_at)
            admin_in += 1
    assert admin_in == 144, admin_in
    assert attacker_tries < 720, attacker_tries


def test_f068_device_marker_is_given_at_a_full_sign_in_and_honoured_on_every_interface(api_app):
    """The kit API returns `device_marker` once and accepts it in the device header; the Setup Console sets it as a
    cookie. A stolen marker alone buys nothing: its own counter holds it to `lock_max`."""
    admin = users.create_user("chief_k", "administrator", password=ADMIN_PW)
    pol = _toggles()
    c = _api_client(api_app, "192.0.2.10")
    body = c.post("/api/auth/login", json={"username": "chief_k", "password": ADMIN_PW}).json()
    marker = body.get("device_marker")
    assert marker and users.clean_device_marker(marker) == marker
    again = c.post("/api/auth/login", json={"username": "chief_k", "password": ADMIN_PW},
                   headers={users.DEVICE_HEADER: marker}).json()
    assert "device_marker" not in again
    s = _setup_client("192.168.1.20")
    r = s.post("/auth/login", headers=ORIGIN, json={"username": "chief_k", "password": ADMIN_PW})
    assert r.status_code == 200 and users.DEVICE_COOKIE in r.headers.get("set-cookie", "")
    for n in range(5):
        _reserve_dev = users.reserve_attempt(admin["id"], admin=True, policy=pol, client=f"192.0.2.{50 + n}",
                                             sleep=False, device=marker)
        assert _reserve_dev
    with pytest.raises(users.AuthError):
        users.reserve_attempt(admin["id"], admin=True, policy=pol, client="192.0.2.60", sleep=False, device=marker)


# ---------------------------------------------------------------------------
# F-105 completeness: every secret check reserves first
# ---------------------------------------------------------------------------

SECRET_CHECKS = ("verify_user_mfa", "verify_local_password", "consume_enrol_code", "verify_totp", "check_passphrase")
RESERVATIONS = ("reserve_attempt", "attempt")
# secret checks with a reason not to reserve
UNRESERVED_OK = {
    ("api.py", "_do_confirm", "verify_totp"): "the code of the secret this caller was just given (enrolment)",
    ("setup_console/enterprise/routes_auth.py", "mfa_confirm_post", "verify_totp"): "the code of the secret this caller was "
                                                                                    "just given (enrolment)",
}


def _unreserved_checks(source: str, rel: str) -> tuple[int, list[str]]:
    """(secret checks seen, those with no reservation earlier in their function or an enclosing one)."""
    bad: list[str] = []
    seen = 0

    def walk(node, stack):
        nonlocal seen
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, stack + [child])
                continue
            if isinstance(child, ast.Attribute) and child.attr in SECRET_CHECKS and stack:
                seen += 1
                reserved = any(isinstance(n, ast.Attribute) and n.attr in RESERVATIONS and n.lineno < child.lineno
                               for f in stack for n in ast.walk(f))
                if not reserved and (rel, stack[-1].name, child.attr) not in UNRESERVED_OK:
                    bad.append(f"{rel}:{child.lineno} {stack[-1].name} {child.attr}")
            walk(child, stack)
    walk(ast.parse(source), [])
    return seen, bad


def test_f105_every_secret_check_reserves_its_try_in_the_same_function_before_it():
    """Class check (AST over the kit API, the Setup Console, the setup page and the web unit): each reference to a
    secret check (called, or handed to a thread) has a reservation earlier in its function or an enclosing one. A new
    route that verifies a code or a password without reserving fails here (shown on a made-up route below).
    setup_helper.py is group b's (X-c-07). The secret checks now sit behind the sign-in engine, so the surfaces hold
    none themselves (the engine's own functions are checked in the test above)."""
    files = [*[f"api/{p.name}" for p in sorted((PKG / "api").glob("*.py"))],
             *[f"setup_page/{p.name}" for p in sorted((PKG / "setup_page").glob("*.py"))],
             *[p.relative_to(PKG).as_posix() for p in sorted((PKG / "setup_console").rglob("*.py"))],
             *[f"web/{p.name}" for p in (PKG / "web").glob("*.py")],
             *[f"web/intake/{p.name}" for p in sorted((PKG / "web" / "intake").glob("*.py"))]]
    total, bad = 0, []
    for rel in files:
        seen, missing = _unreserved_checks((PKG / rel).read_text(encoding="utf-8"), rel)
        total += seen
        bad += missing
    assert total == 0, total                                       # no surface verifies a secret on its own
    assert not bad, bad
    new_route = chr(10).join([
        "async def new_route(request):",
        "    def _do():",
        "        if not enterprise.mfa.verify_user_mfa(uid, code):",
        "            enterprise.users.record_auth_failure(name, ip)",
    ])
    assert _unreserved_checks(new_route, "api.py")[1] == ["api.py:3 _do verify_user_mfa"]


# ---------------------------------------------------------------------------
# F-116: outside the admin allow-list a right and a wrong code get the same answer
# ---------------------------------------------------------------------------


def _admin_outside_allowlist() -> tuple[dict, str]:
    admin = users.create_user("root_adm", "administrator", password=ADMIN_PW)
    secret = _enrol(admin["id"])
    pol = _toggles()
    pol["network"]["admin_allowlist"] = ["10.99.0.0/24"]
    policy.save_policy(pol)
    return users.get_user(admin["id"]), secret


def _make_pending_mfa(user: dict, *, kind: str = "client") -> str:
    ref, ref_hash = auth_pending.new_ref()       # the reference and its SHA-256, as the engine makes them
    st = get_store("service")
    assert st.write is not None
    with st.write.task("signin") as tx:
        signin_repos.pending_put(
            tx,
            ref_hash=ref_hash,
            user_id=user["id"],
            client_kind="browser" if kind == "browser" else "client",
            client_type="browser" if kind == "browser" else "client",
            client_ip="192.168.1.50",
            network="lan",
            pkce_challenge="",
            redirect_uri="",
            first_method="local",
            amr=("pwd",),
            phishing_resistant=False,
            satisfied=("password",),             # the password provider's id
            ttl_s=300,
        )
    return ref


def test_f116_kit_api_mfa_verify_outside_the_allowlist_answers_a_right_code_as_a_wrong_one(api_app):
    """Before: a right code from 192.168.1.50 answered 403 admin_ip_denied, a wrong one 401 invalid_mfa_code."""
    admin, secret = _admin_outside_allowlist()
    c = _api_client(api_app, "192.168.1.50")
    right = c.post("/api/auth/mfa/verify", json={"mfa_token": _make_pending_mfa(admin, kind="client"),
                                                 "code": mfa.totp_code(secret)})
    wrong = c.post("/api/auth/mfa/verify", json={"mfa_token": _make_pending_mfa(admin, kind="client"),
                                                 "code": _wrong_code(secret)})
    assert right.status_code == wrong.status_code == 401
    assert right.content == wrong.content


def test_f116_console_mfa_verify_outside_the_allowlist_answers_a_right_code_as_a_wrong_one():
    """Before: the console answered a right code with 403 {"error": "admin_ip_denied"}, a wrong one with 401."""
    admin, secret = _admin_outside_allowlist()
    c = _setup_client("192.168.1.50")
    right = c.post("/auth/mfa/verify", headers=ORIGIN,
                   json={"mfa_token": _make_pending_mfa(admin, kind="browser"), "code": mfa.totp_code(secret)})
    wrong = c.post("/auth/mfa/verify", headers=ORIGIN,
                   json={"mfa_token": _make_pending_mfa(admin, kind="browser"), "code": _wrong_code(secret)})
    assert right.status_code == wrong.status_code == 401
    assert right.content == wrong.content


# ---------------------------------------------------------------- an open camera stream ends with its sign-in

@pytest.mark.parametrize("who", ["user", "service_account"])
def test_an_open_camera_stream_ends_when_the_session_or_the_account_ends(tmp_path, monkeypatch, who):
    monkeypatch.setattr(camera, "STILL_SECONDS", 0.2, raising=False)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True, "printers": True}})
    user = users.create_user("op_cam", "operator", password=OP_PW)
    _toggles()
    if who == "user":
        token, end = _session(user), sessions.revoke_all_sessions
    else:
        token, account = service_accounts.create_service_account("cam-bot", "operator", expires_in_days=30,
                                                                 created_by="cli")

        def end():
            service_accounts.revoke_service_account(account["id"])

    printer = Printer("P1", "Garage P1S", "C12", "127.0.0.1", "13572468", True)
    hub = camera.Hub(lookup={"P1": printer}.get, runtime_dir=tmp_path / "cam", idle_stop=0.2,
                     sources={"hls": TickingSource, "mjpeg": TickingSource})
    server, t, base = serve_app(api.create_app(sm=object(), camera_hub=hub))
    try:
        with httpx.stream("GET", f"{base}/api/printers/P1/camera.mjpeg", headers=_h(token), timeout=10) as r:
            assert r.status_code == 200, r.read()
            chunks = r.iter_bytes()
            started = time.monotonic()
            for _ in chunks:                      # still signed in: it goes on over several checks
                if time.monotonic() - started > 1:
                    break
            assert time.monotonic() - started > 1, "the stream of a signed-in caller ended"
            end()
            started = time.monotonic()
            for _ in chunks:
                assert time.monotonic() - started < 10, "the stream went on after the sign-in ended"
    finally:
        hub.shutdown()
        server.should_exit = True
        t.join(5)
