"""Proving tests: Domain module cutover to PostgreSQL, `admins_local_only` (§5.6(b)),
7-key device role guard (D-03), effective audit retention (§6.3), demo refusal (§16.2 Q11),
and F-067 / F-069 / F-070 / F-082 closures."""
from __future__ import annotations

import ast
import hashlib
import inspect
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from spoolwarden import config, demo
from spoolwarden.enterprise import (
    acme_client,
    egress,
    forwarded,
    mfa,
    pending_cap,
    policy,
    rbac,
    root_mfa,
    scheduler,
    secrets_store,
    service_accounts,
    sessions,
    users,
)
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.auth.types import AccountRef
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.types import PublicPolicyRow, UserRow

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "spoolwarden"

WP09_OWNED_MODULES = (
    PKG / "config.py",
    PKG / "demo" / "__init__.py",
    PKG / "enterprise" / "__init__.py",
    PKG / "enterprise" / "acme_client.py",
    PKG / "enterprise" / "egress.py",
    PKG / "enterprise" / "forwarded.py",
    PKG / "enterprise" / "mfa.py",
    PKG / "enterprise" / "pending_cap.py",
    *sorted((PKG / "enterprise" / "policy").rglob("*.py")),
    PKG / "enterprise" / "rbac.py",
    PKG / "enterprise" / "root_mfa.py",
    PKG / "enterprise" / "scheduler.py",
    PKG / "enterprise" / "secrets_store.py",
    PKG / "enterprise" / "service_accounts.py",
    PKG / "enterprise" / "sessions.py",
    *sorted((PKG / "enterprise" / "users").rglob("*.py")),
)

DELETED_XML_FILES = (
    "enterprise.xml",
    "roles.xml",
    "users.xml",
    "ext_users.xml",
    "sessions.xml",
    "session_seals.xml",
    "session_revocations.xml",
    "mfa_state.xml",
    "mfa_enrol_codes.xml",
    "lockouts.xml",
    "secrets.xml",
    "federated_ids.xml",
    "service_accounts.xml",
    "sa_usage.xml",
    "sa_disabled.xml",
    "forwarded_loopback.xml",
    "store.xml",
    "fails.xml",
)

DELETED_SYMBOLS = (
    "_SealsLock",
    "_FileLock",
    "_locked_file",
    "msvcrt",
    "migrate_mfa_markers",
    "migrate_federated_ids",
    "local_mfa_required",
    "_ask_root_helper",
)

PHC_DB_REGEX = re.compile(
    r"^\$scrypt\$ln=[0-9]{2},r=[0-9]{1,2},p=[0-9]{1,2}\$[A-Za-z0-9+/]{16,}\$[A-Za-z0-9+/]{40,}$"
)


def _pol(**over) -> dict:
    p = policy._normalize_policy({})
    for sec, vals in over.items():
        p[sec].update(vals)
    return p


def _enable_enterprise_cfg(monkeypatch, tmp_path, *, enabled: bool = True, keep_days: int = 400) -> None:
    etc = config.paths().etc
    state = tmp_path / "state"
    backups = tmp_path / "backups"
    opt = tmp_path / "opt"
    web = tmp_path / "web"
    for d in (etc, state, backups, opt, web):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        config,
        "paths",
        lambda: config.Paths(etc=etc, state=state, backups=backups, opt=opt, web=web),
    )
    cfg = config._merge(
        config.DEFAULTS,
        {"modules": {"enterprise": enabled}, "events": {"keep_days": keep_days}},
    )
    config.save(cfg)


# ---------------------------------------------------------------------------
# 1. Static / AST hygiene & Invariant 12 / 13 proofs
# ---------------------------------------------------------------------------


def test_wp09_modules_contain_zero_psycopg_imports_and_zero_deleted_xml_or_locks():
    for path in WP09_OWNED_MODULES:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("psycopg"), f"{path}: imports {alias.name}"
                    assert alias.name != "msvcrt", f"{path}: imports msvcrt"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("psycopg"), f"{path}: imports from {mod}"
                assert mod != "msvcrt", f"{path}: imports from msvcrt"
        for xml_name in DELETED_XML_FILES:
            assert xml_name not in text, f"{path} still references deleted XML store {xml_name!r}"
        for sym in DELETED_SYMBOLS:
            assert sym not in text, f"{path} still references deleted symbol {sym!r}"


