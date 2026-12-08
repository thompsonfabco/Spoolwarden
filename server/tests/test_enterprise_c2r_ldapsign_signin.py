"""LDAP sign-in and the nameless first factor tell no account apart.

- RG-014: on a sign-in begun without a name, an administrator's name from outside the admin allow-list gets exactly a
  wrong secret's answer (the pending sign-in kept); a valid proof from outside is refused after it, 403
  `admin_ip_denied` with an event.
- RG-022: an entry without the stable id answers `invalid_credentials`, as an unknown name does; `directory_error`
  goes into the event only.
- RG-023: an LDAP account's Hub name is its entry's own name, never the alias typed.
- RG-019: once the directory resolved the entry, every alias waits in the gate of the account keyed on that entry,
  with its administrator's slow-down.

Each test fails on bf961a308 for the reason in its docstring.
"""
from __future__ import annotations

from types import SimpleNamespace

import enterprise_seal
import pytest

from spoolwarden import config, pairing, helper as setup_helper
from spoolwarden.enterprise import ldap_auth, policy, sessions, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import lockout as lockout_repo

ADMIN_PW = "Tq7-zebra-lantern-91"
DN = "uid=alice,ou=people,dc=example,dc=test"
ISSUER = "ldap:dir.example.test"
UUID = "44444444-4444-4444-8444-444444444444"
OUTSIDE = "10.40.0.9"


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    sessions.clear_rate_limits()
    try:
        yield
    finally:
        helper_client.set_transport(None)
        sessions.clear_rate_limits()


def _toggles(**kw) -> dict:
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, **kw})
    policy.save_policy(pol)
    return policy.load_policy()


def _ldap_on(**ldap) -> dict:
    pol = _toggles(ldap_sso=True, admins_local_only=False)
    pol["ldap"].update({"url": "ldaps://dir.example.test", "base_dn": "dc=example,dc=test", **ldap})
    policy.save_policy(pol)
    return policy.load_policy()


def _allowlist(cidr: str = "10.99.0.0/16") -> None:
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = [cidr]
    policy.save_policy(pol)


def _ctx(ip: str = "127.0.0.1") -> ClientContext:
    return ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=ip)


def _failed_events(pg_role_conn, reason: str) -> int:
    with pg_role_conn("postgres") as conn:
        row = conn.execute("SELECT count(*) FROM audit.event WHERE kind = 'auth.login_failed' "
                           "AND %s = ANY (value_values)", (reason,)).fetchone()
    return int(row[0])


class _Attr:
    def __init__(self, values):
        self.values = list(values)
        self.value = self.values[0] if self.values else None


class _Entry:
    def __init__(self, dn: str, attrs: dict):
        self.entry_dn = dn
        self._attrs = {k: _Attr(v) for k, v in attrs.items()}

    def __getitem__(self, name):
        return self._attrs[name]


def _directory(monkeypatch, entries: list, searched: list | None = None):
    """A stand-in for ldap3: every search answers `entries`; every bind succeeds."""

    class Conn:
        def __init__(self, server, **kw):
            self.entries, self.result = [], None

        def open(self):
            return True

        def start_tls(self):
            return True

        def bind(self):
            return True

        def unbind(self):
            return True

        def search(self, search_base, search_filter, attributes=None, search_scope=None):
            if searched is not None:
                searched.append(search_filter)
            self.entries = list(entries)
            self.result = {"result": 0}
            return bool(self.entries)

    fake = SimpleNamespace(Tls=lambda **kw: SimpleNamespace(**kw),
                           Server=lambda url, **kw: SimpleNamespace(url=url, **kw), Connection=Conn, NONE=0)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake, Exception))


# ---------------------------------------------------------------------------
# RG-014: the nameless first factor and the admin allow-list
# ---------------------------------------------------------------------------


