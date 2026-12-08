"""The "an administrator can still sign in" decision counts the setup code only as the effective fallback, which is
off once an administrator exists (I4), never the raw policy toggle that defaults to on (F-045)."""
from __future__ import annotations

import pytest

from spoolwarden import config, event_sink, pairing
from spoolwarden.enterprise import policy, scim, users

ADMIN_PW = "Tq7-zebra-lantern-91"
IDP = "https://idp.example/metadata"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    etc = config.paths().etc
    etc.mkdir(parents=True, exist_ok=True)
    pairing.make_cert("fkhost", [], etc)
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})


@pytest.fixture
def emitted(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = event_sink.emit

    def _rec(kind, subject, data=None, **kw):
        seen.append((kind, dict(data or {})))
        return real(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", _rec)
    return seen


def _local_off_saml_on() -> dict:
    """Multi-user login, local accounts off, SAML on; setup_code_fallback left at its default (on)."""
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "local_accounts": False, "saml_sso": True})
    pol["saml"]["idp_entity_id"] = IDP
    assert pol["toggles"]["setup_code_fallback"] is True
    return pol


def _saml_sign_in(subject: str, username: str) -> dict:
    """A SAML account as its first sign-in provisions it: `api.user_upsert_federated` takes only the issuer the
    policy names (storage design 4.3), so the policy names the IdP first."""
    pol = policy.load_policy()
    if pol["saml"]["idp_entity_id"] != IDP:
        pol["saml"]["idp_entity_id"] = IDP
        policy.save_policy(pol)
    return users.upsert_external_user("saml", f"{IDP}|{subject}", username)


def _sso_admins_allowed() -> None:
    """These tests are about an SSO administrator: admins_local_only off, as a new policy has it on."""
    pol = policy.load_policy()
    pol["toggles"]["admins_local_only"] = False
    policy.save_policy(pol)


def test_scim_deactivating_the_only_sso_admin_is_refused_under_the_default_fallback(emitted):
    """Before: the deactivation went through and raised enterprise.admin_login_lost. The last-administrator rule
    refuses it, nothing changed and no alarm."""
    users.create_user("boss", "administrator", password=ADMIN_PW)       # local admin, cannot sign in: local off
    _sso_admins_allowed()
    adm = _saml_sign_in("nid-adm", "adm")
    users.update_user(adm["id"], role="administrator")
    policy.save_policy(_local_off_saml_on())
    assert policy.setup_code_fallback_effective() is False
    with pytest.raises(scim.ScimError, match="who can sign in"):
        scim.patch_user_from_scim(adm["id"], {"schemas": [scim.SCIM_PATCH_SCHEMA],
                                              "Operations": [{"op": "replace", "value": {"active": False}}]})
    assert users.get_user(adm["id"])["active"] is True
    assert not [k for k, _ in emitted if k == "enterprise.admin_login_lost"]


def test_policy_turning_local_accounts_off_with_only_a_local_admin_is_refused_under_the_default_fallback():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _sso_admins_allowed()           # the policy below has an SSO login path only
    pol = _local_off_saml_on()
    with pytest.raises(policy.PolicyError, match="no active administrator can sign in"):
        policy.validate_policy_change(pol, users.list_users())
    # the root command line's break-glass switch makes the setup code a real way in again
    policy.set_setup_code_fallback_break_glass(True)
    policy.validate_policy_change(pol, users.list_users())


def test_hub_demoting_the_only_sso_admin_is_refused_under_the_default_fallback():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _sso_admins_allowed()
    adm = _saml_sign_in("nid-adm", "adm")
    users.update_user(adm["id"], role="administrator")
    policy.save_policy(_local_off_saml_on())
    with pytest.raises(users.UserError, match="sign in"):
        users.update_user(adm["id"], role="viewer")
    assert users.get_user(adm["id"])["role"] == "administrator"
