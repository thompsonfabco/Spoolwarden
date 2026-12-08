"""The admin-login-lost alarm as a state (A1-13, A1-14, A1-15): one "can sign in" rule for every path; the condition
raised by the maintenance pass while multi-user login is on and no built-in administrator can sign in, with its
Checks row, and cleared when one can; an LDAP deactivation the last-administrator rule refuses changes nothing,
writes one refusal event and raises the condition.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

import enterprise_seal
import sw_pg
import pytest

from spoolwarden import audit_read, config, event_sink, events, pairing, helper as setup_helper, status
from spoolwarden.enterprise import ldap_auth, policy, scheduler, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store import health
from spoolwarden.enterprise.store.repos import users as users_repo

ADMIN_PW = "Tq7-zebra-lantern-91"
LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test",
            "base_dn": "dc=example,dc=test"}


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_cluster, pg_db, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    # the maintenance pass opens the owner's connection from database.xml
    sw_pg.write_database_xml(tmp_path / "etc", pg_cluster, pg_db)
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    event_sink.set_sink(event_sink.StoreSink())     # as the root command line (maintain, ldap-sync) sets it
    try:
        yield
    finally:
        helper_client.set_transport(None)
        event_sink.set_sink(None)


def _policy(**toggles) -> None:
    pol = policy.load_policy()
    pol["toggles"].update(toggles)
    pol["ldap"].update(LDAP_CFG)
    policy.save_policy(pol)


def _stored() -> list[dict]:
    return events.read(since=0, limit=events.LIMIT_MAX,
                       audit=audit_read.decide({"role": "administrator"}))["events"]


def _of(kind: str) -> list[dict]:
    return [e for e in _stored() if e["kind"] == kind]


def _row():
    rows = list(status.admin_sign_in_rows())
    assert len(rows) == 1, rows
    return rows[0]


def _set_active_unchecked(user_id: str, active: bool) -> None:
    """The database state a `--disaster` restore can leave: the account changed without the last-administrator
    rule (the restore is exempt from it)."""
    with get_store("helper").write.helper() as tx:
        users_repo.update_user(tx, user_id, active=active, disabled_by="hub" if not active else "")


# ---------------------------------------------------------------- A1-13: one "can sign in" rule

_TOGGLE = {"local": "local_accounts", "ldap": "ldap_sso", "saml": "saml_sso", "oidc": "oidc_sso"}
_ALL_OFF = {"local_accounts": False, "ldap_sso": False, "saml_sso": False, "oidc_sso": False}


@pytest.mark.parametrize("source", ["local", "ldap", "saml", "oidc"])
@pytest.mark.parametrize("multiuser", [False, True])
def test_a1_13_an_admin_can_sign_in_exactly_when_its_source_toggle_is_on(source, multiuser):
    """Before: confirmed, the rule was already this one; `admin_sign_in_lost` (the condition) is new."""
    adm = {"id": "u1", "role": "administrator", "active": True, "source": source}
    on = {**_ALL_OFF, _TOGGLE[source]: True, "multiuser_login": multiuser}
    others_on = {**{k: True for k in _ALL_OFF}, _TOGGLE[source]: False, "multiuser_login": multiuser}
    assert policy.admin_login_path_exists(on, [adm]) is True
    assert policy.admin_login_path_exists(others_on, [adm]) is False          # only its own source's toggle
    assert policy.admin_login_path_exists(on, [{**adm, "active": False}]) is False
    assert policy.admin_login_path_exists(on, [{**adm, "role": "allsys", "admin_class": True}]) is False
    # the condition, and the last-administrator rule, use that one rule
    assert policy.admin_sign_in_lost(on, [adm]) is False
    assert policy.admin_sign_in_lost(others_on, [adm]) is multiuser
    assert policy.leaves_no_admin_who_signs_in(on, [adm], "u1") is True
    assert policy.leaves_no_admin_who_signs_in(others_on, [adm], "u1") is False


@pytest.mark.parametrize("source", ["ldap", "saml", "oidc"])
def test_a1_13_admins_local_only_counts_only_local_admins_with_local_accounts_on(source):
    fed = {"id": "u1", "role": "administrator", "active": True, "source": source}
    local = {"id": "u2", "role": "administrator", "active": True, "source": "local"}
    every_on = {**{k: True for k in _ALL_OFF}, "admins_local_only": True, "multiuser_login": True}
    assert policy.admin_login_path_exists(every_on, [fed]) is False
    assert policy.admin_login_path_exists(every_on, [fed, local]) is True
    assert policy.admin_login_path_exists({**every_on, "local_accounts": False}, [fed, local]) is False
    assert policy.admin_sign_in_lost(every_on, [fed]) is True
    assert policy.admin_sign_in_lost({**every_on, "admins_local_only": False}, [fed]) is False


# ---------------------------------------------------------------- A1-14: the condition is a state

def test_a1_14_maintenance_raises_the_condition_when_none_can_sign_in_and_clears_it():
    """Before: nothing checked the state; a `--disaster` restore that left no administrator who could sign in raised
    no condition and no Checks row."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _policy(multiuser_login=True)
    health.run_maintenance(include_drill=False)
    assert not users.admin_sign_in_condition_raised()
    assert _row().state == status.OK

    _set_active_unchecked(boss["id"], False)                    # as a --disaster restore can leave it
    health.run_maintenance(include_drill=False)
    assert users.admin_sign_in_condition_raised()
    row = _row()
    assert row.state == status.FAIL and row.key == "hub.admin-sign-in"
    assert "No administrator can sign in" in row.text and "enterprise db maintain" in row.fix
    lost = _of("enterprise.admin_login_lost")
    assert len(lost) == 1 and lost[0]["data"].get("reason") == "maintenance"
    failed = [e for e in _of("check.failed") if (e.get("condition") or {}).get("key") == "check:hub.admin-sign-in"]
    assert len(failed) == 1

    health.run_maintenance(include_drill=False)                 # still lost: raised once, alerted once
    assert len(_of("enterprise.admin_login_lost")) == 1

    _set_active_unchecked(boss["id"], True)
    health.run_maintenance(include_drill=False)
    assert not users.admin_sign_in_condition_raised()
    assert _row().state == status.OK
    ok = [e for e in _of("check.ok") if (e.get("condition") or {}).get("key") == "check:hub.admin-sign-in"]
    assert len(ok) == 1


