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
import sys

import enterprise_seal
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
    getattr(setup_helper, "_REPLY_EVENTS", []).clear()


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
    enterprise_seal.second_step(users.get_by_username(username)["id"])      # I15: and the factor root holds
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
    assert r["status"] == 401           # an unsealed session is no login once the fallback is off (F-084)


def test_f002_a_session_the_kit_server_made_alone_reaches_no_root_operation():
    """Even a session the kit's own code made, for a real administrator, is not enough: only a sealed one is."""
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")
    r = setup_helper.handle({"op": "enterprise_policy_set", "enterprise_session": tok,
                             "toggles": {"activity_audit": True}, "client": "loopback"})
    assert r.get("ok") is False, r
    assert r["status"] == 401           # F-084: nor with the code, once the fallback is off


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
    """Reviewer A's proof: multi-user login on, default policy, X-Setup-Code alone reads Enterprise data (200 on
    2aa3b2c83 for the reads the page answers itself; /enterprise/users then failed later, in the helper)."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _, c = _page_client()
    for path in ("/setup/api/enterprise/sessions", "/setup/api/enterprise/users"):
        r = c.get(path, headers={"X-Setup-Code": CODE})
        assert r.status_code == 401, (path, r.status_code, r.text[:200])


def test_f006_break_glass_is_the_root_command_line_and_every_use_is_a_bad_event(monkeypatch, emitted):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    assert cli._main(["enterprise", "setup-code-fallback", "on", "--yes"]) == 0
    assert ("enterprise.setup_code_fallback", {"state": "on"}) in emitted
    assert setup_helper._access({"op": "enterprise_policy_set", "code": CODE, "client": "10.0.0.9"}) is None
    used = [e["data"] for e in setup_helper._REPLY_EVENTS if e["kind"] == "auth.setup_code_used"]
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
    """The owner's MFA rule, limit 2: even with the break-glass switch on, the code alone resets no second factor and sets no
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
    # settings.changed is a security kind since F-095: hidden from anonymous callers too
    assert "settings.changed" not in kinds and not any(k.startswith(("auth.", "enterprise.", "cert.")) for k in kinds)
    assert c.get("/setup/api/activity", params={"category": "auth"}).status_code == 403
    unlocked = c.get("/setup/api/activity", headers={"X-Setup-Code": CODE})
    assert "auth.login_failed" in [e["kind"] for e in unlocked.json().get("events", [])]


# ---------------------------------------------------------------- F-048


def test_f048_admin_allowlist_covers_every_request_that_brings_the_code():
    """Every route and method: no user, the code in the header, from outside the allow-list."""
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.9.9.0/24"]
    policy.save_policy(pol)
    page, c = _page_client()
    guarded = {r.path for r in page.routes()
               if isinstance(r, Route) and "guard.<locals>" in getattr(r.endpoint, "__qualname__", "")}
    walked = 0
    for m, p in _routes(page):
        if p not in guarded or p.startswith("/setup/api/auth/") or m == "HEAD":
            continue
        kw = {"json": {"code": CODE}} if m != "GET" else {}
        r = c.request(m, _fill(p), headers={**ORIGIN, "X-Setup-Code": CODE}, **kw)
        assert r.status_code == 403 and "admin_ip_denied" in r.text, (m, p, r.status_code, r.text[:200])
        walked += 1
    assert walked > 60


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
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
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
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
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
    # the chain must verify to a CA root trusts (F-111): this test's CA is the configured CA bundle
    users.set_secret("ca_bundle", ca_cert.public_bytes(serialization.Encoding.PEM).decode("ascii"))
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
    assert any(e["kind"] == "cert.changed" and e["data"].get("action") == "acme_renewed" for e in ok.get("events", []))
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


# ---------------------------------------------------------------- second round: demo marker, revocation, feeds


