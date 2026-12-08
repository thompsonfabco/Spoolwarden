"""The LDAP sync changes nothing on a directory answer that may be wrong for a moment, and only what its caller may.

- RG-004: in stable-id mode a search that finds no entry with the account's id is no "entry gone"; the account goes
  only when the next pass finds none either.
- RG-027: reactivations are share-guarded like the other kinds, and a confirm makes only the very kind of change the
  stopped pass held.
- RG-005: a SCIM-managed account's role is SCIM's alone; the sync's groups never change it.
- RG-024 / RG-025: a pass started by a caller other than the built-in administrator never touches the caller's own
  account or a holder of `administrator`, and changes only accounts whose roles the caller's role covers; a refused
  change leaves the account and its sessions as they are.
- RG-047: `scim_managed` is set only by a SCIM create or patch that supplies a role.

Each test fails on bf961a308 for the reason in its docstring.
"""
from __future__ import annotations

import re
from types import SimpleNamespace

import enterprise_seal
import pytest

from spoolwarden import config, pairing, helper as setup_helper
from spoolwarden.enterprise import ldap_auth, policy, rbac, scheduler, scim, sessions, users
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


def _fake_dir(monkeypatch, entries: list[_Entry], *, id_blind: bool = False) -> None:
    """A directory holding `entries`: a name search finds the entry whose DN carries the uid, an entryUUID search the
    entry carrying that id (none at all while `id_blind`: an ACL slip or a lagging replica), a base read the DN or
    noSuchObject (32)."""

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
            code = 0
            if search_scope == "BASE":
                self.entries = [e for e in entries if norm(e.entry_dn) == norm(search_base)]
                code = 0 if self.entries else 32
            elif search_filter.startswith("(entryUUID="):
                want = search_filter[len("(entryUUID="):-1]
                self.entries = [] if id_blind else [
                    e for e in entries if want in [str(v) for v in getattr(_get(e, "entryUUID"), "values", [])]]
            else:
                m = re.search(r"\(uid=([^)]*)\)", search_filter)
                uid = m.group(1) if m else ""
                self.entries = [e for e in entries if uid and f"uid={uid}," in str(e.entry_dn)]
            self.result = {"result": code}
            return code == 0 and bool(self.entries)

    fake = SimpleNamespace(Tls=lambda **kw: SimpleNamespace(**kw),
                           Server=lambda url, **kw: SimpleNamespace(url=url, **kw), Connection=Conn, NONE=0)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake, Exception))


def _get(entry: _Entry, name: str):
    try:
        return entry[name]
    except KeyError:
        return None


def _ldap_on(**ldap) -> None:
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["toggles"]["admins_local_only"] = False
    pol["ldap"].update({**LDAP_CFG, "sync_interval_s": 3600, **ldap})
    policy.save_policy(pol)


def _dn(i: int, prefix: str = "u") -> str:
    return f"uid={prefix}{i},ou=people,dc=example,dc=test"


def _people(n: int, groups: tuple[str, ...] = ()) -> list[dict]:
    """`n` directory accounts keyed on the directory and the DN."""
    ident = ldap_auth.server_identity(LDAP_CFG)
    return [users.upsert_external_user("ldap", users.federated_external_id(ident, _dn(i)), f"u{i}", groups=groups)
            for i in range(n)]


def _uuid(i: int) -> str:
    return f"{i:08x}-1111-4111-8111-111111111111"


def _id_people(n: int) -> list[dict]:
    """`n` directory accounts keyed on their entries' stable id (entryUUID)."""
    ident = ldap_auth.server_identity(LDAP_CFG)
    return [users.create_user(f"u{i}", "viewer", source="ldap", issuer=ident, subject=f"entryUUID:{_uuid(i)}")
            for i in range(n)]


def _active(made: list[dict]) -> list[bool]:
    return [users.get_user(u["id"])["active"] for u in made]


# ---------------------------------------------------------------------------
# RG-004: an empty id search is no "entry gone"
# ---------------------------------------------------------------------------


