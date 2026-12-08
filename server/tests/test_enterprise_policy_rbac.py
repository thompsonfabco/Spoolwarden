from __future__ import annotations

import os
import stat

import pytest

from spoolwarden import config, pairing
from spoolwarden.enterprise import policy, rbac
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import policy as policy_repos
from spoolwarden.enterprise.store.repos import roles as role_repos


@pytest.fixture
def enterprise_env(tmp_path, monkeypatch, pg_store):
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    opt = tmp_path / "opt"
    for d in (etc, state, opt):
        d.mkdir(exist_ok=True)
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
    monkeypatch.setenv("FK_OPT", str(opt))
    pairing.make_cert("fkhost", [], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    return etc, state


def test_default_policy_toggles(enterprise_env):
    expected_toggles = {
        "multiuser_login": False,
        "setup_code_fallback": True,
        "rbac": False,
        "local_accounts": True,
        "ldap_sso": False,
        "saml_sso": False,
        "activity_audit": True,
        "cert_management": True,
        "allow_legacy_device_tokens": False,     # blocked under multi-user login unless allowed
        "mfa_enabled": False,
        "mfa_require_admins": False,
        "mfa_require_all_local": False,
        "require_phishing_resistant_admins": False,
        "require_phishing_resistant_all_local": False,
        "siem_forwarding": False,
        "oidc_sso": False,
        "scim_enabled": False,
        "acme_enabled": False,
        "mtls_enabled": False,
        "admins_local_only": True,       # a toggle (and a policy.document column); on for a new policy
    }
    assert policy.DEFAULTS["toggles"] == expected_toggles
    loaded = policy.load_policy()
    assert loaded["toggles"] == expected_toggles
    assert policy.get_toggles() == expected_toggles


def test_policy_save_load_roundtrip_and_mode(enterprise_env):
    etc, _ = enterprise_env
    desired = {
        "toggles": {
            "multiuser_login": True,
            "setup_code_fallback": False,
            "rbac": True,
            "local_accounts": True,
            "ldap_sso": True,
            "saml_sso": False,
            "activity_audit": False,
            "cert_management": True,
            "allow_legacy_device_tokens": False,
            "mfa_enabled": True,
            "mfa_require_admins": True,
            "mfa_require_all_local": False,
            "require_phishing_resistant_admins": False,
            "require_phishing_resistant_all_local": False,
            "siem_forwarding": True,
            "oidc_sso": True,
            "scim_enabled": True,
            "acme_enabled": True,
            "mtls_enabled": False,
            "admins_local_only": False,
        },
        "sessions": {
            "browser_idle_s": 3600,
            "browser_abs_s": 43200,
            "client_sliding_s": 604800,
            "client_abs_s": 2592000,
            "max_sessions_per_user": 5,
            "sso_client_sliding_s": 3600,
            "sso_client_abs_s": 86400,
            # typed policy.document columns too (storage design, policy.document): the AAL floors for managers
            # and administrators, and the auditor tier's
            "manager_min_aal": 1,
            "admin_min_aal": 1,
            "auditor_min_aal": 1,
            # the root helper's recent-proof window (document only), a non-default value to show it round-trips
            "root_op_max_age_s": 600,
            # the freshness limit of account management (document only), stored since RG-018
            "manage_step_up_max_age_s": 300,
        },
        "password": {
            "min_length": 16,
            "lock_max": 3,
            "lock_window_s": 300,
            "history_count": 3,
            "check_common": False,
            "max_age_days": 90,
            "ip_rate_max": 10,
            "ip_rate_window_s": 120,
        },
        "ldap": {
            "url": "ldaps://ldap.example.com:636",
            "starttls": False,
            "bind_dn": "cn=svc,dc=example,dc=com",
            "base_dn": "ou=users,dc=example,dc=com",
            "user_filter": "(uid={username})",
            "group_attr": "memberOf",
            "group_map": {"cn=admins,dc=example,dc=com": "administrator"},
            "group_rules": [{"group": "cn=ops,dc=example,dc=com", "role": "operator"}],
            "nested_groups": True,
            "sync_interval_s": 3600,
            "default_role": "operator",
            "jit_provision": False,
            "verify_tls": True,
            "id_attribute": "auto",
        },
        "saml": {
            "sp_base_url": "https://hub.example.com",
            "idp_entity_id": "https://idp.example.com/meta",
            "idp_sso_url": "https://idp.example.com/sso",
            "idp_slo_url": "https://idp.example.com/slo",
            "idp_cert_pem": "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----",
            "idp_certs_pem": [
                "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----",
                "-----BEGIN CERTIFICATE-----\nNEXT\n-----END CERTIFICATE-----",
            ],
            "sign_requests": True,
            "role_attr": "roles",
            "group_map": {"hub-viewers": "viewer"},
            "group_rules": [{"group": "hub-ops", "role": "operator"}],
            "default_role": "viewer",
            "jit_provision": True,
        },
        "oidc": {
            "enabled": True,
            "issuer_url": "https://oidc.example.com",
            "client_id": "spoolwarden-hub",
            "redirect_uri": "https://hub.example.com/auth/oidc/callback",
            "scopes": "openid profile email",
            "groups_claim": "roles",
            "group_map": {"admins": "administrator"},
            "group_rules": [{"group": "admins", "role": "administrator"}],
            "default_role": "viewer",
            "jit_provision": True,
            "allow_private_ip": False,
        },
        "siem": {
            "syslog_host": "siem.example.com",
            "syslog_port": 6514,
            "syslog_tls": True,
            "webhook_url": "https://siem.example.com/ingest",
            "format": "cef",
            "retention_days": 365,
            "allow_private_ip": False,
        },
        "acme": {
            "directory_url": "https://acme-staging-v02.api.letsencrypt.org/directory",
            "email": "ops@example.com",
            "domains": ["hub.example.com"],
            "renew_days_before": 15,
            "allow_private_ip": False,
        },
        "network": {
            "trusted_proxies": ["10.0.0.1/32"],
            "admin_allowlist": ["192.168.1.0/24"],
        },
    }

    saved = policy.save_policy(desired)
    loaded = policy.load_policy()
    assert loaded == saved
    assert loaded["toggles"] == desired["toggles"]
    assert loaded["sessions"] == desired["sessions"]
    assert loaded["password"] == desired["password"]
    assert loaded["ldap"] == desired["ldap"]
    assert loaded["saml"] == desired["saml"]
    assert loaded["oidc"] == desired["oidc"]
    assert loaded["siem"] == desired["siem"]
    assert loaded["acme"] == desired["acme"]
    assert loaded["network"] == {**policy.DEFAULTS["network"], **desired["network"]}  # fields it does not set: defaults
    assert policy.get_toggles() == desired["toggles"]

    # Policy is stored in PostgreSQL policy.document, never enterprise.xml
    st = get_store("helper")
    with st.read.helper() as tx:
        doc = policy_repos.current(tx)
    assert doc is not None and doc.version >= 1
    assert not (etc / "enterprise" / "enterprise.xml").exists()


def test_validate_policy_change_anti_lockout_guards():
    active_admin = [{"username": "alice", "role": "administrator", "active": True}]
    inactive_admin = [{"username": "alice", "role": "administrator", "active": False}]
    active_operator = [{"username": "bob", "role": "operator", "active": True}]

    # Enabling multiuser_login with 0 active admins fails
    for users in ([], inactive_admin, active_operator):
        with pytest.raises(policy.PolicyError):
            policy.validate_policy_change({"toggles": {"multiuser_login": True}}, users)

    # Disabling all auth methods while multiuser_login=True fails even with active admin
    with pytest.raises(policy.PolicyError):
        policy.validate_policy_change(
            {
                "toggles": {
                    "multiuser_login": True,
                    "local_accounts": False,
                    "ldap_sso": False,
                    "saml_sso": False,
                }
            },
            active_admin,
        )

    # Disabling setup_code_fallback without >=1 active admin fails
    for users in ([], inactive_admin, active_operator):
        with pytest.raises(policy.PolicyError):
            policy.validate_policy_change({"toggles": {"setup_code_fallback": False}}, users)

    # Valid combinations succeed
    policy.validate_policy_change(
        {
            "toggles": {
                "multiuser_login": True,
                "setup_code_fallback": False,
                "local_accounts": True,
                "ldap_sso": False,
                "saml_sso": False,
            }
        },
        active_admin,
    )
    # local accounts off needs an administrator on an enabled method: the setup code is no way in once one exists
    # (a directory administrator: admins_local_only off, as a new policy has it on)
    policy.validate_policy_change(
        {
            "toggles": {
                "multiuser_login": True,
                "local_accounts": False,
                "ldap_sso": True,
                "saml_sso": False,
                "admins_local_only": False,
            }
        },
        [{"username": "alice", "role": "administrator", "active": True, "source": "ldap"}],
    )


def test_builtin_roles_and_hierarchy(enterprise_env):
    assert (rbac.NA, rbac.RO, rbac.RW) == (0, 1, 2)

    roles = rbac.list_roles()
    assert [r["id"] for r in roles] == ["administrator", "operator", "viewer", "sync"]
    assert all(r["builtin"] is True for r in roles)
    assert rbac.get_role("nonexistent") is None

    # Administrator: RW everywhere
    for fn in rbac.ALL_FUNCTIONS:
        assert rbac.allows("administrator", fn, rbac.RW) is True

    # Operator: RW on spools/printers/presets/analytics/recent, RO on devices/system, NA on enterprise
    assert rbac.allows("operator", "spools.inventory", rbac.RW) is True
    assert rbac.allows("operator", "printers.control", rbac.RW) is True
    assert rbac.allows("operator", "devices.paired", rbac.RO) is True
    assert rbac.allows("operator", "devices.paired", rbac.RW) is False
    assert rbac.allows("operator", "system.settings", rbac.RO) is True
    assert rbac.allows("operator", "system.settings", rbac.RW) is False
    assert rbac.allows("operator", "enterprise.users", rbac.RO) is False
    assert rbac.allows("operator", "enterprise.users", rbac.NA) is True

    # Viewer: RO on spools..devices, NA on system & enterprise
    assert rbac.allows("viewer", "spools.inventory", rbac.RO) is True
    assert rbac.allows("viewer", "spools.inventory", rbac.RW) is False
    assert rbac.allows("viewer", "devices.stations", rbac.RO) is True
    assert rbac.allows("viewer", "system.logs", rbac.RO) is False
    assert rbac.allows("viewer", "enterprise.toggles", rbac.RO) is False

    # Sync: NA everywhere except spools.inventory=RO and presets.sync=RW
    assert rbac.allows("sync", "spools.inventory", rbac.RO) is True
    assert rbac.allows("sync", "spools.inventory", rbac.RW) is False
    assert rbac.allows("sync", "presets.sync", rbac.RW) is True
    assert rbac.allows("sync", "presets.manage", rbac.RO) is False
    assert rbac.allows("sync", "printers.manage", rbac.RO) is False

    # Unknown role / unknown function
    assert rbac.allows("unknown-role", "spools.inventory", rbac.RO) is False
    assert rbac.allows("administrator", "unknown.fn", rbac.NA) is False


def test_custom_role_crud_and_protections(enterprise_env):
    etc, _ = enterprise_env

    created = rbac.create_role(
        "floor_lead",
        "Floor Lead",
        sections={"spools": rbac.RW, "printers": "RO"},
        functions={"printers.control": "RW", "spools.import_export": rbac.NA},
    )
    assert created["id"] == "floor_lead"
    assert created["name"] == "Floor Lead"
    assert created["builtin"] is False
    assert created["sections"]["spools"] == rbac.RW
    assert created["sections"]["printers"] == rbac.RO
    assert created["sections"]["enterprise"] == rbac.NA
    assert created["functions"] == {
        **dict.fromkeys(rbac.SECTIONS["production"], rbac.NA),
        "printers.control": rbac.RW,
        "spools.import_export": rbac.NA,
    }

    # Section master + per-function override precedence
    assert rbac.allows("floor_lead", "spools.inventory", rbac.RW) is True
    assert rbac.allows("floor_lead", "spools.import_export", rbac.RO) is False
    assert rbac.allows("floor_lead", "printers.manage", rbac.RO) is True
    assert rbac.allows("floor_lead", "printers.manage", rbac.RW) is False
    assert rbac.allows("floor_lead", "printers.control", rbac.RW) is True
    assert rbac.allows("floor_lead", "enterprise.users", rbac.RO) is False

    listed_ids = [r["id"] for r in rbac.list_roles()]
    assert listed_ids == ["administrator", "operator", "viewer", "sync", "floor_lead"]
    assert rbac.get_role("floor_lead") == created

    # Roles live in PostgreSQL policy.role, never roles.xml
    st = get_store("helper")
    with st.read.helper() as tx:
        pg_role = role_repos.get_role(tx, "floor_lead")
    assert pg_role is not None and pg_role.name == "Floor Lead"
    assert not (etc / "enterprise" / "roles.xml").exists()

    # Update custom role
    updated = rbac.update_role(
        "floor_lead",
        name="Shift Lead",
        sections={"devices": "RO"},
        functions={"printers.control": "NA"},
    )
    assert updated["name"] == "Shift Lead"
    assert updated["sections"]["devices"] == rbac.RO
    assert updated["sections"]["spools"] == rbac.RW
    assert rbac.allows("floor_lead", "devices.paired", rbac.RO) is True
    assert rbac.allows("floor_lead", "printers.control", rbac.RO) is False

    # Built-in role protections & validation errors
    with pytest.raises(rbac.RoleError):
        rbac.create_role("administrator", "Dup Admin")
    with pytest.raises(rbac.RoleError):
        rbac.create_role("floor_lead", "Duplicate")
    with pytest.raises(rbac.RoleError):
        rbac.create_role("Bad Role!", "Invalid ID")
    with pytest.raises(rbac.RoleError):
        rbac.update_role("operator", name="Hacked")
    with pytest.raises(rbac.RoleError):
        rbac.delete_role("viewer")

    # Cannot delete custom role when in use
    with pytest.raises(rbac.RoleError):
        rbac.delete_role("floor_lead", in_use_roles={"floor_lead"})
    assert rbac.get_role("floor_lead") is not None

    # Delete succeeds once unused
    rbac.delete_role("floor_lead", in_use_roles={"other_role"})
    assert rbac.get_role("floor_lead") is None
    with pytest.raises(rbac.RoleError):
        rbac.delete_role("floor_lead")


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/setup/api/enterprise/toggles", ("enterprise.toggles", rbac.RO)),
        ("POST", "/setup/api/enterprise/policy", ("enterprise.toggles", rbac.RW)),
        ("GET", "/setup/api/enterprise/users/alice", ("enterprise.users", rbac.RO)),
        ("DELETE", "/setup/api/enterprise/roles/floor_lead", ("enterprise.roles", rbac.RW)),
        ("PUT", "/setup/api/enterprise/ldap", ("enterprise.sso", rbac.RW)),
        ("GET", "/setup/api/enterprise/saml/metadata", ("enterprise.sso", rbac.RO)),
        ("POST", "/setup/api/enterprise/certs/upload", ("enterprise.certs", rbac.RW)),
        ("GET", "/setup/api/enterprise/audit", ("enterprise.audit", rbac.RO)),
        ("POST", "/setup/api/modules", ("system.features", rbac.RW)),
        ("GET", "/setup/api/settings", ("system.settings", rbac.RO)),
        ("POST", "/setup/api/backups/create", ("system.backups", rbac.RW)),
        ("GET", "/setup/api/updates", ("system.updates", rbac.RO)),
        ("GET", "/setup/api/logs", ("system.logs", rbac.RO)),
        ("GET", "/setup/api/paired", ("devices.paired", rbac.RO)),
        ("POST", "/setup/api/stations/1", ("devices.stations", rbac.RW)),
        ("GET", "/setup/api/readers", ("devices.readers", rbac.RO)),
        ("POST", "/setup/api/flash", ("devices.flash", rbac.RW)),
        ("GET", "/api/spools?limit=10", ("spools.inventory", rbac.RO)),
        ("POST", "/api/spools/1/label", ("spools.labels", rbac.RW)),
        ("POST", "/api/spools/import", ("spools.import_export", rbac.RW)),
        ("GET", "/api/storage", ("spools.storage", rbac.RO)),
        ("GET", "/api/printers", ("printers.manage", rbac.RO)),
        ("GET", "/api/printers/1/camera", ("printers.camera", rbac.RO)),
        ("PUT", "/api/printers/1/slots", ("printers.slots", rbac.RW)),
        ("POST", "/api/printers/1/pause", ("printers.control", rbac.RW)),
        ("GET", "/api/presets", ("presets.manage", rbac.RO)),
        ("POST", "/api/presets/sync", ("presets.sync", rbac.RW)),
        ("GET", "/api/analytics", ("analytics.view", rbac.RO)),
        ("POST", "/api/analytics/undo", ("analytics.undo", rbac.RW)),
        ("GET", "/api/recent", ("recent.intake", rbac.RO)),
        ("POST", "/intake/api/scan", ("recent.intake", rbac.RW)),
        ("POST", "/intake/api/corrections", ("recent.corrections", rbac.RW)),
        ("GET", "/health", None),
        ("GET", "/api/nonexistent", None),
    ],
)
def test_route_permission_mappings(method, path, expected):
    assert rbac.route_permission(method, path) == expected