@pytest.mark.skipif(sys.platform == "win32", reason="Windows: the root helper is Linux-only (fcntl file locks)")
def test_a1_a_demo_marker_planted_mid_request_moves_no_trust_read():
    """The marker lives in the service user's state folder; while the helper decides, every trust read stays on
    the real files. The planted seal and users copy in the demo folder are never consulted."""
    import fcntl
    import os
    import threading
    import time
    from filament_kit import demo
    admin = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok, _ = sessions.create_session(admin, kind="browser", auth_method="local")   # kit-made, never sealed
    assert setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})["ok"] is False
    marker = demo.folder() / demo.MARKER
    dseals = demo.folder() / "enterprise" / "session_seals.xml"
    dseals.parent.mkdir(parents=True, exist_ok=True)
    dseals.write_bytes(sessions._render_seals_xml([], [{"token_hash": sessions._sha256_hex(tok),
                                                        "user_id": admin["id"], "expires_at": time.time() + 3600}]))
    (demo.folder() / "enterprise" / "users.xml").write_bytes(
        users._render_users_xml(users._read_users_file(users._users_path())))
    dlock = dseals.with_suffix(".lock")
    dlock.touch()
    f1 = os.open(sessions._sessions_path().with_suffix(".lock"), os.O_RDWR | os.O_CREAT)
    f2 = os.open(dlock, os.O_RDWR)
    fcntl.flock(f1, fcntl.LOCK_EX)
    fcntl.flock(f2, fcntl.LOCK_EX)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=setup_helper.handle(
        {"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})))
    t.start()
    time.sleep(0.5)
    marker.write_bytes(b"<demo/>")
    fcntl.flock(f1, fcntl.LOCK_UN)
    time.sleep(0.5)
    marker.unlink()
    fcntl.flock(f2, fcntl.LOCK_UN)
    t.join(20)
    os.close(f1)
    os.close(f2)
    assert out["r"].get("ok") is False, out["r"]


def test_a5_the_break_glass_switch_ignores_a_demo_marker(monkeypatch):
    from filament_kit import demo
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    policy.set_setup_code_fallback_break_glass(True)
    marker = demo.folder() / demo.MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"<demo/>")
    rc = cli._main(["enterprise", "setup-code-fallback", "off"])
    marker.unlink()
    assert policy.setup_code_fallback_break_glass() is False, rc


def test_a2_seal_ends_with_revoke_all_sessions(monkeypatch):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    path = sessions._sessions_path()
    saved = path.read_bytes()
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    assert cli._main(["enterprise", "revoke-all-sessions", "--yes"]) == 0
    path.write_bytes(saved)              # the service user puts its copy back
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is False, r


def test_a2b_seal_ends_with_a_new_password():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    saved = sessions._sessions_path().read_bytes()
    users.set_password(boss["id"], "Brand-new-passw0rd-88")
    sessions.revoke_user_sessions(boss["id"])
    sessions._sessions_path().write_bytes(saved)
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is False, r


@pytest.mark.parametrize("req", [{"action": "delete"}, {"action": "update", "active": False},
                                 {"action": "set_password", "password": "Another-passw0rd-91"}])
def test_a2c_root_account_revocations_end_the_seals(req):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("chief", "administrator", password="Kx9-quartz-meadow-2026")
    _multiuser()
    tok_boss = _sealed("boss", ADMIN_PW)
    tok_chief = _sealed("chief", "Kx9-quartz-meadow-2026")
    saved = sessions._sessions_path().read_bytes()
    r = setup_helper.handle({"op": "enterprise_user_op", "enterprise_session": tok_chief, "client": "loopback",
                             "username": "boss", **req})
    assert r.get("ok") is True, r
    assert sessions.sealed_session(tok_boss) is None
    sessions._sessions_path().write_bytes(saved)
    assert setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok_boss})["ok"] is False


def test_a2d_sign_out_drops_the_seal_and_only_its_own_token_may():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    other = setup_helper.handle({"op": "session_unseal", "token": tok, "enterprise_session": "fks_someone_else"})
    assert other.get("ok") is False and sessions.sealed_session(tok) is not None
    assert setup_helper.handle({"op": "session_unseal", "token": tok, "enterprise_session": tok}).get("ok") is True
    assert sessions.sealed_session(tok) is None


