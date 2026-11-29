"""Enterprise review fixes, group g2: the root helper's trust decisions and the setup page guard.

F-002 a session record the service user writes is no proof of a sign-in for the root helper (root seals), plus I5;
F-006 the setup code stops being an administrator credential once an administrator exists (I4), no trusted-computer
tokens under multi-user login, never around a local account's second factor; F-016 Enterprise reads need the code
with multi-user login off; F-048 the admin allow-list covers every write and code-gated read with no user signed
in; F-035 the service user cannot install a TLS key through the helper; F-059(c) the ACME account key is never stored
in clear in the service user's state folder."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from filament_kit import cli, config, event_sink, events, pairing, setup_code, setup_helper, setup_page, trusted
from filament_kit.enterprise import acme_client, certs, policy, scheduler, secrets_store, sessions, users

CODE = "13572468"
HOST = "workshop-hub"
BASE = f"https://{HOST}:8710"
ORIGIN = {"Origin": BASE}
ADMIN_PW = "Tq7-zebra-lantern-91"
DOMAIN = "hub.example.test"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    setup_code.write(CODE)


@pytest.fixture
def emitted(monkeypatch):
    got: list[tuple[str, dict]] = []
    real = event_sink.emit

    def spy(kind, subject, data=None, **kw):
        got.append((kind, dict(data or {})))
        return real(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", spy)
    return got


def _multiuser(**extra) -> None:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **extra})
    policy.save_policy(pol)


def _sealed(username: str, password: str) -> str:
    """A console sign-in as production makes it: the helper checks the password, the kit server makes the session,
    the helper seals it."""
    r = setup_helper.handle({"op": "enterprise_auth_local", "username": username, "password": password,
                             "client": "loopback"})
    assert r.get("ok"), r
    tok, _ = sessions.create_session(users.get_by_username(username), kind="browser", auth_method="local")
    setup_helper.handle({"op": "session_seal", "token": tok})
    return tok


def _page_client(client=("127.0.0.1", 1234)) -> tuple[setup_page.SetupPage, TestClient]:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {HOST})
    return page, TestClient(Starlette(routes=page.routes()), client=client, base_url=BASE)


def _routes(page) -> list[tuple[str, str]]:
    out = []
    for r in page.routes():
        if isinstance(r, Route):
            for m in sorted(r.methods or ()):
                out.append((m, r.path))
    return out


def _fill(path: str) -> str:
    return re.sub(r"\{[^}:]+(:[a-z]+)?\}", lambda m: "1" if m.group(1) in (":int", ":float") else "x", path)


# ---------------------------------------------------------------- F-002 and I5


def test_f002_helper_refuses_session_forged_in_kit_writable_state(tmp_path):
    """Reviewer A's proof (test_poc_a_host.py), now expecting a refusal."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    viewer = users.create_user("vu", "viewer", password="Kx4-orchid-harbor-52")
    _multiuser()
    sessions.create_session(viewer, kind="browser")
    path = sessions._sessions_path()
    assert str(path).startswith(str(tmp_path / "state"))
    sess, pkce, ch = sessions._parse_sessions_xml(path.read_bytes())
    forged = dict(sess[0])
    forged["user_id"] = admin["id"]
    forged["role"] = "administrator"
    forged["token_hash"] = sessions._sha256_hex("fks_forged_by_service_user")
    forged["id"] = "ses_forged"
    path.write_bytes(sessions._render_sessions_xml(sess + [forged], pkce, ch))
    r = setup_helper.handle({"op": "backup_password_remove", "enterprise_session": "fks_forged_by_service_user",
                             "client": "loopback"})
    assert r.get("ok") is False, r
    assert r["status"] == 403 and r.get("field") == "code"      # an unsealed session at most asks for the code


def test_f002_a_session_the_kit_server_made_alone_reaches_no_root_operation():
    """Even a session the kit's own code made, for a real administrator, is not enough: only a sealed one is."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    r = setup_helper.handle({"op": "enterprise_policy_set", "enterprise_session": tok,
                             "toggles": {"activity_audit": True}, "client": "loopback"})
    assert r.get("ok") is False, r
    assert r["status"] == 403 and r.get("field") == "code"


def test_f002_an_account_the_service_user_writes_gets_no_seal():
    """A "local" administrator planted in the kit's own users file (ext_users.xml), with a password hash the
    attacker knows, is not an account root wrote: its password check leaves no grant, its session no seal."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    now = "2026-11-29T00:00:00Z"
    planted = {"id": "usr_planted00000000", "username": "mallory", "role": "administrator", "display_name": "",
               "email": "", "source": "local", "external_id": "", "active": True, "must_change_password": False,
               "password_hash": users._hash_password("Pl4nted-password-77"), "password_changed_at": now,
               "mfa_enabled": False, "mfa_secret_enc": "", "mfa_recovery_hashes": "", "mfa_last_step": 0,
               "created_at": now, "updated_at": now, "last_login_at": "", "fails": [], "password_history": []}
    users._ext_users_path().parent.mkdir(parents=True, exist_ok=True)
    users._ext_users_path().write_bytes(users._render_users_xml([planted]))
    setup_helper.handle({"op": "enterprise_auth_local", "username": "mallory", "password": "Pl4nted-password-77",
                         "client": "loopback"})
    tok, _ = sessions.create_session(planted, kind="browser", auth_method="local")
    setup_helper.handle({"op": "session_seal", "token": tok})
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is False, r


