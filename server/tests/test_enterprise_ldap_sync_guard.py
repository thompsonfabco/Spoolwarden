"""The LDAP sync never disables or demotes for good on a directory answer that may be wrong for a moment.

- A ppolicy `pwdAccountLockedTime` left behind after `pwdLockoutDuration` (a past time) is no lock; only the
  permanent value or a time still to come is.
- The share guard holds, each on its own, for "entry gone", "the directory marks it disabled" and role changes; the
  held changes wait for `--confirm`, compared with the stopped pass's snapshot.
- An account the sync disabled because the directory marked it disabled is turned back on when the directory shows it
  enabled again; one disabled because its entry was gone, or by an administrator, is not.
- Group data the directory does not return (every `memberOf` empty) does not lower everyone to the default role.
"""
from __future__ import annotations

import datetime as dt
import re
from types import SimpleNamespace

import enterprise_seal
import pytest

from spoolwarden import config, event_sink, pairing, helper as setup_helper
from spoolwarden.helper import _auth_scim
from spoolwarden.enterprise import ldap_auth, policy, scheduler, sessions, users
from spoolwarden.enterprise.auth import helper_client

ADMIN_PW = "Tq7-zebra-lantern-91"
LDAP_CFG = {"url": "ldaps://dir.example.test:636", "bind_dn": "cn=svc,dc=example,dc=test",
            "base_dn": "dc=example,dc=test"}
OPS = "cn=ops,ou=groups,dc=example,dc=test"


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
    yield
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


def _fake_dir(monkeypatch, entries: list[_Entry]) -> None:
    """A directory holding `entries`: a name search finds the entry whose DN carries the uid, a base read finds the
    DN or answers noSuchObject (32)."""

    class Conn:
        def __init__(self, server, **kw):
            self.entries = []
            self.result = None

        def open(self):
            return True

        def start_tls(self):
            return True

        def bind(self):
            return True

        def unbind(self):
            return True

        def search(self, search_base, search_filter, attributes=None, search_scope=None):
            norm = ldap_auth._normalize_dn
            if search_scope == "BASE":
                self.entries = [e for e in entries if norm(e.entry_dn) == norm(search_base)]
                code = 0 if self.entries else 32
            else:
                m = re.search(r"\(uid=([^)]*)\)", search_filter)
                uid = m.group(1) if m else ""
                self.entries = [e for e in entries if uid and f"uid={uid}," in str(e.entry_dn)]
                code = 0
            self.result = {"result": code}
            return code == 0 and bool(self.entries)

    fake = SimpleNamespace(Tls=lambda **kw: SimpleNamespace(**kw),
                           Server=lambda url, **kw: SimpleNamespace(url=url, **kw), Connection=Conn, NONE=0)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake, Exception))


def _ldap_on(**ldap) -> None:
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update({**LDAP_CFG, "sync_interval_s": 3600, **ldap})
    policy.save_policy(pol)


def _dn(i: int) -> str:
    return f"uid=u{i},ou=people,dc=example,dc=test"


def _people(n: int, groups: tuple[str, ...] = ()) -> list[dict]:
    """`n` directory accounts as sign-in stores them (keyed on the directory and the DN), role from `groups`."""
    ident = ldap_auth.server_identity(LDAP_CFG)
    return [users.upsert_external_user("ldap", users.federated_external_id(ident, _dn(i)), f"u{i}", groups=groups)
            for i in range(n)]


def _active(made: list[dict]) -> list[bool]:
    return [users.get_user(u["id"])["active"] for u in made]


# ---------------------------------------------------------------------------
# a lock attribute left behind is no lock
# ---------------------------------------------------------------------------


def test_a_past_lock_time_is_no_lock_and_the_permanent_or_a_future_one_is():
    now = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.timezone.utc)
    lock = lambda v: ldap_auth._entry_disabled(_Entry(_dn(0), {"pwdAccountLockedTime": [v]}), now)  # noqa: E731
    assert lock("20261129010000Z") is False                    # yesterday's spray: ppolicy leaves it until a bind
    assert lock("20261130115959.5Z") is False
    assert lock(ldap_auth.PPOLICY_PERMANENT_LOCK) is True       # an administrator's lock with no end
    assert lock("20261130130000Z") is True                      # still to come
    assert lock("not a time") is True                           # unreadable: counted as a lock
    assert ldap_auth._entry_disabled(_Entry(_dn(0), {"pwdAccountLockedTime": []}), now) is False


def test_a_stale_lock_attribute_after_a_spray_leaves_every_account_on(monkeypatch):
    """Before: every entry with any `pwdAccountLockedTime` read as disabled, so a spray an hour earlier disabled the
    Hub accounts (administrators' included) with nothing to turn them back on."""
    _ldap_on()
    made = _people(4)
    toks = [enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="ldap")[0]
            for u in made]
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y%m%d%H%M%SZ")
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [], "pwdAccountLockedTime": [past]}) for i in range(4)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["disabled"] == 0 and res["stopped"] is False
    assert _active(made) == [True, True, True, True]
    assert all(sessions.validate_session(t) is not None for t in toks)


# ---------------------------------------------------------------------------
# the share guard covers "disabled"
# ---------------------------------------------------------------------------