def test_a2e_own_password_change_keeps_this_session_sealed_and_ends_the_others():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok_a = _sealed("boss", ADMIN_PW)
    tok_b = _sealed("boss", ADMIN_PW)
    sess_a = sessions.validate_session(tok_a, touch=False)
    r = setup_helper.handle({"op": "enterprise_change_password", "enterprise_session": tok_a, "user_id": boss["id"],
                             "current_password": ADMIN_PW, "new_password": "Brand-new-passw0rd-88",
                             "keep_session_id": sess_a["id"]})
    assert r.get("ok") is True, r
    assert setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok_a})["ok"] is True
    assert sessions.sealed_session(tok_b) is None


@pytest.mark.skipif(sys.platform == "win32", reason="Windows: the root helper is Linux-only (root-only file modes and uid)")
def test_seals_lock_is_root_only():
    import os
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _sealed("boss", ADMIN_PW)
    lock = sessions._seals_path().with_suffix(".lock")
    st = lock.stat()
    assert st.st_mode & 0o077 == 0 and st.st_uid == os.geteuid()


def test_a3c_no_get_route_opens_with_the_code_from_outside_the_allowlist():
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.9.9.0/24"]
    policy.save_policy(pol)
    page, c = _page_client()
    leaks = []
    for m, p in _routes(page):
        if m != "GET" or not p.startswith("/setup/api/"):
            continue
        a = c.get(_fill(p))
        b = c.get(_fill(p), headers={"X-Setup-Code": CODE})
        if a.status_code in (401, 403) and b.status_code == 200:
            leaks.append(p)
    assert leaks == [], leaks
    coded = c.get("/setup/api/state", headers={"X-Setup-Code": CODE})
    assert coded.status_code == 403


@pytest.mark.parametrize("req", [{"op": "trust_list"}, {"op": "trust_rename", "id": "x", "name": "y"},
                                 {"op": "key_remove"}, {"op": "passphrase_set"}, {"op": "restore_forget"},
                                 {"op": "trust_enabled", "enabled": True}, {"op": "trust_add", "name": "pc"},
                                 {"op": "check"}])
def test_a4_no_op_takes_the_code_alone_with_the_fallback_off(req):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    assert policy.setup_code_fallback_effective() is False
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._access({**req, "code": CODE, "client": "10.0.0.9"})
    assert e.value.status == 401
    tok = _sealed("boss", ADMIN_PW)       # an administrator's session and the code still do it
    assert setup_helper._access({**req, "code": CODE, "enterprise_session": tok, "client": "10.0.0.9"}) is None


def test_a7_restore_job_needs_the_code_even_with_an_administrator_session():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    with pytest.raises(setup_helper.Refused) as e:
        setup_helper._access({"op": "job", "name": "restore", "enterprise_session": tok, "client": "loopback"})
    assert e.value.extra.get("field") == "code"


def test_i4_setup_code_use_is_an_alert_type_on_by_default():
    from filament_kit import alerts, alerts_api
    assert alerts.type_of("auth.setup_code_used") == "setup_code"
    assert alerts.load()["types"]["setup_code"] is True
    ev = {"id": 1, "at": "2026-11-29T01:00:00Z", "kind": "auth.setup_code_used", "severity": "bad",
          "subject": {"type": "hub", "id": "setup_code", "name": ""}, "actor": {"type": "page", "id": "", "name": ""},
          "data": {"op": "enterprise_policy_set", "ip": "10.0.0.9", "reason": "code_only"}, "condition": None}
    assert alerts.is_alert(ev)
    assert alerts_api.words(ev)[0].startswith("The setup code was used")
    view = alerts_api.alerts_view()
    assert any(t["key"] == "setup_code" and t["on"] for t in view["types"])


def test_a9_events_feed_hides_signin_events_from_anonymous_callers(monkeypatch):
    monkeypatch.setattr(event_sink, "_sink", events.store())
    events.write("auth.login_failed", {"type": "hub", "id": "bob"}, {"type": "hub"},
                 {"username": "bob", "method": "local", "ip": "10.0.0.7", "reason": "bad_credentials"})
    _, c = _page_client()
    for feed in ("/setup/api/events", "/setup/api/activity"):
        r = c.get(feed)
        assert r.status_code == 200, (feed, r.text[:200])
        kinds = [e["kind"] for e in r.json().get("events", [])]
        assert not any(k.startswith(("auth.", "enterprise.", "cert.")) for k in kinds), (feed, kinds)
        unlocked = c.get(feed, headers={"X-Setup-Code": CODE})
        assert "auth.login_failed" in [e["kind"] for e in unlocked.json().get("events", [])], feed