def test_f002_a_sealed_administrator_session_reaches_root_operations():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    assert sessions.sealed_session_user(tok) == users.get_by_username("boss")["id"]
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is True, r
    # one password check seals one session, not a second one
    tok2, _ = sessions.create_session(users.get_by_username("boss"), kind="browser", auth_method="local")
    r2 = setup_helper.handle({"op": "session_seal", "token": tok2})
    assert r2.get("ok") is False and r2["status"] == 403
    # the seal file is the helper's alone
    if hasattr(__import__("os"), "geteuid"):
        assert sessions._seals_path().stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("req", [
    {"op": "backup_password_remove"},
    {"op": "backup_open", "name": "spoolwarden-backup-2026-11-29.zip"},
    {"op": "job", "name": "backup"},
])
def test_i5_backup_operations_need_the_code_even_with_an_administrator_session(req):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._access({**req, "enterprise_session": tok, "client": "loopback"})
    assert e.value.status == 403 and e.value.extra.get("field") == "code"
    assert setup_helper._access({**req, "enterprise_session": tok, "code": CODE, "client": "loopback"}) is None


# ---------------------------------------------------------------- F-006 and I4


@pytest.mark.parametrize("op", ["enterprise_user_op", "enterprise_role_op", "enterprise_policy_set",
                                "enterprise_secret_set", "enterprise_mfa_reset", "backup_open"])
def test_f006_setup_code_alone_is_refused_once_an_administrator_exists(op):
    """Reviewer B's proof (zz_poc_b_code_test.py), now expecting Refused(401) for every operation."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_enabled=True, mfa_require_admins=True)
    assert policy.get_toggles()["setup_code_fallback"] is True     # the policy default did not change
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._access({"op": op, "code": CODE, "client": "10.0.0.9"})
    assert e.value.status == 401


def test_f006_page_get_with_only_the_setup_code_answers_401():
    """Reviewer A's test: multi-user login on, default policy, X-Setup-Code alone."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _, c = _page_client()
    r = c.get("/setup/api/enterprise/users", headers={"X-Setup-Code": CODE})
    assert r.status_code == 401, r.text