def test_thirty_percent_disabled_in_one_pass_stops_the_pass(monkeypatch, emitted):
    """Before: directory-disabled answers were never guarded, so 3 of 10 went off in one pass."""
    _ldap_on()
    made = _people(10)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [], **({"nsAccountLock": ["TRUE"]} if i < 3 else {})})
                            for i in range(10)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["stopped"] is True and res["disabled"] == 3
    assert res["held_ids"] == sorted(u["id"] for u in made[:3])
    assert all(_active(made))
    assert ("enterprise.sso_changed", {"provider": "ldap", "action": "sync_stopped:3/10"}) in emitted
    # the administrator checked the directory: the confirmed pass makes exactly the held changes
    res = scheduler.ldap_sync_pass(policy.load_policy(), confirm=True)
    assert res["stopped"] is False
    assert _active(made) == [False] * 3 + [True] * 7
    assert ("enterprise.sso_changed", {"provider": "ldap", "action": "sync_confirmed:3/10"}) in emitted


def test_a_confirm_refuses_a_disabled_account_the_snapshot_did_not_hold(monkeypatch):
    _ldap_on()
    made = _people(8)
    locked = {0, 1, 2}
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [], **({"nsAccountLock": ["TRUE"]} if i in locked else {})})
                            for i in range(8)])
    assert scheduler.ldap_sync_pass(policy.load_policy())["stopped"] is True
    locked.add(3)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [], **({"nsAccountLock": ["TRUE"]} if i in locked else {})})
                            for i in range(8)])
    res = scheduler.ldap_sync_pass(policy.load_policy(), confirm=True)
    assert res["stopped"] is True and all(_active(made))


# ---------------------------------------------------------------------------
# turned back on when the directory shows the entry enabled again
# ---------------------------------------------------------------------------


def test_an_account_disabled_for_the_directorys_lock_comes_back_when_the_lock_goes(monkeypatch, emitted):
    """Before: the pass read only active accounts, so an account it had disabled stayed off for good."""
    _ldap_on()
    made = _people(4)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [],
                                            **({"pwdAccountLockedTime": [ldap_auth.PPOLICY_PERMANENT_LOCK]}
                                               if i == 0 else {})}) for i in range(4)])
    scheduler.ldap_sync_pass(policy.load_policy())
    off = users.get_user(made[0]["id"])
    assert off["active"] is False and off["disabled_by"] == scheduler.LDAP_SYNC_DIRECTORY_DISABLED
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(4)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["reactivated"] == 1
    assert _active(made) == [True, True, True, True]
    assert users.get_user(made[0]["id"])["disabled_by"] == ""
    assert ("enterprise.user_changed", {"target": "u0", "action": "ldap_sync_reactivated", "role": ""}) in emitted


def test_a_leaver_or_an_administrators_disable_is_never_undone_by_the_directory(monkeypatch):
    _ldap_on()
    made = _people(4)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(1, 4)])      # u0's entry is gone
    scheduler.ldap_sync_pass(policy.load_policy())
    assert users.get_user(made[0]["id"])["disabled_by"] == "ldap_sync"
    users.update_user(made[1]["id"], active=False, disabled_by="hub")                    # an administrator's disable
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(4)])          # u0's DN is back
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["reactivated"] == 0
    assert _active(made) == [False, False, True, True]
    # nor through the helper's op (a Hub-started pass), whatever the kit server asks
    out = _auth_scim._enterprise_ldap_sync_op({"action": "apply", "changes": [
        {"user_id": made[0]["id"], "reactivate": True}, {"user_id": made[1]["id"], "reactivate": True}]})
    assert {r["result"] for r in out["results"].values()} == {"skipped"}
    assert _active(made) == [False, False, True, True]


def test_the_helper_op_lists_the_mark_and_takes_only_known_changes(monkeypatch):
    _ldap_on()
    made = _people(2)
    users.update_user(made[0]["id"], active=False, disabled_by=scheduler.LDAP_SYNC_DIRECTORY_DISABLED)
    listed = _auth_scim._enterprise_ldap_sync_op({"action": "accounts"})["accounts"]
    assert {u["id"]: u["disabled_by"] for u in listed}[made[0]["id"]] == scheduler.LDAP_SYNC_DIRECTORY_DISABLED
    with pytest.raises(setup_helper.Refused):
        _auth_scim._enterprise_ldap_sync_op({"action": "apply", "changes": [
            {"user_id": made[1]["id"], "deactivate": True, "reason": "anything"}]})
    out = _auth_scim._enterprise_ldap_sync_op({"action": "apply", "changes": [
        {"user_id": made[0]["id"], "reactivate": True}]})
    assert out["results"][made[0]["id"]]["result"] == "reactivated"
    assert _active(made) == [True, True]


# ---------------------------------------------------------------------------
# group data that is not returned does not demote everyone
# ---------------------------------------------------------------------------


def test_a_directory_returning_no_group_data_demotes_nobody(monkeypatch, emitted):
    """Before: an empty `memberOf` on every entry lowered every operator to the default role in one pass."""
    _ldap_on(group_map={OPS: "operator"})
    made = _people(4, groups=(OPS,))
    assert {users.get_user(u["id"])["role"] for u in made} == {"operator"}
    toks = [enterprise_seal.mint_test_session(users.get_user(u["id"]), kind="client", auth_method="ldap")[0]
            for u in made]
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(4)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["stopped"] is True and res["role_changes"] == 4
    assert {users.get_user(u["id"])["role"] for u in made} == {"operator"}
    assert all(sessions.validate_session(t) is not None for t in toks)
    assert ("enterprise.sso_changed", {"provider": "ldap", "action": "sync_stopped:4/4"}) in emitted


def test_one_member_leaving_the_group_is_still_demoted(monkeypatch):
    _ldap_on(group_map={OPS: "operator"})
    made = _people(4, groups=(OPS,))
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [OPS] if i else []}) for i in range(4)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["stopped"] is False
    assert [users.get_user(u["id"])["role"] for u in made] == ["viewer", "operator", "operator", "operator"]