def test_a6_master_key_rotation_keeps_the_acme_account_key(monkeypatch):
    secrets_store._load_or_create_kek(create=True)
    monkeypatch.setattr(users, "set_secret", lambda n, v: (_ for _ in ()).throw(PermissionError(13, "denied")))
    k1 = acme_client.ensure_account_key()
    secrets_store.rotate_master_key({})
    k2 = acme_client.ensure_account_key()
    assert k1.private_numbers().private_value == k2.private_numbers().private_value


def test_a6b_the_command_line_rotation_keeps_the_acme_account_key_for_the_next_renewal(monkeypatch):
    """Rotation as `sudo spoolwarden enterprise rotate-master-key` does it, then the account key a renewal loads."""
    secrets_store._load_or_create_kek(create=True)
    real_set = users.set_secret
    monkeypatch.setattr(users, "set_secret", lambda n, v: (_ for _ in ()).throw(PermissionError(13, "denied")))
    k1 = acme_client.ensure_account_key()
    monkeypatch.setattr(users, "set_secret", real_set)
    users.set_secret("ldap_bind_pw", "bind-secret")
    before = acme_client._encrypted_account_key_path().read_text(encoding="ascii")
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    assert cli._main(["enterprise", "rotate-master-key", "--yes"]) == 0
    assert acme_client._encrypted_account_key_path().read_text(encoding="ascii") != before
    assert users.get_secret("ldap_bind_pw") == "bind-secret"
    k2 = acme_client.ensure_account_key()
    assert k1.private_numbers().private_value == k2.private_numbers().private_value


# ---------------------------------------------------------------- third round: page revocations, events from the helper


def _admin_page(cookie_tok: str) -> TestClient:
    _, c = _page_client()
    c.cookies.set(sessions.SESSION_COOKIE, cookie_tok)
    return c


def test_n1_a_page_revoke_ends_root_access_even_when_the_record_is_written_back():
    """The refuter's N1, through the Hub page's own revoke: the record written back keeps no root access."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("chief", "administrator", password="Kx9-quartz-meadow-2026")
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    tok_chief = _sealed("chief", "Kx9-quartz-meadow-2026")
    path = sessions._sessions_path()
    saved = path.read_bytes()
    sid = sessions.validate_session(tok, touch=False)["id"]
    c = _admin_page(tok_chief)
    r = c.post(f"/setup/api/enterprise/sessions/{sid}/revoke", json={}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    assert sessions.sealed_session(tok) is None and sessions.sealed_session(tok_chief) is not None
    path.write_bytes(saved)
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is False, r


def test_n1b_a_page_revoke_all_ends_root_access_even_when_the_records_are_written_back():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("chief", "administrator", password="Kx9-quartz-meadow-2026")
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    tok_chief = _sealed("chief", "Kx9-quartz-meadow-2026")
    saved = sessions._sessions_path().read_bytes()
    # dropping every seal needs the setup code too (F-113, cycle 2)
    r = _admin_page(tok_chief).post("/setup/api/enterprise/sessions/revoke-all", json={"code": CODE}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    sessions._sessions_path().write_bytes(saved)
    for t in (tok, tok_chief):
        r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": t, "client": "loopback"})
        assert r.get("ok") is False, r


def test_n1c_a_seal_is_bound_to_its_session_record():
    """A record with another session id (a new record for the same token) is not the one the helper sealed."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    path = sessions._sessions_path()
    sess, pkce, ch = sessions._parse_sessions_xml(path.read_bytes())
    for s in sess:
        s["id"] = "ses_rewritten0000"
    path.write_bytes(sessions._render_sessions_xml(sess, pkce, ch))
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is False, r