def test_a1_14_with_multi_user_login_off_no_condition_is_raised():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _set_active_unchecked(boss["id"], False)
    assert users.check_admin_sign_in() is False
    assert not users.admin_sign_in_condition_raised()
    assert _of("enterprise.admin_login_lost") == []


def test_a1_14_an_active_admin_whose_source_toggle_is_off_counts_as_none():
    """Before: no state check; with the LDAP administrator gone (a restore, a directory change) only a local one
    was left, with local accounts off, and nothing said so."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _policy(admins_local_only=False, multiuser_login=True, local_accounts=False, setup_code_fallback=False,
            ldap_sso=True)
    lea = users.upsert_external_user("ldap", "uid=lea,dc=example,dc=test", "lea", "viewer")
    users.update_user(lea["id"], role="administrator")
    assert users.check_admin_sign_in() is False

    _set_active_unchecked(lea["id"], False)
    assert users.get_user(boss["id"])["active"] is True          # active, but its sign-in method is off
    assert users.check_admin_sign_in() is True
    assert users.admin_sign_in_condition_raised()
    assert _row().state == status.FAIL


# ---------------------------------------------------------------- A1-15: a refused LDAP deactivation is whole

@pytest.mark.parametrize("directory", ["gone", "disabled"])
def test_a1_15_a_refused_ldap_deactivation_keeps_sessions_and_writes_one_refusal(monkeypatch, directory):
    """Before: the refused deactivation was logged as ldap_sync_disable_failed and the account's sessions were
    revoked anyway (half done); no condition was raised."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _policy(admins_local_only=False, multiuser_login=True, local_accounts=False, setup_code_fallback=False,
            ldap_sso=True)
    lea = users.upsert_external_user("ldap", "uid=lea,dc=example,dc=test", "lea", "viewer")
    users.update_user(lea["id"], role="administrator")
    tok, _ = enterprise_seal.mint_test_session(users.get_user(lea["id"]), kind="client", auth_method="ldap")
    answer = None if directory == "gone" else {"active": False, "groups": []}
    monkeypatch.setattr(ldap_auth, "sync_user_status", lambda name, cfg, bind_pw="", ca_pem="", **kw: answer)

    scheduler.ldap_sync_pass(policy.load_policy())

    after = users.get_user(lea["id"])
    assert after["active"] is True and after["role"] == "administrator"
    assert sessions.validate_session(tok, touch=False) is not None
    changed = [e["data"] for e in _of("enterprise.user_changed") if (e["data"] or {}).get("target") == "lea"
               and str((e["data"] or {}).get("action", "")).startswith("ldap")]
    assert changed == [{"target": "lea", "action": "ldap_disable_refused", "role": "administrator",
                        "reason": "last_admin", "directory": directory}], changed
    assert users.admin_sign_in_condition_raised()
    lost = _of("enterprise.admin_login_lost")
    assert len(lost) == 1 and lost[0]["data"].get("reason") == "ldap_disable_refused"
