"""D541: a restore without the sealed secrets switches off the sign-in providers that need one, skips no second
factor, says beforehand whether a local administrator can sign in, and records it in one event. Synthetic rows only;
no PostgreSQL, no key file."""
from __future__ import annotations

import contextlib
import copy
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import policy as policy_mod, root_mfa
from spoolwarden.enterprise.store.restore import key_check, lost_key, steps

_DOCUMENT = {"toggles": {"multiuser_login": True, "rbac": True, "local_accounts": True, "ldap_sso": True,
                         "oidc_sso": True, "saml_sso": True, "mfa_require_admins": True},
             "ldap": {"url": "ldaps://directory.example", "bind_dn": "cn=reader"}}     # the restored policy


class _Scratch:
    """The connection and cursor of a scratch database: every statement and the transaction's ends, in order."""

    def __init__(self, names: list[str], seeds: list[tuple[str, str, str]]):
        self.names, self.seeds = names, seeds      # stored secret names, authenticator rows
        self.log: list[str] = []                   # statements and markers
        self._rows: list = []                      # the answer of the last statement

    @contextlib.contextmanager
    def transaction(self):
        self.log.append("begin")
        yield
        self.log.append("commit")

    @contextlib.contextmanager
    def cursor(self):
        yield self

    def execute(self, statement, params=None):
        if not isinstance(statement, str):     # composed: read it as the server would, without the names' quotes
            statement = statement.as_string(None).replace('"', "")
        self.log.append(statement)
        if "SELECT name FROM policy.config_secret" in statement:
            self._rows = [(name,) for name in self.names]
        elif "credential_totp" in statement:
            self._rows = self.seeds

    def fetchall(self):
        return self._rows


@pytest.fixture
def scratch(monkeypatch):
    """Run the lost-key path on a stand-in database; `run` answers it with what was saved and recorded."""
    saved: list[dict] = []      # policies stored
    events: list[dict] = []     # audit events appended

    def run(names, seeds=()):
        conn = _Scratch(list(names), list(seeds))

        def record(cur, **event):
            cur.log.append("event")
            events.append(event)

        def save(policy, **kwargs):
            conn.log.append("policy")
            saved.append(policy)

        monkeypatch.setattr(policy_mod, "load_policy", lambda **kwargs: copy.deepcopy(_DOCUMENT))
        monkeypatch.setattr(policy_mod, "save_policy", save)
        monkeypatch.setattr(lost_key, "_as_owner", lambda cur: None)
        monkeypatch.setattr(steps, "_append_owner_security_event", record)
        with key_check.without_sealed_secrets():
            key_check.check_key_opens(conn, SimpleNamespace())
        return SimpleNamespace(log=conn.log, saved=saved, events=events)

    return run


@pytest.fixture
def seeds_unreadable(monkeypatch):
    def open_seed(user_id, seed_enc, credential_id=""):
        if seed_enc == "other-host":
            raise root_mfa.RootMfaError("another host's key")
        return "SEED"

    monkeypatch.setattr(root_mfa, "decrypt_seed", open_seed)


def test_only_the_providers_that_lost_a_secret_are_switched_off_and_nothing_else_changes(scratch):
    done = scratch(["ldap_bind_pw", "saml_sp_key"])     # OpenID has no client secret: it works without one

    expected = copy.deepcopy(_DOCUMENT)
    expected["toggles"].update(ldap_sso=False, saml_sso=False)
    assert done.saved == [expected]


def test_an_unreadable_second_factor_is_kept_and_counted(scratch, seeds_unreadable):
    done = scratch([], [("usr_1", "cr_1", "other-host"), ("usr_2", "cr_2", "here")])

    assert not [line for line in done.log if line.startswith("DELETE FROM identity.")]
    assert done.events[0]["values"]["second_factors_unreadable"] == "1"


def test_one_event_is_written_in_the_transaction_that_removes_the_secrets(scratch):
    done = scratch(["oidc_client_secret"])

    assert len(done.events) == 1 and done.events[0]["values"]["providers_off"] == "oidc_sso"
    assert done.log.count("begin") == done.log.count("commit") == 1
    removed = done.log.index("DELETE FROM policy.config_secret")
    assert done.log.index("begin") < removed < done.log.index("policy") < done.log.index("event") < len(done.log) - 1


def _dump(*, seed: str, local_accounts: bool = True) -> lost_key.Rows:
    toggles = "{ldap_sso,local_accounts}" if local_accounts else "{ldap_sso}"
    tables = {
        "policy.config_secret": [{"name": "ldap_bind_pw"}],
        "policy.document": [{"version": "1", "toggles_on": "{}"}, {"version": "2", "toggles_on": toggles}],
        "identity.app_user": [{"id": "usr_1", "role_id": "administrator", "source": "local", "active": "t"}],
        "identity.credential": [{"id": "cr_1", "user_id": "usr_1", "type": "password", "state": "active"},
                                {"id": "cr_2", "user_id": "usr_1", "type": "totp", "state": "active"}],
        "identity.credential_totp": [{"credential_id": "cr_2", "seed_enc": seed}],
    }
    return tables.__getitem__


def test_a_local_administrator_who_can_sign_in_needs_no_root_command(seeds_unreadable):
    text = "\n".join(lost_key.report(_dump(seed="here")))

    assert "LDAP sign-in" in text and "create-admin" not in text and "reset-mfa" not in text


@pytest.mark.parametrize("seed, local_accounts", [("other-host", True), ("here", False)])
def test_without_one_the_text_names_the_root_command(seeds_unreadable, seed, local_accounts):
    text = "\n".join(lost_key.report(_dump(seed=seed, local_accounts=local_accounts)))

    assert "sudo spoolwarden enterprise create-admin USERNAME" in text
    assert ("enable-local-accounts" in text) is (not local_accounts)
    assert ("1 account(s)" in text) is (seed == "other-host")


def test_stored_values_are_tried_under_the_key_without_handing_it_out(monkeypatch):
    from spoolwarden.enterprise import secrets_store

    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", "A" * 43 + "=")
    sealed = secrets_store.encrypt_secret("ldap_bind_pw", "pw")
    assert secrets_store.count_unopened([sealed], {sealed: "ldap_bind_pw"}) == 0
    assert secrets_store.count_unopened([sealed], {sealed: "saml_sp_key"}) == 1