def test_rg004_an_id_search_that_finds_nothing_once_keeps_the_account(monkeypatch):
    """Before: the renamed entry's id search answered no entries (a lagging replica), `sync_user_status` read that as
    "gone", and the pass deactivated u0 for good."""
    _ldap_on()
    made = _id_people(4)
    # u0's entry was renamed to uid=u0new: its old name finds nothing, and the id search misses it for now
    entries = [_Entry(_dn(0, "u0new") if i == 0 else _dn(i), {"memberOf": [], "entryUUID": [_uuid(i)]})
               for i in range(4)]
    _fake_dir(monkeypatch, entries, id_blind=True)
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["removed"] == 0 and res["pending"] == 1, res
    assert _active(made) == [True, True, True, True]
    # the replica caught up: the entry is found, and the note is gone
    _fake_dir(monkeypatch, entries)
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["pending"] == 0 and _active(made) == [True, True, True, True]
    # one more empty answer is again one only: still kept
    _fake_dir(monkeypatch, entries, id_blind=True)
    scheduler.ldap_sync_pass(policy.load_policy())
    assert _active(made) == [True, True, True, True]


def test_rg004_an_id_no_entry_carries_on_two_passes_running_is_a_leaver(monkeypatch):
    _ldap_on()
    made = _id_people(4)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [], "entryUUID": [_uuid(i)]}) for i in range(1, 4)])
    assert scheduler.ldap_sync_pass(policy.load_policy())["removed"] == 0
    assert _active(made) == [True, True, True, True]
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["removed"] == 1 and res["gone_ids"] == [made[0]["id"]]
    assert _active(made) == [False, True, True, True]
    assert users.get_user(made[0]["id"])["disabled_by"] == "ldap_sync"


def test_rg004_sync_user_status_answers_an_empty_id_search_as_unconfirmed(monkeypatch):
    """Before: None (entry gone)."""
    _fake_dir(monkeypatch, [_Entry(_dn(0, "x"), {"memberOf": [], "entryUUID": [_uuid(0)]})], id_blind=True)
    got = ldap_auth.sync_user_status("u0", LDAP_CFG, entry_id=f"entryUUID:{_uuid(0)}")
    assert got is not None and got["unconfirmed"] is True and got["active"] is False


# ---------------------------------------------------------------------------
# RG-027: reactivations guarded, a confirm compares the kind of change
# ---------------------------------------------------------------------------


def test_rg027_lost_lock_attributes_do_not_turn_every_directory_disabled_account_back_on(monkeypatch):
    """Before: reactivations were never counted, so 3 of 8 came back in one pass when the lock attribute could no
    longer be read."""
    _ldap_on()
    made = _people(8)
    for u in made[:3]:
        users.update_user(u["id"], active=False, disabled_by=scheduler.LDAP_SYNC_DIRECTORY_DISABLED)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(8)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["stopped"] is True and res["reactivated"] == 0
    assert res["held_ids"] == sorted(u["id"] for u in made[:3])
    assert _active(made) == [False] * 3 + [True] * 5
    # the administrator checked the directory: the confirmed pass makes exactly the held reactivations
    res = scheduler.ldap_sync_pass(policy.load_policy(), confirm=True)
    assert res["stopped"] is False and res["reactivated"] == 3
    assert all(_active(made))


def test_rg027_a_confirm_refuses_the_same_accounts_held_for_another_kind_of_change(monkeypatch):
    """Before: the confirm compared ids only: a pass stopped for 3 gone entries was confirmed when the same 3 showed
    up as locked, and disabled them for a reason nobody had checked."""
    _ldap_on()
    made = _people(8)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(3, 8)])
    assert scheduler.ldap_sync_pass(policy.load_policy())["stopped"] is True
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [], **({"nsAccountLock": ["TRUE"]} if i < 3 else {})})
                            for i in range(8)])
    res = scheduler.ldap_sync_pass(policy.load_policy(), confirm=True)
    assert res["stopped"] is True
    assert all(_active(made))


# ---------------------------------------------------------------------------
# RG-005: SCIM's role stays
# ---------------------------------------------------------------------------


def _carry_scim_managed(monkeypatch, pg_role_conn) -> None:
    """The account dicts carry `scim_managed` from the row (the key the helper's account list hands the sync)."""

    def flag(uid: str) -> bool:
        with pg_role_conn("postgres") as conn:
            row = conn.execute("SELECT scim_managed FROM identity.app_user WHERE id = %s", (uid,)).fetchone()
        return bool(row and row[0])

    real_list, real_get = users.list_users, users.get_user

    def list_users(**kw):
        return [dict(u, scim_managed=flag(u["id"])) for u in real_list(**kw)]

    def get_user(uid, **kw):
        u = real_get(uid, **kw)
        return dict(u, scim_managed=flag(uid)) if u is not None else None

    monkeypatch.setattr(users, "list_users", list_users)
    monkeypatch.setattr(users, "get_user", get_user)