def test_rbac_is_subset_of(enterprise_env):
    assert rbac.is_subset_of("viewer", "operator") is True
    assert rbac.is_subset_of("operator", "operator") is True
    assert rbac.is_subset_of("administrator", "operator") is False
    assert rbac.is_subset_of("operator", "administrator") is True
    assert rbac.is_subset_of("sync", "operator") is True
    assert rbac.is_subset_of("operator", "sync") is False

    # Dict of effective permissions
    assert rbac.is_subset_of({"spools.inventory": rbac.RO}, "viewer") is True
    assert rbac.is_subset_of({"spools.inventory": rbac.RW}, "viewer") is False
    assert rbac.is_subset_of({"enterprise.users": rbac.RO}, "operator") is False

    # Unknown / invalid inputs fail closed
    assert rbac.is_subset_of("nonexistent", "administrator") is False
    assert rbac.is_subset_of("viewer", "nonexistent") is False
    assert rbac.is_subset_of(["not-a-dict"], "administrator") is False  # type: ignore[arg-type]


def test_users_create_and_roles_upsert_reject_privilege_escalation(enterprise_env):
    import asyncio
    from types import SimpleNamespace

    from spoolwarden.setup_console import enterprise as enterprise_tab
    from spoolwarden.setup_page import Refused

    class _FakePage:
        def guard(self, fn, write=False):
            return fn

    route_map = {(method, path): fn for path, fn, method in enterprise_tab.routes(_FakePage())}
    users_create = route_map[("POST", "/enterprise/users")]
    roles_upsert = route_map[("POST", "/enterprise/roles")]

    operator_req = SimpleNamespace(state=SimpleNamespace(enterprise_user={"username": "op", "role": "operator"}))

    with pytest.raises(Refused) as exc_user:
        asyncio.run(users_create(operator_req, {"username": "escalated", "role": "administrator"}))
    assert exc_user.value.status == 403

    with pytest.raises(Refused) as exc_role:
        asyncio.run(
            roles_upsert(
                operator_req,
                {
                    "id": "super_op",
                    "name": "Super Op",
                    "sections": {"enterprise": "RW"},
                },
            )
        )
    assert exc_role.value.status == 403