def test_n1d_dropping_every_seal_takes_no_unsealed_session():
    """Cycle 2 (F-113): an unsealed record (an SSO session, or one the service user wrote) never drops every seal;
    that needs the code with a sealed session, or the root command line. Cycle 1 let it through without the code."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    now = "2026-11-29T00:00:00Z"
    ext = {"id": "usr_sso000000000000", "username": "sso-admin", "role": "administrator", "display_name": "",
           "email": "", "source": "oidc", "external_id": "x", "active": True, "must_change_password": False,
           "password_hash": "", "password_changed_at": now, "mfa_enabled": False, "mfa_secret_enc": "",
           "mfa_recovery_hashes": "", "mfa_last_step": 0, "created_at": now, "updated_at": now,
           "last_login_at": "", "fails": [], "password_history": []}
    users._ext_users_path().parent.mkdir(parents=True, exist_ok=True)
    users._ext_users_path().write_bytes(users._render_users_xml([ext]))
    sso_tok, _ = sessions.create_session(ext, kind="browser", auth_method="oidc")
    tok = _sealed("boss", ADMIN_PW)
    r = setup_helper.handle({"op": "session_seals_drop", "all": True, "enterprise_session": sso_tok})
    assert r.get("ok") is False, r
    r = setup_helper.handle({"op": "session_seals_drop", "all": True, "enterprise_session": sso_tok, "code": CODE})
    assert r.get("ok") is False and r["status"] == 401, r
    assert sessions.sealed_session(tok) is not None
    r = setup_helper.handle({"op": "session_seals_drop", "all": True, "enterprise_session": tok, "code": CODE})
    assert r.get("ok") is True, r
    assert sessions.sealed_session(tok) is None
    anon = setup_helper.handle({"op": "session_seals_drop", "all": True, "code": CODE})
    assert anon.get("ok") is False and anon["status"] == 401      # the code alone, fallback off


def test_n2_code_use_survives_a_read_only_state_folder_in_the_helper(monkeypatch, caplog):
    """The helper unit cannot write the state folder: the event travels in its reply, the kit server stores it (and
    the setup_code alert with it), and the helper's journal holds its own line."""
    import logging
    import stat
    from filament_kit import alerts
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    st = events.store()
    st.write("settings.changed", {"type": "hub", "id": "x"}, {"type": "hub"}, {"group": "general"})
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    root = st.root

    def read_only_helper(req):
        modes = {p: p.stat().st_mode for p in [root, *root.rglob("*")]}
        for p in modes:
            p.chmod(stat.S_IMODE(modes[p]) & ~0o222)
        try:
            return setup_helper.handle(req)
        finally:
            for p, m in sorted(modes.items(), key=lambda kv: len(str(kv[0])), reverse=True):
                p.chmod(stat.S_IMODE(m))

    page = setup_page.SetupPage(helper=read_only_helper, hosts=lambda: {HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE)
    with caplog.at_level(logging.WARNING, logger="filament_kit.setup_helper"):
        r = c.get("/setup/api/enterprise/sessions", headers={"X-Setup-Code": CODE})
    assert r.status_code == 200, r.text
    journal = [rec.getMessage() for rec in caplog.records if rec.name.startswith("filament_kit.setup_helper")]
    assert any("event auth.setup_code_used" in m and "op=check" in m for m in journal), journal
    stored = [e for e in events.store()._events_after(0, (), audit=__import__("filament_kit.audit_read", fromlist=["x"]).decide(None, module_on=False)) if e["kind"] == "auth.setup_code_used"]
    assert stored and stored[-1]["severity"] == "bad"
    assert alerts.is_alert(stored[-1])


def test_n2b_the_helper_reply_carries_its_security_events_and_the_kit_takes_only_those():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    r = setup_helper.handle({"op": "check", "code": CODE, "client": "10.0.0.9"})
    assert r.get("ok") is True
    assert [e["kind"] for e in r.get("events", [])] == ["auth.setup_code_used"]
    assert r["events"][0]["data"]["ip"] == "10.0.0.9"
    # the kit takes security kinds only (F-072: every security event the helper raises comes back this way)
    forged = {"events": [{"kind": "spool.moved", "subject": {"type": "spool", "id": "x"}, "data": {}}]}
    assert setup_helper.store_reply_events(forged) == 0
    assert setup_helper.store_reply_events(r) == 1


# ---------------------------------------------------------------- fourth round: the helper owns each seal's lifetime


def _restore_and_ask(tok, saved):
    sessions._sessions_path().write_bytes(saved)          # the service user writes its copy back
    return setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})