def test_rg005_the_sync_leaves_a_scim_managed_accounts_role(monkeypatch, pg_role_conn):
    """Before: SCIM set viewer on u0, the group maps to operator, and the pass made u0 an operator."""
    _ldap_on(group_map={OPS: "operator"})
    made = _people(8)
    scim.patch_user_from_scim(made[0]["id"], {"roles": [{"value": "viewer"}]})
    _carry_scim_managed(monkeypatch, pg_role_conn)
    assert users.get_user(made[0]["id"])["scim_managed"] is True
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": [OPS] if i in (0, 1) else []}) for i in range(8)])
    res = scheduler.ldap_sync_pass(policy.load_policy())
    assert res["stopped"] is False
    assert [users.get_user(u["id"])["role"] for u in made] == ["viewer", "operator"] + ["viewer"] * 6
    # the root-side rule on its own, whatever the kit server planned
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": made[0]["id"], "groups": [OPS]}])
    assert got[made[0]["id"]]["result"] == "kept" and users.get_user(made[0]["id"])["role"] == "viewer"


def test_rg005_a_scim_managed_leaver_is_still_deactivated(monkeypatch, pg_role_conn):
    _ldap_on()
    made = _people(4)
    scim.patch_user_from_scim(made[0]["id"], {"roles": [{"value": "viewer"}]})
    _carry_scim_managed(monkeypatch, pg_role_conn)
    _fake_dir(monkeypatch, [_Entry(_dn(i), {"memberOf": []}) for i in range(1, 4)])
    scheduler.ldap_sync_pass(policy.load_policy())
    assert _active(made) == [False, True, True, True]


# ---------------------------------------------------------------------------
# RG-024 / RG-025: the caller of a Hub-started pass
# ---------------------------------------------------------------------------


def _role(role_id: str, functions: dict) -> None:
    if rbac.get_role(role_id) is None:
        rbac.create_role(role_id, role_id, sections={}, functions=functions)


def _ldap_account(name: str, role: str) -> dict:
    ident = ldap_auth.server_identity(LDAP_CFG)
    u = users.create_user(name, "viewer", source="ldap", issuer=ident, subject=_dn(0, name))
    if role != "viewer":
        users.update_user(u["id"], role=role)
    return users.get_user(u["id"])


def test_rg024_a_delegated_pass_cannot_turn_an_administrator_back_on():
    """Before: only the deactivate branch checked `administrator`; a delegated pass reactivated lea."""
    _ldap_on()
    lea = _ldap_account("lea", "administrator")
    users.update_user(lea["id"], active=False, disabled_by=scheduler.LDAP_SYNC_DIRECTORY_DISABLED)
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "reactivate": True}],
                                       caller_builtin=False)
    assert got[lea["id"]]["result"] == "admin_refused", got
    assert users.get_user(lea["id"])["active"] is False
    # root's own pass (the directory is the source of truth) turns it back on
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lea["id"], "reactivate": True}])
    assert got[lea["id"]]["result"] == "reactivated"


def test_rg025_an_sso_role_changes_only_accounts_its_role_covers():
    """Before: apply_ldap_changes had no subset rule (no caller role to check): an `enterprise.sso` RW role
    deactivated an `enterprise.users` RW account and its own."""
    _ldap_on(group_map={OPS: "operator"})
    _role("ssoops", {"enterprise.sso": rbac.RW})
    _role("usersops", {"enterprise.users": rbac.RW})
    _role("ssolite", {"enterprise.sso": rbac.RO})
    me = _ldap_account("sso1", "ssoops")
    usr = _ldap_account("usr1", "usersops")
    adm = _ldap_account("adm1", "administrator")
    lite = _ldap_account("lite1", "ssolite")
    view = _ldap_account("view1", "viewer")
    changes = [{"user_id": u["id"], "deactivate": True} for u in (me, usr, adm, lite)]
    changes.append({"user_id": view["id"], "groups": [OPS]})
    got = scheduler.apply_ldap_changes(policy.load_policy(), changes, caller_builtin=False,
                                       caller_role_id="ssoops", caller_user_id=me["id"])
    assert (got[me["id"]]["result"], got[me["id"]]["reason"]) == ("refused", "own_account")
    assert (got[usr["id"]]["result"], got[usr["id"]]["reason"]) == ("refused", "not_subset")
    assert (got[adm["id"]]["result"], got[adm["id"]]["reason"]) == ("admin_refused", "caller_not_administrator")
    assert (got[view["id"]]["result"], got[view["id"]]["reason"]) == ("refused", "not_subset")
    assert got[lite["id"]]["result"] == "deactivated"
    assert [users.get_user(u["id"])["active"] for u in (me, usr, adm, lite)] == [True, True, True, False]
    assert users.get_user(view["id"])["role"] == "viewer"