def test_scheduler_keeps_store_reply_events_for_enterprise_off_path():
    src = (PKG / "enterprise" / "scheduler.py").read_text(encoding="utf-8")
    assert "setup_helper.store_reply_events(reply)" in src


def test_enterprise_package_does_not_eagerly_import_psycopg_when_off():
    env = {**os.environ, "PYTHONPATH": str(ROOT / "server")}
    code = (
        "import sys; import spoolwarden.enterprise; "
        "loaded = [m for m in sys.modules if m == 'psycopg' or m.startswith('psycopg.')]; "
        "assert loaded == [], loaded"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# 2. Demo refusal (§16.2 Q11) & config._audit_module_off
# ---------------------------------------------------------------------------


def test_demo_start_refuses_with_demo_disabled_in_enterprise(monkeypatch, tmp_path):
    _enable_enterprise_cfg(monkeypatch, tmp_path, enabled=True)
    with pytest.raises(demo.DisabledInEnterprise) as exc_info:
        demo.start()
    assert exc_info.value.code == "demo_disabled_in_enterprise"
    assert demo.refusal(exc_info.value)["error"] == "demo_disabled_in_enterprise"


def test_config_audit_module_off_uses_public_policy_and_skips_when_enterprise_off(monkeypatch, tmp_path):
    _enable_enterprise_cfg(monkeypatch, tmp_path, enabled=False)
    called = {"pub": 0, "siem": 0}
    monkeypatch.setattr(
        policy,
        "public_policy",
        lambda **kw: (called.__setitem__("pub", called["pub"] + 1) or PublicPolicyRow(1, frozenset(), False, False)),
    )
    from spoolwarden.enterprise import siem

    monkeypatch.setattr(siem, "notice_module_change", lambda b, a: called.__setitem__("siem", called["siem"] + 1))

    # Enterprise is OFF -> neither public_policy nor siem is touched.
    cfg = config.load()
    config.save(cfg)
    assert called == {"pub": 0, "siem": 0}

    # Enable Enterprise, then save turning Enterprise OFF while siem_forwarding is ON in public_policy.
    cfg["modules"]["enterprise"] = True
    config.save(cfg)
    assert called == {"pub": 0, "siem": 0}

    monkeypatch.setattr(
        policy,
        "public_policy",
        lambda **kw: (
            called.__setitem__("pub", called["pub"] + 1)
            or PublicPolicyRow(2, frozenset({"siem_forwarding"}), False, True)
        ),
    )
    cfg2 = config.load()
    cfg2["modules"]["enterprise"] = False
    # no database.xml: nothing can be forwarding, and nothing may open the store
    config.save(cfg2)
    assert called == {"pub": 0, "siem": 0}

    from spoolwarden.enterprise.store import conninfo
    conninfo.database_xml_path().parent.mkdir(parents=True, exist_ok=True)
    conninfo.database_xml_path().write_text('<enterprise-database version="1"/>\n', encoding="utf-8")
    config.save(cfg)                                  # Enterprise on again
    config.save(cfg2)                                 # and off: the one notice, read through the public policy
    assert called["pub"] == 1
    assert called["siem"] == 1


# ---------------------------------------------------------------------------
# 3. Policy: 7-key device roles (D-03), effective retention (§6.3), all 5 admins_local_only checks (§5.6(b))
# ---------------------------------------------------------------------------


def test_all_seven_device_role_keys_refuse_admin_class_roles():
    assert set(policy.NO_ADMIN_DEVICE_ROLE_KEYS) == {
        "legacy_role",
        "web_role",
        "intake_role",
        "station_role",
        "cli_role",
        "ha_role",
        "reader_role",
    }
    assert tuple(policy.NO_ADMIN_DEVICE_ROLE_KEYS) == tuple(policy.DEVICE_ROLE_KEYS)
    admins = [{"id": "usr_1", "username": "boss", "role": "administrator", "source": "local", "active": True}]
    for key in policy.DEVICE_ROLE_KEYS:
        problem = policy.device_role_problem({**policy.DEFAULTS["devices"], key: "administrator"})
        assert problem is not None and f"devices.{key}" in problem
        with pytest.raises(policy.PolicyError, match=f"devices.{key}"):
            policy.validate_policy_change(_pol(devices={key: "administrator"}), admins)


def test_effective_audit_keep_days_and_siem_retention_validation():
    # Unset siem.retention_days (0) -> falls back to events.keep_days.
    days, notice = policy.effective_audit_keep_days(_pol(siem={"retention_days": 0}), events_keep_days=400)
    assert days == 400 and notice is None

    # Below 365 -> raised to 365 with exact notice.
    days, notice = policy.effective_audit_keep_days(_pol(siem={"retention_days": 0}), events_keep_days=90)
    assert days == 365 and notice == "retention raised to 365 days by the Enterprise module"

    # Smaller of events.keep_days and siem.retention_days when non-zero.
    days, notice = policy.effective_audit_keep_days(_pol(siem={"retention_days": 365}), events_keep_days=500)
    assert days == 365 and notice is None
    days, notice = policy.effective_audit_keep_days(_pol(siem={"retention_days": 600}), events_keep_days=400)
    assert days == 400 and notice is None

    # Cap at 3650.
    days, notice = policy.effective_audit_keep_days(_pol(siem={"retention_days": 5000}), events_keep_days=9999)
    assert days == 3650 and notice is None

    # validate_policy_change refuses 1..364 while Enterprise is enabled.
    admins = [{"id": "usr_1", "username": "boss", "role": "administrator", "source": "local", "active": True}]
    for bad_days in (1, 30, 364, 3651):
        with pytest.raises(policy.PolicyError, match="retention_days"):
            policy.validate_policy_change(_pol(siem={"retention_days": bad_days}), admins)
    policy.validate_policy_change(_pol(siem={"retention_days": 0}), admins)
    policy.validate_policy_change(_pol(siem={"retention_days": 365}), admins)


def test_admins_local_only_all_five_checks():
    local_admin = {"id": "usr_1", "username": "local_boss", "role": "administrator", "source": "local", "active": True}
    saml_admin = {"id": "usr_2", "username": "sso_boss", "role": "administrator", "source": "saml", "active": True}
    saml_viewer = {"id": "usr_3", "username": "sso_user", "role": "viewer", "source": "saml", "active": True}

    # Check 1: refused while active non-local account holds an admin-class role (lists username).
    with pytest.raises(policy.PolicyError, match="sso_boss"):
        policy.validate_policy_change(
            _pol(toggles={"admins_local_only": True, "local_accounts": True}),
            [local_admin, saml_admin],
        )

    # Check 2a: refused without an active local administrator.
    with pytest.raises(policy.PolicyError, match="active local administrator"):
        policy.validate_policy_change(
            _pol(toggles={"admins_local_only": True, "local_accounts": True}),
            [saml_viewer],
        )

    # Check 2b & Check 3: refused when local_accounts is off (with or without multiuser_login).
    with pytest.raises(policy.PolicyError, match="local_accounts"):
        policy.validate_policy_change(
            _pol(toggles={"admins_local_only": True, "local_accounts": False, "multiuser_login": True, "saml_sso": True}),
            [local_admin],
        )

    # Allowed when only local admin holds admin-class role and local_accounts is on.
    policy.validate_policy_change(
        _pol(toggles={"admins_local_only": True, "local_accounts": True, "multiuser_login": True}),
        [local_admin, saml_viewer],
    )

    # Check 4: admin_login_path_exists counts local admins only when admins_local_only is True.
    tg_off = {"admins_local_only": False, "local_accounts": False, "saml_sso": True}
    tg_on = {"admins_local_only": True, "local_accounts": False, "saml_sso": True}
    assert policy.admin_login_path_exists(tg_off, [saml_admin]) is True
    assert policy.admin_login_path_exists(tg_on, [saml_admin]) is False
    assert policy.admin_login_path_exists({**tg_on, "local_accounts": True}, [local_admin]) is True

    # Check 5: user & role guards refuse non-local admin-class assignment and name offending accounts.
    pol_on = _pol(toggles={"admins_local_only": True})
    with pytest.raises(policy.PolicyError, match="sso_boss"):
        policy.check_admins_local_only_user("saml", "administrator", "sso_boss", pol=pol_on)
    policy.check_admins_local_only_user("local", "administrator", "local_boss", pol=pol_on)
    with pytest.raises(policy.PolicyError, match="sso_user"):
        policy.check_admins_local_only_role(
            "viewer",
            {"system.settings": rbac.RW},
            pol=pol_on,
            active_users=[local_admin, saml_viewer],
        )


def test_break_glass_overlay_applied_on_public_policy(monkeypatch):
    from spoolwarden.enterprise.store import break_glass

    monkeypatch.setattr(
        break_glass,
        "overlay_toggles",
        lambda tg: {**tg, "multiuser_login": False},
    )
    fake_read = MagicMock()
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    monkeypatch.setattr(
        policy_repo,
        "public_policy",
        lambda r: PublicPolicyRow(3, frozenset({"multiuser_login", "local_accounts"}), True, True),
    )
    pub = policy.public_policy(read=fake_read)
    assert "multiuser_login" not in pub.toggles_on
    assert "local_accounts" in pub.toggles_on
    assert pub.admins_local_only is True
    assert pub.active_admin_exists is True


# ---------------------------------------------------------------------------
# 4. PHC password format, MFA salted-only recovery, E22(a) server-signed device markers (F-067)
# ---------------------------------------------------------------------------


def test_phc_password_hashing_matches_pg_check_constraint(monkeypatch):
    from spoolwarden.enterprise.users import passwords as users_passwords
    monkeypatch.setattr(users_passwords, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    phc = users._hash_password("correct-horse-battery-99")
    assert PHC_DB_REGEX.match(phc), phc
    assert users._verify_password("correct-horse-battery-99", phc) is True
    assert users._verify_password("wrong-password-1234", phc) is False
    assert users._verify_password("correct-horse-battery-99", "deadbeef cafebabe") is False


def test_mfa_recovery_codes_refuse_legacy_unsalted_hashes():
    plain, hashes = mfa.generate_recovery_codes(3)
    assert all(h.startswith("$s1$") for h in hashes)
    ok, remaining = mfa.verify_and_consume_recovery_code(plain[0], hashes)
    assert ok is True and len(remaining) == 2

    # Legacy unsalted SHA-256 hex digest MUST be refused.
    norm = mfa._normalize_recovery_code(plain[1])
    unsalted = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    assert mfa.verify_recovery_code_hash(plain[1], unsalted) is False
    ok_legacy, rem_legacy = mfa.verify_and_consume_recovery_code(plain[1], [unsalted])
    assert ok_legacy is False and rem_legacy == [unsalted]


def test_f067_e22a_device_markers_are_server_issued_and_bound_to_user(pg_store, monkeypatch, tmp_path):
    _enable_enterprise_cfg(monkeypatch, tmp_path, enabled=True)
    marker = users.remember_network("usr_admin1", "192.0.2.10", "")
    with pg_store["service"].write.task("signin") as tx:
        assert users.device_marker_known(tx, "usr_admin1", marker) is True
        # Cross-user replay refused.
        assert users.device_marker_known(tx, "usr_admin2", marker) is False
        # A fresh marker the server never recorded is unknown.
        assert users.device_marker_known(tx, "usr_admin1", users.issue_device_marker()) is False
        # A tampered marker is unknown.
        tampered = ("A" if marker[0] != "A" else "B") + marker[1:]
        assert users.device_marker_known(tx, "usr_admin1", tampered) is False


# ---------------------------------------------------------------------------
# 5. Sessions: frozen _mint_session (§2.4), §3 SessionDict, F-069, rate buckets
# ---------------------------------------------------------------------------


def test_mint_session_matches_frozen_contract_signature():
    sig = inspect.signature(sessions._mint_session)
    params = list(sig.parameters.keys())
    assert params == [
        "account",
        "kind",
        "client_type",
        "auth_method",
        "amr",
        "aal",
        "phishing_resistant",
        "auth_time",
        "client_ip",
        "user_agent",
        "pending_ref",
        "idp_acr",
        "saml_name_id",
        "saml_session_index",
        "oidc_sid",
        "seal",
    ]


def test_mint_session_local_delegates_to_helper_client(monkeypatch):
    now = datetime.now(timezone.utc)
    seen = {}

    def fake_call(op, fields=None, **kw):
        seen["op"] = op
        seen["fields"] = dict(fields or {})
        return {"ok": True, "token": "fks_local_tok_123", "session_id": "ses_1", "sealed": True}

    monkeypatch.setattr(helper_client, "call", fake_call)
    fake_row = UserRow(
        session_id="ses_1",
        user_id="usr_1",
        username="alice",
        source="local",
        role_id="administrator",
        role_admin_class=True,
        kind="browser",
        client_type="hub",
        auth_method="local",
        amr=("pwd", "otp"),
        aal=2,
        phishing_resistant=False,
        auth_time=now,
        expires_at=now + timedelta(hours=8),
        abs_expires_at=now + timedelta(hours=24),
        has_second_factor=True,
        sealed=True,
        restrictions=(),
        policy_version=1,
    )
    monkeypatch.setattr(sessions, "validate_session", lambda tok, touch=False: sessions.user_row_to_session_dict(fake_row))
    acct = AccountRef(
        id="usr_1",
        username="alice",
        display_name="Alice",
        email="alice@example.com",
        source="local",
        issuer=None,
        subject=None,
        role_id="administrator",
        active=True,
        must_change_password=False,
        admin_class=True,
        credential_types=frozenset({"password", "totp"}),
    )
    tok, sess = sessions._mint_session(
        account=acct,
        kind="browser",
        client_type="hub",
        auth_method="local",
        amr=("pwd", "otp"),
        aal=2,
        phishing_resistant=False,
        auth_time=now,
        client_ip="192.0.2.10",
        user_agent="pytest",
        pending_ref="pend_1",
        seal=True,
    )
    assert seen["op"] == "enterprise_session_create_local"
    assert seen["fields"]["pending_ref"] == "pend_1"
    assert tok == "fks_local_tok_123"
    assert sess["id"] == "ses_1" and sess["aal"] == 2 and sess["sealed"] is True and sess["mfa_satisfied"] is True


def test_f069_sessions_revoked_at_fails_closed_on_store_unavailable(monkeypatch):
    from spoolwarden.enterprise import store

    def _boom(_proc="service"):
        raise StoreUnavailable("db down")

    monkeypatch.setattr(store, "get", _boom)
    assert sessions.sessions_revoked_at("usr_1") > 0.0


def test_rate_limit_in_memory_buckets():
    sessions.clear_rate_limits()
    assert sessions.check_ip_rate_limit("198.51.100.1", "login", 2, 60) == 0
    assert sessions.check_ip_rate_limit("198.51.100.1", "login", 2, 60) == 0
    assert sessions.peek_ip_rate_limit("198.51.100.1", "login", 2, 60) >= 1
    assert sessions.check_ip_rate_limit("198.51.100.1", "login", 2, 60) >= 1
    sessions.clear_rate_limits()
    assert sessions.peek_ip_rate_limit("198.51.100.1", "login", 2, 60) == 0


# ---------------------------------------------------------------------------
# 6. F-070: Scheduler LDAP sync snapshot confirmation & Enterprise-OFF reply events
# ---------------------------------------------------------------------------


def test_f070_ldap_sync_snapshot_confirm_refuses_additional_missing_users(monkeypatch):
    from spoolwarden.enterprise import ldap_auth
    from spoolwarden.enterprise.auth import helper_client

    pol = _pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://dc.example.test", "sync_interval_s": 3600})
    user_list = [
        {"id": f"usr_{i}", "username": f"u{i}", "source": "ldap", "issuer": "ldap:dc.example.test",
         "subject": f"uid=u{i},dc=example,dc=test", "active": True, "role": "viewer"}
        for i in range(4)
    ]
    disabled_calls: list[str] = []
    snapshot_store: dict[str, set[str] | None] = {"ids": None}

    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(secrets_store, "get_config_secret", lambda name, **kw: "")
    monkeypatch.setattr(users, "list_users", lambda **kw: list(user_list))
    monkeypatch.setattr(users, "get_user", lambda uid, **kw: next((u for u in user_list if u["id"] == uid), None))
    monkeypatch.setattr(users, "update_user", lambda uid, **kw: disabled_calls.append(uid))
    monkeypatch.setattr(sessions, "revoke_user_sessions", lambda uid, **kw: 0)
    monkeypatch.setattr(scheduler, "_save_gone_snapshot", lambda ids: snapshot_store.__setitem__("ids", set(ids) if ids else None))
    monkeypatch.setattr(scheduler, "_load_gone_snapshot", lambda: snapshot_store["ids"])

    # Pass 1: 2 of 4 users gone (> 25% share) -> stopped, snapshot saved for {usr_0, usr_1}.
    gone_set = {"u0", "u1"}
    monkeypatch.setattr(
        ldap_auth,
        "sync_user_status",
        lambda uname, *a, **k: None if uname in gone_set else {"active": True, "role": "viewer"},
    )
    res1 = scheduler.ldap_sync_pass(pol, confirm=False)
    assert res1["stopped"] is True and res1["removed"] == 0 and res1["gone_ids"] == ["usr_0", "usr_1"]
    assert disabled_calls == []

    # Pass 2: admin confirms, BUT u2 also disappeared meanwhile -> MUST refuse & stop again!
    gone_set.add("u2")
    res2 = scheduler.ldap_sync_pass(pol, confirm=True)
    assert res2["stopped"] is True and res2["removed"] == 0 and res2["gone_ids"] == ["usr_0", "usr_1", "usr_2"]
    assert disabled_calls == []

    # Pass 3: admin confirms exact current snapshot {usr_0, usr_1, usr_2} -> removes them cleanly.
    res3 = scheduler.ldap_sync_pass(pol, confirm=True)
    assert res3["stopped"] is False and res3["removed"] == 3
    assert sorted(disabled_calls) == ["usr_0", "usr_1", "usr_2"]


# ---------------------------------------------------------------------------
# 7. F-082: egress.HTTPSHandler & egress.build_https_opener
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_host", ["127.0.0.1", "169.254.169.254", "[::1]", "[fe80::1]"])
def test_f082_egress_https_handler_refuses_disallowed_addresses(bad_host, monkeypatch):
    connects: list = []
    monkeypatch.setattr(socket, "create_connection", lambda addr, *a, **k: connects.append(addr))
    opener = egress.build_https_opener(proxy=None)
    with pytest.raises((egress.EgressError, urllib.error.URLError)):
        opener.open(f"https://{bad_host}/secret", timeout=2)
    assert connects == []


def test_f082_egress_https_handler_filters_dns_answers(monkeypatch):
    connects: list = []
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", int(port or 443)))],
    )
    monkeypatch.setattr(socket, "create_connection", lambda addr, *a, **k: connects.append(addr))
    opener = egress.build_https_opener(proxy=None)
    with pytest.raises((egress.EgressError, urllib.error.URLError)):
        opener.open("https://metadata.example.test/latest", timeout=2)
    assert connects == []


# ---------------------------------------------------------------------------
# 8. End-to-end PostgreSQL integration tests (pg_store fixture)
# ---------------------------------------------------------------------------


def test_pending_cap_constants_and_check_cap():
    assert pending_cap.MAX_PENDING_PER_CLIENT == 20
    assert pending_cap.MAX_PENDING_PER_NETWORK == 100
    assert pending_cap.network_of("2001:db8:1:2::99") == "2001:db8:1:2::/64"
    pending_cap.check_cap(19, 99, has_network=True)
    with pytest.raises(pending_cap.Full):
        pending_cap.check_cap(20, 0)
    with pytest.raises(pending_cap.Full):
        pending_cap.check_cap(1, 100, has_network=True)


def test_pg_policy_roles_users_sessions_secrets_forwarded_sa_acme_cutover(pg_store, monkeypatch, tmp_path):
    _ = pg_store
    _enable_enterprise_cfg(monkeypatch, tmp_path, enabled=True)
    from spoolwarden.enterprise.users import passwords as users_passwords
    monkeypatch.setattr(users_passwords, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})

    # 1. Policy append-only round-trip + public_policy()
    policy.save_policy(_pol(toggles={"local_accounts": True, "multiuser_login": False}), actor_type="cli")
    loaded = policy.load_policy()
    assert loaded["toggles"]["local_accounts"] is True
    assert loaded["toggles"]["admins_local_only"] is True       # a new policy keeps administrators local
    pub = policy.public_policy()
    assert pub.version >= 1
    assert "local_accounts" in pub.toggles_on
    assert pub.active_admin_exists is False

    # 2. Custom role CRUD + 7-key device role guard
    role = rbac.create_role("printer_ops", "Printer Ops", {"spools": rbac.RO}, {"printers.slots": rbac.RW})
    assert role["id"] == "printer_ops"
    assert rbac.get_role("printer_ops")["name"] == "Printer Ops"
    assert any(r["id"] == "printer_ops" for r in rbac.list_roles())

    # 3. Users CRUD + PHC password + E22(a) device marker revocation on P7 password change
    admin = users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    assert admin["id"].startswith("usr_")
    assert users.verify_local_password(admin["id"], "Tq7-zebra-lantern-91") is True
    assert users.verify_local_password(admin["id"], "wrong-password-12345") is False
    assert policy.public_policy().active_admin_exists is True

    dev = users.remember_network(admin["id"], "192.0.2.10", users.issue_device_marker())
    assert users.remember_network(admin["id"], "192.0.2.10", dev) == dev
    users.set_password(admin["id"], "Vx9-cobalt-falcon-42")
    assert users.verify_local_password(admin["id"], "Vx9-cobalt-falcon-42") is True
    # The password change deleted the device's row: the old marker is no longer reused.
    assert users.remember_network(admin["id"], "192.0.2.10", dev) != dev

    # 4. Root MFA PostgreSQL round-trip (enrol code, pending TOTP, confirm, verify, clear)
    enrol_code, _exp = root_mfa.issue_enrol_code(admin["id"])
    assert root_mfa.consume_enrol_code(admin["id"], enrol_code) is True
    assert root_mfa.consume_enrol_code(admin["id"], enrol_code) is False
    secret_b32, rec_codes = root_mfa.begin(admin["id"])
    assert root_mfa.confirm(admin["id"], mfa.totp_code(secret_b32)) is True
    assert root_mfa.enrolled(admin["id"]) is True
    assert root_mfa.verify(admin["id"], rec_codes[0]) is True
    assert root_mfa.verify(admin["id"], rec_codes[0]) is False
    root_mfa.clear(admin["id"])
    assert root_mfa.enrolled(admin["id"]) is False

    # 5. Secrets store reads via store.write.task("directory") (Plan Review 2 change 3)
    secrets_store.set_config_secret("ldap_bind_pw", "bind-secret-xyz")
    assert secrets_store.get_config_secret("ldap_bind_pw") == "bind-secret-xyz"
    assert secrets_store.delete_config_secret("ldap_bind_pw") is True
    assert secrets_store.get_config_secret("ldap_bind_pw") is None

    # 6. Service accounts create / list / verify / revoke
    sa_tok, sa_pub = service_accounts.create_service_account("ci-bot", "viewer", owner_id=admin["id"], expires_in_days=30)
    assert sa_tok.startswith("fka_") and sa_pub["id"].startswith("sa_")
    verified = service_accounts.verify_token(sa_tok, client_ip="192.0.2.50")
    assert verified is not None and verified["id"] == sa_pub["id"] and verified["role"] == "viewer"
    assert service_accounts.revoke_service_account(sa_pub["id"]) is True
    assert service_accounts.verify_token(sa_tok, client_ip="192.0.2.50") is None

    # 7. Sessions F-069 revocation note + revoked_at on write handle
    ts = sessions.note_sessions_revoked(admin["id"])
    assert ts > 0.0
    assert sessions.sessions_revoked_at(admin["id"]) >= ts - 1.0

    # 8. Forwarded loopback note via ops.note
    monkeypatch.setattr(forwarded, "_last_note", 0.0)
    forwarded.note("127.0.0.1")
    assert forwarded.last_seen() is not None

    # 9. ACME account key stored encrypted in PG ops.acme_account under task "acme"
    k1 = acme_client.ensure_account_key("https://acme.example.test/dir")
    k2 = acme_client.ensure_account_key("https://acme.example.test/dir")
    assert k1.public_key().public_numbers() == k2.public_key().public_numbers()

    # 10. Cleanup custom role
    rbac.delete_role("printer_ops")
    assert rbac.get_role("printer_ops") is None