def test_r1_kit_api_sign_out_of_a_console_session_ends_root_access(spoolman_url):
    from filament_kit.api import create_app
    from filament_kit.spoolman import Spoolman
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    saved = sessions._sessions_path().read_bytes()
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    c = TestClient(create_app(sm=sm))
    out = c.post("/api/auth/logout", headers={"Authorization": f"Bearer {tok}"})
    assert sessions.validate_session(tok, touch=False) is None, out.text
    r = _restore_and_ask(tok, saved)
    assert r.get("ok") is False, r


def test_r2_a_restore_clears_every_seal():
    from filament_kit import backup
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    saved = sessions._sessions_path().read_bytes()
    backup._revoke_sessions()
    assert sessions.validate_session(tok, touch=False) is None
    r = _restore_and_ask(tok, saved)
    assert r.get("ok") is False, r


def test_r2b_backups_leave_the_seals_out():
    from pathlib import Path
    from filament_kit import backup
    assert backup._excluded("etc/filament-kit", "enterprise/session_seals.xml")
    assert backup._excluded("etc/filament-kit", "enterprise/session_seals.lock")
    script = (Path(__file__).resolve().parents[2] / "install" / "backup.sh").read_text(encoding="utf-8")
    assert "filament_kit.backup nightly-tar" in script     # the nightly is written with the same exclusion list


def test_r3_the_per_user_session_cap_ends_the_evicted_seal():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["sessions"]["max_sessions_per_user"] = 1
    policy.save_policy(pol)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    saved = sessions._sessions_path().read_bytes()
    sessions.create_session(users.get_by_username("boss"), kind="browser", auth_method="local")
    assert sessions.validate_session(tok, touch=False) is None
    r = _restore_and_ask(tok, saved)
    assert r.get("ok") is False, r


def test_r4_an_idle_expired_record_written_back_gets_no_root_access():
    import time
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    path = sessions._sessions_path()
    sess, pkce, ch = sessions._parse_sessions_xml(path.read_bytes())
    live = [dict(s) for s in sess]
    for s in sess:
        s["idle_expires_at"] = time.time() - 1
    path.write_bytes(sessions._render_sessions_xml(sess, pkce, ch))
    assert sessions.validate_session(tok, touch=False) is None            # idle-expired
    path.write_bytes(sessions._render_sessions_xml(live, pkce, ch))
    r = setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok, "client": "loopback"})
    assert r.get("ok") is False, r


def test_r4b_the_helper_keeps_its_own_idle_time(monkeypatch):
    """Even when nobody reports the idle expiry, a seal unused for the idle time of the policy is refused; each use
    of the helper renews it."""
    import time
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["sessions"]["browser_idle_s"] = 600
    policy.save_policy(pol)
    _multiuser()
    tok = _sealed("boss", ADMIN_PW)
    seal = sessions.sealed_session(tok)
    assert seal["idle_s"] == 600
    t0 = time.time()
    monkeypatch.setattr(sessions.time, "time", lambda: t0 + 500)
    assert setup_helper.handle({"op": "enterprise_get", "enterprise_session": tok})["ok"] is True      # renews
    monkeypatch.setattr(sessions.time, "time", lambda: t0 + 1000)
    assert sessions.sealed_session(tok) is not None                                                   # 500 s idle
    monkeypatch.setattr(sessions.time, "time", lambda: t0 + 1200)
    assert sessions.sealed_session(tok) is None                                                       # 700 s idle


def test_r6_the_journal_line_survives_log_level_error():
    import io
    import logging
    from filament_kit import logging_cfg
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    policy.set_setup_code_fallback_break_glass(True)
    buf = io.StringIO()
    lg = logging.getLogger("filament_kit")
    h = logging.StreamHandler(buf)
    lg.addHandler(h)
    before = lg.level
    try:
        logging_cfg.apply_level("error")
        r = setup_helper.handle({"op": "check", "code": CODE, "client": "10.0.0.9"})
        assert r.get("ok"), r
        assert any(e.get("kind") == "auth.setup_code_used" for e in r.get("events") or ()), r
    finally:
        lg.removeHandler(h)
        lg.setLevel(before)
    assert "event auth.setup_code_used" in buf.getvalue(), buf.getvalue()