def test_rg025_a_caller_whose_role_is_not_given_covers_nothing():
    """Before: a caller other than the built-in administrator deactivated any non-administrator account."""
    _ldap_on()
    lite = _ldap_account("lite1", "viewer")
    got = scheduler.apply_ldap_changes(policy.load_policy(), [{"user_id": lite["id"], "deactivate": True}],
                                       caller_builtin=False)
    assert users.get_user(lite["id"])["active"] is True
    assert (got[lite["id"]]["result"], got[lite["id"]].get("reason")) == ("refused", "not_subset")


def test_rg025_a_refused_deactivation_keeps_the_accounts_sessions(monkeypatch):
    """Before: the pass read a refused deactivation as a failed one, revoked lea's sessions anyway and recorded
    `ldap_sync_disable_failed`."""
    _ldap_on()
    lea = _ldap_account("lea", "administrator")
    tok, _ = enterprise_seal.mint_test_session(users.get_user(lea["id"]), kind="client", auth_method="ldap")
    monkeypatch.setattr(scheduler, "_apply_changes", lambda pol, changes, credential: scheduler.apply_ldap_changes(
        pol, changes, caller_builtin=False, caller_role_id="viewer"))
    res = scheduler.ldap_sync_apply(policy.load_policy(), [(lea, None)])
    assert users.get_user(lea["id"])["active"] is True
    assert sessions.validate_session(tok) is not None
    assert res["refused"] == [{"id": lea["id"], "username": "lea", "reason": "caller_not_administrator"}]


# ---------------------------------------------------------------------------
# RG-047: scim_managed only with a role
# ---------------------------------------------------------------------------


def _scim_managed(pg_role_conn, uid: str) -> bool:
    with pg_role_conn("postgres") as conn:
        return bool(conn.execute("SELECT scim_managed FROM identity.app_user WHERE id = %s", (uid,)).fetchone()[0])


def test_rg047_a_display_name_patch_leaves_a_jit_account_on_the_group_mapping(pg_role_conn):
    """Before: every SCIM patch set `scim_managed`, so a displayName-only patch froze the account's role: the next
    sign-in with the operators' group kept viewer."""
    _ldap_on(group_map={OPS: "operator"})
    ident = ldap_auth.server_identity(LDAP_CFG)
    jit = users.upsert_external_user("ldap", users.federated_external_id(ident, _dn(7)), "jit7")
    assert jit["role"] == "viewer"
    scim.patch_user_from_scim(jit["id"], {"Operations": [{"op": "replace", "path": "displayName", "value": "J S"}]})
    assert _scim_managed(pg_role_conn, jit["id"]) is False
    again = users.upsert_external_user("ldap", users.federated_external_id(ident, _dn(7)), "jit7", groups=(OPS,))
    assert again["role"] == "operator"
    # a patch that supplies a role makes SCIM the role's source
    scim.patch_user_from_scim(jit["id"], {"Operations": [{"op": "replace", "path": "roles",
                                                          "value": [{"value": "viewer"}]}]})
    assert _scim_managed(pg_role_conn, jit["id"]) is True


def test_rg047_a_scim_create_without_a_role_is_not_scim_managed(pg_role_conn):
    """Before: every SCIM create set `scim_managed`."""
    _ldap_on()
    bare = scim.create_user_from_scim({"userName": "nora", "externalId": "ext-nora"})
    roled = scim.create_user_from_scim({"userName": "omar", "externalId": "ext-omar", "roles": [{"value": "viewer"}]})
    assert _scim_managed(pg_role_conn, bare["id"]) is False
    assert _scim_managed(pg_role_conn, roled["id"]) is True