def test_api_rbac_denied_fail_closed(enterprise_env):
    from spoolwarden.api import middleware as api

    pol = policy.load_policy()
    pol["toggles"]["rbac"] = True
    policy.save_policy(pol)

    operator = {"username": "op", "role": "operator"}
    admin = {"username": "admin", "role": "administrator"}

    # Auth endpoints are always exempt
    assert api._rbac_denied(operator, "POST", "/api/auth/login") is None

    # Mapped route allowed vs denied
    assert api._rbac_denied(operator, "GET", "/api/spools") is None
    assert api._rbac_denied(operator, "POST", "/setup/api/enterprise/users") == "enterprise.users"
    assert api._rbac_denied(admin, "POST", "/setup/api/enterprise/users") is None

    # Unmapped route fails closed
    assert api._rbac_denied(admin, "GET", "/api/unmapped/nonexistent") == "unmapped"


def test_api_legacy_device_tokens_disabled(enterprise_env, monkeypatch):
    from spoolwarden import config, modules
    from spoolwarden.api import middleware as api

    monkeypatch.setattr(config, "load", lambda: {})
    monkeypatch.setattr(modules, "enabled", lambda _cfg: {"enterprise"})

    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    pol["toggles"]["allow_legacy_device_tokens"] = False
    policy.save_policy(pol)
    assert api._legacy_device_tokens_disabled() is True

    pol["toggles"]["allow_legacy_device_tokens"] = True
    policy.save_policy(pol)
    assert api._legacy_device_tokens_disabled() is False

    pol["toggles"]["multiuser_login"] = False
    pol["toggles"]["allow_legacy_device_tokens"] = False
    policy.save_policy(pol)
    assert api._legacy_device_tokens_disabled() is False
