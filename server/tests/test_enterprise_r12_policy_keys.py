"""Policy keys and the one "an active built-in administrator exists" predicate: `step_up.service_accounts_exempt`
through every policy layer, the shipped `sso.mfa_contexts` list, the predicate in the policy checks and the
`enterprise.admin_login_lost` alarm, the live SCIM flag a same-host restore keeps, and the manifest's `context`
attributes for functions whose gate is not a context kind."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import enterprise_seal
import pytest

from spoolwarden import config, event_sink, pairing, helper as setup_helper
from spoolwarden.enterprise import policy, rbac, scim, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import policy as policy_repo
from spoolwarden.enterprise.store.repos import users as users_repo

ADMIN_PW = "Tq7-zebra-lantern-91"
OPS_PW = "Op-long-pass-4421-x"
MFA_CONTEXTS = [
    "https://refeds.org/profile/mfa",
    "http://schemas.microsoft.com/claims/multipleauthn",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorUnregistered",
]
MANIFEST = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "store" / "manifest.xml"


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    try:
        yield tmp_path
    finally:
        helper_client.set_transport(None)


@pytest.fixture
def emitted(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = event_sink.emit

    def _rec(kind, subject, data=None, **kw):
        seen.append((kind, dict(data or {})))
        return real(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", _rec)
    return seen


def _current():
    with get_store("helper").read.helper() as tx:
        return policy_repo.current(tx)


def _all_system_and_enterprise_rw() -> dict:
    return {fn: rbac.RW for fns in rbac.SECTIONS.values() for fn in fns
            if fn.startswith("system.") or fn.startswith("enterprise.")}


def _custom_admin_class_account(username: str = "ops") -> dict:
    """A local account whose only administrator standing is a custom admin-class role (not `administrator`)."""
    rbac.create_role("allsys", "allsys", sections={}, functions=_all_system_and_enterprise_rw())
    assert rbac.is_admin_role("allsys")
    return users.create_user(username, "allsys", password=OPS_PW)


# ---------------------------------------------------------------- step_up.service_accounts_exempt


def test_service_accounts_exempt_defaults_to_true_in_every_layer_without_a_database():
    pol = policy._normalize_policy(None)
    assert pol["step_up"]["service_accounts_exempt"] is True
    xml = policy._render_xml(pol).decode("utf-8")
    assert 'service_accounts_exempt="true"' in xml
    assert policy._parse_xml(xml)["step_up"]["service_accounts_exempt"] is True
    absent = xml.replace(' service_accounts_exempt="true"', "")
    assert "service_accounts_exempt" not in absent
    assert policy._parse_xml(absent)["step_up"]["service_accounts_exempt"] is True        # absent means on
    typed_cols, _ss, _gr, _dr = policy._extract_pg_rows(pol)
    assert typed_cols["step_up_service_accounts_exempt"] is True


def test_service_accounts_exempt_false_is_kept_through_xml_and_the_flat_key():
    pol = policy._normalize_policy({"step_up": {"service_accounts_exempt": False, "directory_exempt": True}})
    # admin_max_age_s: the administrator freshness limit stored in this section since RG-018 (default 0, no limit)
    assert pol["step_up"] == {"directory_exempt": True, "service_accounts_exempt": False, "admin_max_age_s": 0}
    xml = policy._render_xml(pol).decode("utf-8")
    assert 'service_accounts_exempt="false"' in xml
    back = policy._parse_xml(xml)
    assert back["step_up"] == {"directory_exempt": True, "service_accounts_exempt": False, "admin_max_age_s": 0}
    assert policy._extract_pg_rows(back)[0]["step_up_service_accounts_exempt"] is False


def test_service_accounts_exempt_round_trips_through_the_store(env):
    rec = _current()
    assert rec.step_up_service_accounts_exempt is True                                    # installer default
    assert policy.load_policy()["step_up"]["service_accounts_exempt"] is True
    pol = policy.load_policy()
    pol["step_up"]["service_accounts_exempt"] = False
    policy.save_policy(pol)
    rec = _current()
    assert rec.step_up_service_accounts_exempt is False
    assert 'service_accounts_exempt="false"' in rec.document
    assert policy.load_policy()["step_up"]["service_accounts_exempt"] is False
    pol = policy.load_policy()
    pol["step_up"]["service_accounts_exempt"] = True
    policy.save_policy(pol)
    assert _current().step_up_service_accounts_exempt is True


# ---------------------------------------------------------------- sso.mfa_contexts default content


def test_a_fresh_policy_carries_the_four_mfa_contexts_and_a_site_edit_replaces_them(env):
    assert policy._normalize_policy(None)["sso"]["mfa_contexts"] == MFA_CONTEXTS
    rec = _current()
    assert list(rec.sso_mfa_contexts) == MFA_CONTEXTS                                     # installer version
    assert policy.load_policy()["sso"]["mfa_contexts"] == MFA_CONTEXTS
    pol = policy.load_policy()
    pol["sso"]["mfa_contexts"] = ["urn:example:acr:strong"]
    policy.save_policy(pol)
    assert list(_current().sso_mfa_contexts) == ["urn:example:acr:strong"]
    assert policy.load_policy()["sso"]["mfa_contexts"] == ["urn:example:acr:strong"]
    pol["sso"]["mfa_contexts"] = []
    policy.save_policy(pol)
    assert list(_current().sso_mfa_contexts) == []                                        # emptied stays empty
    assert policy.load_policy()["sso"]["mfa_contexts"] == []


def test_the_policy_document_column_defaults_are_the_shipped_values(env, pg_role_conn):
    conn = pg_role_conn("sw_owner")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO policy.document (actor_type, document, document_sha256, toggles_on, browser_idle_s, "
                "browser_abs_s, client_sliding_s, client_abs_s, sso_client_sliding_s, sso_client_abs_s, "
                "max_sessions_per_user, audit_keep_days) "
                "VALUES ('installer', '<x/>', decode(repeat('00', 32), 'hex'), '{}', 1, 1, 1, 1, 1, 1, 1, 400) "
                "RETURNING sso_mfa_contexts, step_up_directory_exempt, step_up_service_accounts_exempt"
            )
            ctxs, dir_exempt, sa_exempt = cur.fetchone()
        assert list(ctxs) == MFA_CONTEXTS and dir_exempt is False and sa_exempt is True
    finally:
        conn.rollback()


# ---------------------------------------------------------------- RC-5: an active built-in administrator exists


def test_rc5_count_active_admins_counts_the_built_in_role_by_default(env):
    _custom_admin_class_account()
    with get_store("helper").read.helper() as tx:
        assert users_repo.count_active_admins(tx, local_only=False) == 0
        assert users_repo.count_active_admins(tx, local_only=False, builtin_only=False) == 1
    users.create_user("boss", "administrator", password=ADMIN_PW)
    with get_store("helper").read.helper() as tx:
        assert users_repo.count_active_admins(tx, local_only=True) == 1


def test_rc5_a_custom_admin_class_role_cannot_turn_multiuser_login_on(env):
    _custom_admin_class_account()
    listed = users.list_users()
    toggles = {"multiuser_login": True, "local_accounts": True, "admins_local_only": False}
    with pytest.raises(policy.PolicyError, match="built-in administrator"):
        policy.validate_policy_change({"toggles": toggles}, listed)
    with pytest.raises(policy.PolicyError, match="built-in administrator"):
        policy.validate_policy_change({"toggles": {"setup_code_fallback": False, "admins_local_only": False}}, listed)
    with pytest.raises(policy.PolicyError, match="built-in administrator"):
        policy.validate_policy_change({"toggles": {"admins_local_only": True, "local_accounts": True}}, listed)
    # the setup code stays an administrator credential: no built-in administrator exists
    assert policy.setup_code_fallback_effective({"setup_code_fallback": True, "admins_local_only": False}, listed)
    assert policy.admin_login_path_exists({"local_accounts": True}, listed) is False

    users.create_user("boss", "administrator", password=ADMIN_PW)
    listed = users.list_users()
    policy.validate_policy_change({"toggles": toggles}, listed)
    assert policy.setup_code_fallback_effective({"setup_code_fallback": True, "admins_local_only": False},
                                                listed) is False
    assert policy.admin_login_path_exists({"local_accounts": True}, listed) is True


def test_rc5_the_predicate_counts_a_local_one_only_under_admins_local_only():
    saml_boss = {"id": "usr_1", "username": "b", "role": "administrator", "active": True, "source": "saml"}
    assert policy.builtin_admin_exists([saml_boss], admins_local_only=False) is True
    assert policy.builtin_admin_exists([saml_boss], admins_local_only=True) is False
    assert policy.builtin_admin_exists([{**saml_boss, "source": "local"}], admins_local_only=True) is True
    assert policy.builtin_admin_exists([{**saml_boss, "active": False, "source": "local"}],
                                       admins_local_only=False) is False
    custom = {**saml_boss, "source": "local", "role": "allsys", "admin_class": True}
    assert policy.builtin_admin_exists([custom], admins_local_only=False) is False


def test_rc5_the_scim_refusal_treats_a_custom_admin_class_role_as_no_administrator(env, emitted):
    """Before: the deactivation went through with the enterprise.admin_login_lost alarm. The last-administrator rule
    refuses it: the custom admin-class account who can sign in does not count."""
    pol = policy.load_policy()
    pol["toggles"].update({"admins_local_only": False, "multiuser_login": True, "local_accounts": True,
                           "saml_sso": True, "setup_code_fallback": False})
    pol["saml"]["idp_entity_id"] = "https://idp.example/metadata"
    policy.save_policy(pol)
    _custom_admin_class_account()                                     # local, can sign in, admin-class only
    adm = users.upsert_external_user("saml", "https://idp.example/metadata|nid-adm", "adm")
    users.update_user(adm["id"], role="administrator")
    patch = {"schemas": [scim.SCIM_PATCH_SCHEMA], "Operations": [{"op": "replace", "value": {"active": False}}]}
    with pytest.raises(scim.ScimError, match="who can sign in"):
        scim.patch_user_from_scim(adm["id"], patch)
    assert users.get_user(adm["id"])["active"] is True
    assert not [k for k, _ in emitted if k == "enterprise.admin_login_lost"]


# ---------------------------------------------------------------- W-11: the live SCIM flag survives a restore


def test_w11_a_same_host_restore_keeps_the_live_scim_managed_flag(env, pg_cluster, pg_db, pg_role_conn, tmp_path):
    from spoolwarden.enterprise.store import restore

    carol = users.create_user("carol", "operator", password=OPS_PW)
    dave = users.create_user("dave", "operator", password=OPS_PW)
    conn = pg_role_conn("sw_owner")
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE identity.app_user SET scim_managed = (id = %s) WHERE id IN (%s, %s)",
                        (carol["id"], carol["id"], dave["id"]))
        conn.commit()
        ci = restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user="sw_owner")
        live_xml = tmp_path / "live.xml"
        assert restore._capture_live_state(ci, live_xml) == "same_host"
        live = restore._read_live_state(live_xml)
        by_id = {u["id"]: u for u in live["users"]}
        assert bool(by_id[carol["id"]]["scim_managed"]) is True
        assert bool(by_id[dave["id"]]["scim_managed"]) is False
        with conn.cursor() as cur:
            # the dump's values: the opposite of the live ones
            cur.execute("UPDATE identity.app_user SET scim_managed = (id = %s) WHERE id IN (%s, %s)",
                        (dave["id"], carol["id"], dave["id"]))
            restore._apply_never_wider(cur, live, allow_wider=False)
            cur.execute("SELECT id, scim_managed FROM identity.app_user WHERE id IN (%s, %s)",
                        (carol["id"], dave["id"]))
            got = dict(cur.fetchall())
        assert got == {carol["id"]: True, dave["id"]: False}
    finally:
        conn.rollback()


# ---------------------------------------------------------------- manifest text


def test_the_manifest_names_no_context_kind_for_functions_gated_by_may_manage_or_the_built_in_role():
    root = ET.parse(MANIFEST).getroot()
    funcs = {(f.get("schema"), f.get("name")): f for f in root.iter("function")}
    for name in ("marker_delete_prefix", "attempt_clear", "account_unlock", "sa_disable"):
        assert ("api", name) in funcs, name
        assert "context" not in funcs[("api", name)].attrib, name
    assert funcs[("api", "config_secret_get")].get("context") == "task:directory"              # others stay