def test_f006_break_glass_is_the_root_command_line_and_every_use_is_a_bad_event(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    assert cli._main(["enterprise", "setup-code-fallback", "on", "--yes"]) == 0
    assert ("enterprise.setup_code_fallback", {"state": "on"}) in emitted
    assert setup_helper._access({"op": "enterprise_policy_set", "code": CODE, "client": "10.0.0.9"}) is None
    used = [d for k, d in emitted if k == "auth.setup_code_used"]
    assert used and used[-1]["op"] == "enterprise_policy_set" and used[-1]["ip"] == "10.0.0.9"
    from filament_kit import event_kinds
    assert event_kinds.get("auth.setup_code_used").severity == "bad"
    assert cli._main(["enterprise", "setup-code-fallback", "off"]) == 0
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._access({"op": "enterprise_policy_set", "code": CODE, "client": "10.0.0.9"})
    assert e.value.status == 401


def test_f006_the_command_line_switch_needs_root(monkeypatch):
    monkeypatch.setattr(cli, "_is_root", lambda: False)
    assert cli._main(["enterprise", "setup-code-fallback", "on", "--yes"]) != 0
    assert policy.setup_code_fallback_break_glass() is None


def test_f006_trusted_computer_token_is_refused_under_multiuser_login():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    if not trusted.enabled():
        trusted.set_enabled(True)
    got = trusted.add("bench pc", "10.0.0.9")
    assert got is not None
    _multiuser()
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._access({"op": "check", "code": trusted.PREFIX + got[1], "client": "10.0.0.9"})
    assert e.value.status == 401 and e.value.extra.get("trust_gone") is True


def test_f006_setup_code_never_gets_around_a_local_second_factor(monkeypatch):
    """Ruling 1, limit 2: even with the break-glass switch on, the code alone resets no second factor and sets no
    password of an account that has one."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    users.set_user_mfa(boss["id"], True, "enc:v1:placeholder", [], 0)
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    for req in ({"op": "enterprise_mfa_reset", "user_id": boss["id"]},
                {"op": "enterprise_user_op", "action": "set_password", "user_id": boss["id"]}):
        with pytest.raises(setup_helper.Refused) as e:
            setup_helper._access({**req, "code": CODE, "client": "10.0.0.9"})
        assert e.value.status == 403


# ---------------------------------------------------------------- F-016


def test_f016_every_enterprise_get_route_refuses_anonymous_callers():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    page, c = _page_client()
    gets = [p for m, p in _routes(page) if m == "GET" and p.startswith("/setup/api/enterprise/")]
    assert "/setup/api/enterprise/sessions" in gets and len(gets) >= 8
    for p in gets:
        r = c.get(_fill(p))
        assert r.status_code in (401, 403), (p, r.status_code, r.text[:200])
    assert c.get("/setup/api/enterprise/sessions", headers={"X-Setup-Code": CODE}).status_code == 200


def test_f016_activity_shows_no_signin_events_to_anonymous_callers(monkeypatch):
    monkeypatch.setattr(event_sink, "_sink", events.store())
    events.write("auth.login_failed", {"type": "hub", "id": "bob"}, {"type": "hub"},
                 {"username": "bob", "method": "local", "ip": "10.0.0.7", "reason": "bad_credentials"})
    events.write("settings.changed", {"type": "hub", "id": "general"}, {"type": "hub"}, {"group": "general"})
    _, c = _page_client()
    anon = c.get("/setup/api/activity")
    assert anon.status_code == 200, anon.text
    kinds = [e["kind"] for e in anon.json().get("events", [])]
    assert "settings.changed" in kinds and not any(k.startswith(("auth.", "enterprise.", "cert.")) for k in kinds)
    assert c.get("/setup/api/activity", params={"category": "auth"}).status_code == 403
    unlocked = c.get("/setup/api/activity", headers={"X-Setup-Code": CODE})
    assert "auth.login_failed" in [e["kind"] for e in unlocked.json().get("events", [])]


# ---------------------------------------------------------------- F-048


def test_f048_admin_allowlist_covers_every_write_without_a_user():
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.9.9.0/24"]
    policy.save_policy(pol)
    page, c = _page_client()
    writes = [p for m, p in _routes(page) if m == "POST" and p.startswith("/setup/api/")
              and not p.startswith("/setup/api/auth/")]
    for must in ("/setup/api/flash/provision", "/setup/api/stations/requests/{id}/pair", "/setup/api/overview",
                 "/setup/api/state", "/setup/api/webapp", "/setup/api/label-reader/corrections/send"):
        assert must in writes, must
    for p in writes:
        r = c.post(_fill(p), json={"code": CODE}, headers=ORIGIN)
        assert r.status_code == 403 and r.json().get("error") == "admin_ip_denied", (p, r.status_code, r.text[:200])


# ---------------------------------------------------------------- F-035


def _acme_policy() -> None:
    pol = policy.load_policy()
    pol["toggles"]["acme_enabled"] = True
    pol["acme"]["domains"] = [DOMAIN]
    pol["acme"]["directory_url"] = "https://acme.example.test/directory"
    policy.save_policy(pol)


def _ca():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test ACME CA")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    return key, cert


def _leaf(public_key, names, ca_key, ca_cert) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
            .issuer_name(ca_cert.subject).public_key(public_key)
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=20))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def test_f035_a_mac_from_the_service_readable_key_installs_nothing():
    """The old path: HMAC(master key, cert + key) let any kit process install a certificate and key of its own."""
    _acme_policy()
    kek = secrets_store._load_or_create_kek(create=True)
    ca_key, ca_cert = _ca()
    mine = ec.generate_private_key(ec.SECP256R1())
    cert_pem = _leaf(mine.public_key(), ["evil.example.test"], ca_key, ca_cert)
    key_pem = mine.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode("ascii")
    mac = hmac.new(kek, (cert_pem + "\n" + key_pem).encode("utf-8"), hashlib.sha256).hexdigest()
    before = certs._cert_path().read_bytes()
    r = setup_helper.handle({"op": "cert_upload", "cert": cert_pem, "key": key_pem, "acme_internal_mac": mac,
                             "client": "loopback"})
    assert r.get("ok") is False, r
    assert certs._cert_path().read_bytes() == before


def test_f035_acme_install_takes_only_a_cert_for_roots_pending_key(emitted):
    _acme_policy()
    ca_key, ca_cert = _ca()
    r = setup_helper.handle({"op": "acme_csr"})
    assert r.get("ok") is True, r
    csr = x509.load_pem_x509_csr(r["csr"].encode("ascii"))
    if hasattr(__import__("os"), "geteuid"):
        assert setup_helper._acme_key_path().stat().st_mode & 0o077 == 0
    # a name the policy does not list
    bad = setup_helper.handle({"op": "acme_install", "cert": _leaf(csr.public_key(), ["evil.example.test"], ca_key,
                                                                  ca_cert)})
    assert bad.get("ok") is False and bad["status"] == 403
    # a key that is not root's pending one
    other = ec.generate_private_key(ec.SECP256R1())
    wrong = setup_helper.handle({"op": "acme_install", "cert": _leaf(other.public_key(), [DOMAIN], ca_key, ca_cert)})
    assert wrong.get("ok") is False and wrong["status"] == 400
    good_pem = _leaf(csr.public_key(), [DOMAIN], ca_key, ca_cert)
    ok = setup_helper.handle({"op": "acme_install", "cert": good_pem})
    assert ok.get("ok") is True, ok
    assert DOMAIN in certs.cert_info()["sans"]
    assert any(k == "cert.changed" and d.get("action") == "acme_renewed" for k, d in emitted)
    # single use: the same certificate again finds no pending key
    again = setup_helper.handle({"op": "acme_install", "cert": good_pem})
    assert again.get("ok") is False and again["status"] == 409


def test_f035_scheduled_renewal_never_sends_a_key(monkeypatch):
    _acme_policy()
    sent: list[dict] = []

    def fake_helper(req):
        sent.append(dict(req))
        return {"ok": True, "status": 200, "csr": "CSR-PEM"} if req["op"] == "acme_csr" else {"ok": True}

    monkeypatch.setattr(scheduler, "_ask_helper", fake_helper)
    monkeypatch.setattr(scheduler.certs, "cert_info", lambda: {"days_left": 3})
    seen: dict = {}

    def fake_renew(cfg, ca_pem="", *, install=True, csr_pem=None):
        seen.update(install=install, csr_pem=csr_pem)
        return {"cert_pem": "CERT-PEM", "key_pem": None}

    monkeypatch.setattr(scheduler.acme_client, "renew_if_needed", fake_renew)
    assert scheduler._check_acme_renewal(policy.load_policy()) is True
    assert [r["op"] for r in sent] == ["acme_csr", "acme_install"]
    assert seen == {"install": False, "csr_pem": "CSR-PEM"}
    assert set(sent[1]) == {"op", "cert"} and sent[1]["cert"] == "CERT-PEM"


# ---------------------------------------------------------------- F-059(c)


def test_f059c_account_key_is_never_stored_in_clear_in_the_state_folder(monkeypatch):
    """The kit server cannot write root's secrets.xml, so the fallback is its normal path."""
    secrets_store._load_or_create_kek(create=True)

    def refuse(name, value):
        raise PermissionError(13, "Permission denied", str(users._secrets_path()))

    monkeypatch.setattr(users, "set_secret", refuse)
    key = acme_client.ensure_account_key()
    state_ent = config.paths().state / "enterprise"
    for f in state_ent.iterdir() if state_ent.is_dir() else ():
        if f.is_file():
            assert b"PRIVATE KEY" not in f.read_bytes(), f
    stored = acme_client._encrypted_account_key_path().read_text(encoding="ascii").strip()
    assert stored.startswith(secrets_store.ENC_PREFIX)
    again = acme_client.ensure_account_key()
    pub = serialization.PublicFormat.SubjectPublicKeyInfo
    assert (again.public_key().public_bytes(serialization.Encoding.DER, pub)
            == key.public_key().public_bytes(serialization.Encoding.DER, pub))


def test_f059c_a_clear_account_key_from_before_is_encrypted_and_removed(monkeypatch):
    secrets_store._load_or_create_kek(create=True)
    monkeypatch.setattr(users, "set_secret", lambda n, v: (_ for _ in ()).throw(PermissionError(13, "denied")))
    old = ec.generate_private_key(ec.SECP256R1())
    legacy = acme_client._fallback_account_key_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(old.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    got = acme_client.ensure_account_key()
    assert not legacy.exists()
    assert got.private_numbers().private_value == old.private_numbers().private_value
    assert acme_client._encrypted_account_key_path().read_text(encoding="ascii").startswith(secrets_store.ENC_PREFIX)