def test_rg014_an_administrators_name_from_outside_answers_as_a_wrong_password_and_keeps_the_pending():
    """Before: the administrator's name took the pending sign-in at once (no proof tried), so the next try on it
    answered `invalid_pending_ref`, while any other name kept it and answered `invalid_credentials`."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    users.create_user("olga", "operator", password="Mb9-sienna-ridge-46")
    _toggles()
    _allowlist()
    answers = {}
    for name in ("boss", "olga"):
        ch = signin.begin("password", {}, _ctx(OUTSIDE))
        first = signin.continue_step(ch.pending_ref, "password", {"username": name, "password": "wrong-pass-1"},
                                     _ctx(OUTSIDE))
        second = signin.continue_step(ch.pending_ref, "password", {"username": name, "password": "wrong-pass-2"},
                                      _ctx(OUTSIDE))
        answers[name] = [(o.state, o.http_status, o.error_code) for o in (first, second)]
    assert answers["boss"] == answers["olga"] == [("REFUSED", 401, "invalid_credentials")] * 2, answers


def test_rg014_the_administrators_right_password_from_outside_is_no_sign_in():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _toggles()
    _allowlist()
    ch = signin.begin("password", {}, _ctx(OUTSIDE))
    out = signin.continue_step(ch.pending_ref, "password", {"username": "boss", "password": ADMIN_PW}, _ctx(OUTSIDE))
    assert (out.state, out.http_status, out.error_code) == ("REFUSED", 401, "invalid_credentials"), out


def test_rg014_a_valid_proof_resolving_to_an_administrator_outside_is_refused_after_it(monkeypatch, pg_role_conn):
    """Before: a directory alias of an administrator's entry (no Hub name before the proof) was answered 401
    `invalid_credentials` after a valid proof from outside the allow-list; the allow-list is decided after the proof
    on this path, so the answer is 403 `admin_ip_denied`, with its event."""
    _ldap_on()
    users.create_user("lchief", "administrator", source="ldap", issuer=ISSUER, subject=DN)
    _allowlist()

    def fake(uname, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        if uname != "chief-alias" or password != "right":
            raise ldap_auth.LdapError("Invalid username or password")
        if before_bind is not None:
            before_bind(DN, DN)
        return {"issuer": ISSUER, "subject": DN, "dn": DN, "username": "lchief", "display_name": "L",
                "email": "", "groups": []}

    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake)
    before = _failed_events(pg_role_conn, "admin_ip_denied")
    ch = signin.begin("ldap", {}, _ctx(OUTSIDE))
    out = signin.continue_step(ch.pending_ref, "ldap", {"username": "chief-alias", "password": "right"},
                               _ctx(OUTSIDE))
    assert (out.state, out.http_status, out.error_code) == ("REFUSED", 403, "admin_ip_denied"), out
    assert _failed_events(pg_role_conn, "admin_ip_denied") == before + 1


# ---------------------------------------------------------------------------
# RG-022: no stable id answers as an unknown name does
# ---------------------------------------------------------------------------


def test_rg022_an_entry_without_a_stable_id_answers_invalid_credentials(monkeypatch, pg_role_conn):
    """Before: the entry without the stable id answered `directory_error`, an unknown name `invalid_credentials`."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on()
    _directory(monkeypatch, [_Entry(DN, {"memberOf": [], "uid": ["alice"]})])
    no_id = signin.begin("ldap", {"username": "alice", "password": "pw"}, _ctx("10.41.0.1"))
    _directory(monkeypatch, [])
    unknown = signin.begin("ldap", {"username": "nobody", "password": "pw"}, _ctx("10.41.0.2"))
    assert (no_id.http_status, no_id.error_code) == (unknown.http_status, unknown.error_code) \
        == (401, "invalid_credentials"), (no_id, unknown)
    assert _failed_events(pg_role_conn, "directory_error") >= 1         # the reason stays in the event


# ---------------------------------------------------------------------------
# RG-023: the entry's own name
# ---------------------------------------------------------------------------


def test_rg023_an_alias_signs_in_under_the_entrys_own_name(monkeypatch):
    """Before: `authenticate_ldap` returned the typed alias and the sign-in renamed the account to it, so the Hub
    name flipped between `alice@corp.test` and `alice`."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on(user_filter="(&(objectClass=person)(|(uid={username})(mail={username})))")
    _directory(monkeypatch, [_Entry(DN, {"memberOf": [], "uid": ["alice"], "mail": ["alice@corp.test"],
                                         "entryUUID": [UUID]})])
    info = ldap_auth.authenticate_ldap("alice@corp.test", "pw", policy.load_policy()["ldap"])
    assert info["username"] == "alice"
    by_alias = signin.begin("ldap", {"username": "alice@corp.test", "password": "pw"}, _ctx("10.42.0.1"))
    assert by_alias.state == "COMPLETE", by_alias
    assert users.get_user(by_alias.principal.id)["username"] == "alice"
    by_name = signin.begin("ldap", {"username": "alice", "password": "pw"}, _ctx("10.42.0.2"))
    assert by_name.principal.id == by_alias.principal.id
    assert users.get_user(by_name.principal.id)["username"] == "alice"


# ---------------------------------------------------------------------------
# RG-019: one gate per directory entry
# ---------------------------------------------------------------------------


def test_rg019_aliases_of_an_administrators_entry_share_its_gate_and_slow_down(monkeypatch):
    """Before: the gate was keyed on the typed name: an alias waited in a gate of its own, without the
    administrator's account-wide slow-down."""
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _ldap_on()
    chief = users.create_user("lchief", "administrator", source="ldap", issuer=ISSUER, subject=f"entryUUID:{UUID}")
    _directory(monkeypatch, [_Entry(DN, {"memberOf": [], "uid": ["lchief"], "entryUUID": [UUID]})])
    from spoolwarden.enterprise.auth.signin import lockout as signin_lockout
    lock_max, window_s = signin_lockout._lock_params(policy.load_policy())
    with get_store("service").write.task("signin") as tx:
        for _ in range(lock_max + 3):
            lockout_repo.attempt_reserve(tx, chief["id"], window_s, 1000)
    by_name = signin.gate_place(_ctx(OUTSIDE), username="lchief")
    by_alias = signin.gate_place(_ctx(OUTSIDE), username="chief-alias")
    assert by_alias.name == by_name.name == "lchief", (by_name, by_alias)
    assert by_alias.slow_down_s == by_name.slow_down_s > 0
    # a nameless pending sign-in's first factor too
    ch = signin.begin("ldap", {}, _ctx(OUTSIDE))
    nameless = signin.gate_place(_ctx(OUTSIDE), username="chief-alias", pending_ref=ch.pending_ref)
    assert nameless.name == "lchief" and nameless.slow_down_s == by_name.slow_down_s


def test_rg019_aliases_of_an_entry_with_no_account_yet_share_one_gate(monkeypatch):
    _ldap_on()
    _directory(monkeypatch, [_Entry(DN, {"memberOf": [], "uid": ["alice"], "entryUUID": [UUID]})])
    a = signin.gate_place(_ctx(), username="alice")
    b = signin.gate_place(_ctx(), username="alice@corp.test")
    assert a.name == b.name and a.name != "alice@corp.test"


def test_rg019_with_ldap_off_the_gate_is_the_typed_names(monkeypatch):
    searched: list[str] = []
    _directory(monkeypatch, [_Entry(DN, {"uid": ["alice"], "entryUUID": [UUID]})], searched)
    _toggles()
    assert signin.gate_place(_ctx(), username="Someone").name == "someone"
    assert searched == []
