"""The 60 s setup-code grant (build check item 9): the setup page's code-authorised Enterprise database work opens
`store.write/read.setup_code` with the request's own grant, so `ctx.begin_setup_code` checks the proof; the grant is
checked before the root helper changes anything; no grant, a non-administrator one, one the database refuses and one
replayed from another request are refused (401 / 403, an `auth.denied` event); a signed-in user and Enterprise off keep
the path they had; a request the guard did not see is refused."""
from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from types import SimpleNamespace

import anyio
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import config, event_sink, setup_page, trusted
from spoolwarden.enterprise import scheduler, sessions
from spoolwarden.enterprise.store.errors import PermissionDenied
from spoolwarden.enterprise.store.types import PublicPolicyRow
from spoolwarden.setup_console import enterprise as enterprise_tab

GRANT = "gr_" + "k" * 43
GRANT_2 = "gr_" + "m" * 43
SID = "ses_1111222233334444"
UID = "usr_1111222233334444"
CODE = "12345678"
TRUST_TOKEN = "t" * 43                                   # trusted.TOKEN: 43 url-safe characters


def _hash(ref: str) -> bytes:
    return hashlib.sha256(ref.encode("utf-8")).digest()


class _FakeStore:
    """A store whose setup_code handles accept only the grant hashes in `valid`, and which records every handle."""

    def __init__(self, valid: set[bytes]):
        self.valid = valid
        self.opened: list[tuple[str, str, object]] = []      # (read|write, kind, argument)
        self.txs: list[object] = []
        self.pub = PublicPolicyRow(version=1, toggles_on=frozenset(("local_accounts", "setup_code_fallback")),
                                   admins_local_only=False, active_admin_exists=True)
        store = self

        class _Read:
            def public_policy(self):
                return store.pub

            @contextmanager
            def setup_code(self, grant_hash, client, *, consistency="fresh"):
                store.opened.append(("read", "setup_code", bytes(grant_hash)))
                tx = SimpleNamespace(kind="setup_code", read_only=True)
                store.txs.append(tx)
                yield tx, bytes(grant_hash) in store.valid

            @contextmanager
            def task(self, task, *, consistency="fresh"):
                store.opened.append(("read", "task", task))
                yield SimpleNamespace(kind="task")

            @contextmanager
            def helper(self):
                store.opened.append(("read", "helper", None))
                yield SimpleNamespace(kind="helper")

        class _Write:
            @contextmanager
            def setup_code(self, grant_hash, client):
                store.opened.append(("write", "setup_code", bytes(grant_hash)))
                if bytes(grant_hash) not in store.valid:
                    raise PermissionDenied("setup code grant rejected by ctx.begin_setup_code")
                tx = SimpleNamespace(kind="setup_code", context_kind="setup_code", read_only=False, events=[])
                tx.event = lambda kind, subject, actor, data=None, **kw: tx.events.append((kind, dict(data or {})))
                store.txs.append(tx)
                yield tx

            @contextmanager
            def task(self, task):
                store.opened.append(("write", "task", task))
                yield SimpleNamespace(kind="task")

            @contextmanager
            def helper(self):
                store.opened.append(("write", "helper", None))
                yield SimpleNamespace(kind="helper")

        self.read = _Read()
        self.write = _Write()

    def setup_code_opens(self, mode: str | None = None) -> list[tuple[str, str, object]]:
        return [o for o in self.opened if o[1] == "setup_code" and (mode is None or o[0] == mode)]

    def write_txs(self) -> list[object]:
        return [t for t in self.txs if not t.read_only]

    def other_handles(self) -> list[tuple[str, str, object]]:
        return [o for o in self.opened if o[1] in ("task", "helper")]


@pytest.fixture
def env(monkeypatch):
    """A setup page with Enterprise on, multi-user login off and the setup code set; the helper's `check` hands out
    the grants in `env.grants` in turn (`None`: a reply without a grant)."""
    state = SimpleNamespace(helper_calls=[], events=[], db=[], grants=[GRANT, GRANT, GRANT], admin_level=True)
    state.store = _FakeStore({_hash(GRANT)})

    def fake_helper(req):
        state.helper_calls.append(dict(req))
        if req.get("op") == "check":
            ref = state.grants.pop(0) if state.grants else None
            if ref is None:
                return {"ok": True}
            # an expiry already past on the service's clock: the database's own check is the one that counts
            return {"ok": True, "grant_ref": ref, "admin_level": state.admin_level, "expires_at": time.time() - 3600}
        if req.get("op") == "enterprise_mfa_reset":
            return {"ok": True, "user": {"id": UID}}
        return {"ok": True, "user": {"id": UID}, "users": [], "roles": [], "sessions": []}

    state.cfg = {"server_name": "Test Hub", "modules": {"server": True, "enterprise": True},
                 "web": {"lan": ["127.0.0.0/8"]}}
    monkeypatch.setattr(config, "load", lambda: state.cfg)
    monkeypatch.setattr("spoolwarden.setup_code.is_set", lambda: True)
    monkeypatch.setattr("spoolwarden.enterprise.policy.load_policy",
                        lambda: {"toggles": {"multiuser_login": False, "ldap_sso": True}, "network": {}, "ldap": {}})
    monkeypatch.setattr("spoolwarden.enterprise.policy.setup_code_fallback_break_glass", lambda: None)
    monkeypatch.setattr("spoolwarden.enterprise.store.get", lambda proc="service": state.store)
    from spoolwarden.enterprise.auth.types import Principal
    for mod in (setup_page, setup_page.app):
        monkeypatch.setattr(mod, "_setup_code_principal",
                        lambda admin_level: Principal.from_setup_code(bool(admin_level), {}))
    monkeypatch.setattr(enterprise_tab.demo, "is_on", lambda: False)
    monkeypatch.setattr(enterprise_tab.demo, "stop", lambda: None)

    from spoolwarden.enterprise.store.repos import lockout as lockout_repo
    from spoolwarden.enterprise.store.repos import ops as ops_repo
    from spoolwarden.enterprise.store.repos import sessions as sessions_repo
    from spoolwarden.enterprise.store.repos import users as users_repo
    state.revoke_raises = None
    state.raise_on = set()                                # empty: every recorded call raises `revoke_raises`

    def rec(name, result):
        def fn(tx, *args, **kwargs):
            if state.revoke_raises is not None and (not state.raise_on or name in state.raise_on):
                raise state.revoke_raises
            state.db.append((name, tx, args))
            return result
        return fn

    monkeypatch.setattr(sessions_repo, "revoke", rec("revoke", True))
    monkeypatch.setattr(sessions_repo, "revoke_user", rec("revoke_user", 1))
    monkeypatch.setattr(sessions_repo, "revocation_note", rec("revocation_note", None))
    monkeypatch.setattr(sessions_repo, "list_sessions", rec("list_sessions", []))
    monkeypatch.setattr(lockout_repo, "marker_delete_prefix", rec("marker_delete_prefix", 0))
    monkeypatch.setattr(lockout_repo, "account_markers_clear", rec("account_markers_clear", 0))
    monkeypatch.setattr(lockout_repo, "attempt_clear", rec("attempt_clear", 0))
    monkeypatch.setattr(users_repo, "get_by_id", rec("get_by_id", None))
    monkeypatch.setattr(ops_repo, "note_set", rec("note_set", None))
    # the LDAP sync's snapshot note goes through the ops repository in the caller's tx
    monkeypatch.setattr(ops_repo, "ldap_snapshot_get", rec("ldap_snapshot_get", None))
    monkeypatch.setattr(ops_repo, "ldap_snapshot_put", rec("ldap_snapshot_put", None))
    monkeypatch.setattr(ops_repo, "ldap_snapshot_clear", rec("ldap_snapshot_clear", None))

    # the events themselves go nowhere: a sink an earlier test in this worker left in force (a StoreSink) would
    # open its own maintenance handle on the fake store, which is not the change under test
    monkeypatch.setattr(event_sink, "_sink", event_sink.NullSink())
    real_emit = event_sink.emit

    def record_emit(kind, subject, data=None, **kw):
        state.events.append((kind, subject, data))
        return real_emit(kind, subject, data, **kw)

    monkeypatch.setattr(event_sink, "emit", record_emit)

    page = setup_page.SetupPage(helper=fake_helper, hosts=lambda: {"testserver", "localhost", "127.0.0.1"})
    monkeypatch.setattr(page, "_lan", lambda req: True)
    monkeypatch.setattr(page, "_host_ok", lambda req: True)
    monkeypatch.setattr(page, "_origin_ok", lambda req: True)
    table = [t for t in enterprise_tab.routes(page) if len(t) == 3]
    state.page = page
    state.app = Starlette(routes=[Route("/setup/api" + p, fn, methods=[m]) for p, fn, m in table])
    return state


def _denied(env) -> list:
    return [e for e in env.events if e[0] == "auth.denied" and (e[2] or {}).get("required") == "setup_code_grant"]


def _ops(env) -> list[str]:
    return [c.get("op") for c in env.helper_calls]


def _under_grant(env, names: tuple[str, ...]) -> None:
    """Every recorded database call of `names` ran in a setup_code write transaction, and no other handle opened."""
    calls = [c for c in env.db if c[0] in names]
    assert calls, f"none of {names} ran"
    for _name, tx, _args in calls:
        assert tx in env.store.write_txs()
    assert env.store.other_handles() == []


# the routes whose code-authorised database work runs under the grant, after a root helper op
# the route that still writes under the grant (the LDAP pass's one write transaction), for the grant mechanics
LDAP_ROUTE = "/setup/api/enterprise/ldap/sync"


def _ldap_change(monkeypatch) -> None:
    """The LDAP pass with a stand-in directory: its apply makes one recorded write in the transaction it is given."""
    from spoolwarden.enterprise.store.repos import sessions as sessions_repo

    def fake_apply(pol, got, *, confirm=False, expected_gone=None, tx=None, credential=None):
        sessions_repo.revoke(tx, SID)
        return {"checked": 1, "gone": 0, "disabled": 0, "stopped": False, "removed": 0, "gone_ids": []}

    monkeypatch.setattr(scheduler, "ldap_sync_check", lambda pol, *, credential=None: [])
    monkeypatch.setattr(scheduler, "ldap_sync_apply", fake_apply)

# account changes: the whole change (sessions, unlock, event) is the root helper op's one transaction, so the route
# checks the grant and opens no write of its own (delegated administration writes: no second write per account)
ACCOUNT_ROUTES = [
    ("sessions_revoke", f"/setup/api/enterprise/sessions/{SID}/revoke", {}, "session_seals_drop"),
    ("users_update", f"/setup/api/enterprise/users/{UID}", {"active": False}, "enterprise_user_op"),
    ("users_password", f"/setup/api/enterprise/users/{UID}/password", {"password": "Zx9-long-pass-word-77"},
     "enterprise_user_op"),
    ("users_delete", f"/setup/api/enterprise/users/{UID}/delete", {}, "enterprise_user_op"),
    ("users_reset_mfa", f"/setup/api/enterprise/users/{UID}/reset-mfa", {}, "enterprise_mfa_reset"),
]


def test_code_authorised_change_runs_under_the_setup_code_handle(env, monkeypatch):
    _ldap_change(monkeypatch)
    with TestClient(env.app) as client:
        r = client.post(LDAP_ROUTE, json={"code": CODE})
    assert r.status_code == 200, r.text
    db_calls = ("revoke",)
    # checked once on the read handle before the helper op, then the change on the write handle; both with this grant
    assert env.store.setup_code_opens("read") == [("read", "setup_code", _hash(GRANT))]
    assert env.store.setup_code_opens("write") == [("write", "setup_code", _hash(GRANT))]
    _under_grant(env, db_calls)
    assert not _denied(env)


@pytest.mark.parametrize("name,path,extra,helper_op", ACCOUNT_ROUTES, ids=[r[0] for r in ACCOUNT_ROUTES])
def test_an_account_change_is_the_helper_ops_alone(env, name, path, extra, helper_op):
    """The grant is checked on the read handle before the helper op; the helper op then makes the whole change
    (sessions, unlock, its one event) in its own transaction: the route writes nothing beside it."""
    with TestClient(env.app) as client:
        r = client.post(path, json={"code": CODE, **extra})
    assert r.status_code == 200, r.text
    assert _ops(env).count(helper_op) == 1
    reads = env.store.setup_code_opens("read")
    assert reads and all(o == ("read", "setup_code", _hash(GRANT)) for o in reads)
    assert env.store.setup_code_opens("write") == []
    writes = {"revoke", "revoke_user", "revocation_note", "marker_delete_prefix", "account_markers_clear",
              "attempt_clear", "note_set"}
    assert not [c for c in env.db if c[0] in writes] and env.store.other_handles() == []
    assert not [e for e in env.events if e[0] == "enterprise.user_changed"]
    assert not _denied(env)


@pytest.mark.parametrize("name,path,extra,helper_op", ACCOUNT_ROUTES, ids=[r[0] for r in ACCOUNT_ROUTES])
def test_a_refused_grant_stops_an_account_change_before_the_helper(env, name, path, extra, helper_op):
    env.store.valid = set()
    with TestClient(env.app) as client:
        r = client.post(path, json={"code": CODE, **extra})
    assert r.status_code == 401
    assert helper_op not in _ops(env)
    assert env.db == [] and env.store.setup_code_opens("write") == []


def test_non_admin_grant_stops_before_the_helper(env):
    env.admin_level = False
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/users/{UID}/delete", json={"code": CODE})
    assert r.status_code == 401
    assert "enterprise_user_op" not in _ops(env)
    assert env.store.setup_code_opens() == []
    assert len(_denied(env)) == 1


def test_database_refusal_inside_the_change_is_403_with_an_event(env, monkeypatch):
    _ldap_change(monkeypatch)
    env.revoke_raises = PermissionDenied("not permitted")
    env.raise_on = {"revoke"}
    with TestClient(env.app) as client:
        r = client.post(LDAP_ROUTE, json={"code": CODE})
    assert r.status_code == 403
    assert r.json().get("field") == "code"
    assert len(_denied(env)) == 1


def test_no_grant_is_refused(env):
    env.grants = [None]                                   # the helper accepted the code but issued no grant
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": CODE})
    assert r.status_code == 401
    assert "session_seals_drop" not in _ops(env)
    assert env.db == []
    assert env.store.setup_code_opens() == []
    assert env.store.other_handles() == []               # no silent fallback to another handle
    assert len(_denied(env)) == 1


def test_service_clock_expiry_is_not_used(env):
    # the helper's expires_at is an hour past on this clock, yet the database accepts the grant: the change runs
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": CODE})
    assert r.status_code == 200, r.text
    assert not _denied(env)


def test_code_authorised_read_runs_under_the_setup_code_read_handle(env):
    with TestClient(env.app) as client:
        r = client.get("/setup/api/enterprise/sessions", headers={"X-Setup-Code": CODE})
    assert r.status_code == 200, r.text
    reads = env.store.setup_code_opens("read")
    assert reads and all(o[2] == _hash(GRANT) for o in reads)
    listed = [c for c in env.db if c[0] == "list_sessions"]
    assert len(listed) == 1 and listed[0][1].kind == "setup_code" and listed[0][1].read_only
    assert env.store.other_handles() == []


def test_multi_user_fallback_branch_uses_the_grant(env, monkeypatch):
    _ldap_change(monkeypatch)
    env.store.pub = PublicPolicyRow(version=1, toggles_on=frozenset(("multiuser_login", "setup_code_fallback",
                                                                     "local_accounts")),
                                    admins_local_only=False, active_admin_exists=False)   # fallback in effect
    with TestClient(env.app) as client:
        r1 = client.get("/setup/api/enterprise/sessions", headers={"X-Setup-Code": CODE})
        r2 = client.post(LDAP_ROUTE, json={"code": CODE})
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert [c for c in env.db if c[0] == "list_sessions"][0][1].kind == "setup_code"
    _under_grant(env, ("revoke",))
    assert not _denied(env)


def test_trusted_computer_cookie_path_uses_the_grant(env, monkeypatch):
    _ldap_change(monkeypatch)
    with TestClient(env.app) as client:
        client.cookies.set(trusted.COOKIE, TRUST_TOKEN)
        r = client.post(LDAP_ROUTE, json={})
    assert r.status_code == 200, r.text
    checks = [c for c in env.helper_calls if c.get("op") == "check"]
    assert checks and checks[0]["code"] == trusted.PREFIX + TRUST_TOKEN
    assert env.store.setup_code_opens("write") == [("write", "setup_code", _hash(GRANT))]
    _under_grant(env, ("revoke",))


def test_grant_does_not_carry_over_to_a_second_request(env, monkeypatch):
    # request 1 gets GRANT; request 2's check issues none (as under break-glass) while GRANT is still live in the
    # database: request 2 must not run on request 1's grant
    env.grants = [GRANT, None]
    _ldap_change(monkeypatch)
    with TestClient(env.app) as client:
        r1 = client.post(LDAP_ROUTE, json={"code": CODE})
        r2 = client.post(LDAP_ROUTE, json={"code": CODE})
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 401
    assert len([c for c in env.db if c[0] == "revoke"]) == 1
    assert len(env.store.setup_code_opens("write")) == 1
    assert len(_denied(env)) == 1
    assert setup_page.current_setup_code_grant() == ""


def test_each_request_uses_its_own_grant(env, monkeypatch):
    env.grants = [GRANT, GRANT_2]
    env.store.valid = {_hash(GRANT), _hash(GRANT_2)}
    _ldap_change(monkeypatch)
    with TestClient(env.app) as client:
        assert client.post(LDAP_ROUTE, json={"code": CODE}).status_code == 200
        assert client.post(LDAP_ROUTE, json={"code": CODE}).status_code == 200
    assert [o[2] for o in env.store.setup_code_opens("write")] == [_hash(GRANT), _hash(GRANT_2)]


def test_ldap_sync_route_checks_outside_the_transaction_then_applies_under_the_grant(env, monkeypatch):
    seen: dict[str, object] = {}
    checked = [({"id": UID, "username": "dora"}, None)]

    def fake_check(pol, *, credential=None):
        seen["opens_during_check"] = list(env.store.setup_code_opens())
        seen["check_credential"] = credential
        return checked

    def fake_apply(pol, got, *, confirm=False, expected_gone=None, tx=None, credential=None):
        seen["checked"] = got
        seen["tx"] = tx
        seen["apply_credential"] = credential
        return {"checked": 1, "gone": 1, "disabled": 0, "stopped": False, "removed": 1, "gone_ids": [UID]}

    monkeypatch.setattr(scheduler, "ldap_sync_check", fake_check)
    monkeypatch.setattr(scheduler, "ldap_sync_apply", fake_apply)
    with TestClient(env.app) as client:
        r = client.post("/setup/api/enterprise/ldap/sync", json={"code": CODE})
    assert r.status_code == 200, r.text
    assert seen["opens_during_check"] == []               # no transaction open while the directory is asked
    assert seen["checked"] is checked
    assert seen["tx"] is env.store.write_txs()[0]
    assert isinstance(seen["check_credential"], dict) and seen["check_credential"].get("code") == CODE
    assert seen["apply_credential"] == seen["check_credential"]
    # the grant is checked (read) after the directory phase, then the one write transaction opens
    assert [o[0] for o in env.store.setup_code_opens()] == ["read", "write"]


def test_ldap_sync_route_refuses_when_the_grant_lapsed_during_the_checks(env, monkeypatch):
    applied: list[object] = []

    def fake_check(pol, *, credential=None):
        env.store.valid = set()                           # the 60 s ran out while the directory answered
        return []

    monkeypatch.setattr(scheduler, "ldap_sync_check", fake_check)
    monkeypatch.setattr(scheduler, "ldap_sync_apply", lambda *a, **kw: applied.append(kw.get("tx")))
    with TestClient(env.app) as client:
        r = client.post("/setup/api/enterprise/ldap/sync", json={"code": CODE})
    assert r.status_code == 401
    assert applied == []
    assert env.store.setup_code_opens("write") == []
    assert len(_denied(env)) == 1


def _ldap_user(uid: str, name: str, role: str = "viewer") -> dict:
    return {
        "id": uid,
        "username": name,
        "source": "ldap",
        "issuer": "ldap:dc.example.test",
        "subject": f"uid={name},dc=example,dc=test",
        "active": True,
        "role": role,
    }


POL = {"toggles": {"ldap_sso": True}, "ldap": {}}


def test_ldap_sync_apply_writes_in_the_given_tx(env, monkeypatch):
    from spoolwarden.enterprise.auth import helper_client

    dora = _ldap_user(UID, "dora")
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(scheduler.users, "get_user", lambda uid, **kw: dora if uid == UID else None)
    monkeypatch.setattr(scheduler.users, "update_user", lambda *a, **kw: None)
    tx = SimpleNamespace(kind="setup_code", read_only=False)
    res = scheduler.ldap_sync_apply(POL, [(dora, None)], tx=tx)
    assert res["removed"] == 1
    names = {c[0] for c in env.db if c[1] is tx}
    assert {"revocation_note", "account_markers_clear", "revoke_user"} <= names     # the account's own markers
    # the pass's snapshot is a typed row (`ops.ldap_sync_snapshot`, written or cleared), no longer an ops note
    assert names & {"ldap_snapshot_put", "ldap_snapshot_clear"}
    assert env.store.other_handles() == []


def test_ldap_sync_apply_records_a_user_error_and_goes_on(env, monkeypatch, caplog):
    from spoolwarden.enterprise.auth import helper_client

    a = _ldap_user("usr_aaaa", "anna")
    b = _ldap_user("usr_bbbb", "bert")
    by_id = {"usr_aaaa": a, "usr_bbbb": b}
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(scheduler.users, "get_user", lambda uid, **kw: by_id.get(uid))
    monkeypatch.setattr(scheduler.users, "update_user", lambda *x, **kw: None)
    monkeypatch.setattr(scheduler.rbac, "get_role", lambda role, **kw: {"id": role})

    def is_admin_role(role):
        if role == "boom":
            raise RuntimeError("role lookup failed")
        return False

    monkeypatch.setattr(scheduler.rbac, "is_admin_role", is_admin_role)
    tx = SimpleNamespace(kind="setup_code", read_only=False)
    pol = {"toggles": {"ldap_sso": True}, "ldap": {"group_map": {"boom-grp": "boom"}}}
    checked = [(a, {"active": True, "groups": ["boom-grp"]}), (b, None)]
    res = scheduler.ldap_sync_apply(pol, checked, tx=tx)
    assert res["removed"] == 1
    assert "usr_aaaa" in caplog.text and "role lookup failed" in caplog.text
    failed = [e[1]["id"] for e in env.events if e[0] == "enterprise.user_changed"
              and (e[2] or {}).get("action") == "ldap_sync_apply_failed"]
    assert failed == ["anna"]
    # apply_ldap_changes catches per-user role errors and returns result='failed', so ldap_sync_apply
    # revokes that user's sessions as well (fail-safe) and continues processing bert (usr_bbbb).
    assert [c[2] for c in env.db if c[0] == "revoke_user" and c[1] is tx] == [("usr_aaaa",), ("usr_bbbb",)]


def test_ldap_sync_apply_after_a_database_error_goes_on_and_raises_at_the_end(env, monkeypatch):
    from spoolwarden.enterprise.auth import helper_client

    a = _ldap_user("usr_aaaa", "anna")
    b = _ldap_user("usr_bbbb", "bert")
    by_id = {"usr_aaaa": a, "usr_bbbb": b}
    updated: list[str] = []
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(scheduler.users, "get_user", lambda uid, **kw: by_id.get(uid))
    monkeypatch.setattr(scheduler.users, "update_user", lambda uid, **kw: updated.append(uid))
    env.revoke_raises = PermissionDenied("not permitted")
    env.raise_on = {"revocation_note"}                    # the first in-tx revocation fails; the snapshot write before it works
    tx = SimpleNamespace(kind="setup_code", read_only=False)
    with pytest.raises(PermissionDenied):
        # one entry gone, one disabled: within the share guard, so both are applied
        scheduler.ldap_sync_apply(POL, [(a, None), (b, {"active": False})], tx=tx)
    assert updated == ["usr_aaaa", "usr_bbbb"]            # both users processed (update_user commits on its own)
    failed = [e[1]["id"] for e in env.events if e[0] == "enterprise.user_changed"
              and (e[2] or {}).get("action") == "ldap_sync_apply_failed"]
    assert failed == ["anna", "bert"]
    assert len([c for c in env.db if c[0] == "revocation_note"]) == 0


@pytest.mark.parametrize("with_tx", [False, True], ids=["cli_or_scheduler", "page_under_grant"])
def test_ldap_sync_confirm_without_a_snapshot_stops(env, monkeypatch, with_tx):
    a = _ldap_user("usr_aaaa", "anna")
    b = _ldap_user("usr_bbbb", "bert")
    updated: list[str] = []
    saved: list[list[str]] = []
    monkeypatch.setattr(scheduler.users, "update_user", lambda uid, **kw: updated.append(uid))
    monkeypatch.setattr(scheduler, "_load_gone_snapshot", lambda **kw: None)          # nothing stored
    monkeypatch.setattr(scheduler, "_save_gone_snapshot", lambda ids, **kw: saved.append(list(ids)))
    tx = SimpleNamespace(kind="setup_code", read_only=False) if with_tx else None
    res = scheduler.ldap_sync_apply(POL, [(a, None), (b, None)], confirm=True, tx=tx)   # 2 of 2 gone: over the share
    assert res["stopped"] is True and res["removed"] == 0
    assert updated == []                                  # never removed without comparison
    assert [c for c in env.db if c[0] in ("revocation_note", "revoke_user")] == []
    # this pass becomes the snapshot a later confirm checks, each account with the kind of change held for it
    assert saved == [["gone:usr_aaaa", "gone:usr_bbbb"]]
    actions = [(e[2] or {}).get("action") for e in env.events if e[0] == "enterprise.sso_changed"]
    assert actions == ["sync_stopped_no_snapshot:2/2"]


def test_ldap_sync_pass_without_tx_is_check_then_apply(env, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(scheduler, "ldap_sync_check", lambda pol: calls.append(("check",)) or [])
    monkeypatch.setattr(scheduler, "ldap_sync_apply",
                        lambda pol, checked, **kw: calls.append(("apply", checked, kw.get("tx"))) or {"checked": 0})
    scheduler.ldap_sync_pass(POL, confirm=True)
    assert calls == [("check",), ("apply", [], None)]


def test_request_outside_the_guard_is_refused(env):
    req = SimpleNamespace(state=SimpleNamespace(), scope={"path": "/x"}, method="POST", client=None)
    called: list[object] = []

    async def run():
        return await env.page.code_tx(req, lambda tx: called.append(tx))

    with pytest.raises(setup_page.Refused) as exc:
        anyio.run(run)
    assert exc.value.status == 401
    assert called == []
    assert len(_denied(env)) == 1


def test_enterprise_off_keeps_the_old_path(env):
    req = SimpleNamespace(state=SimpleNamespace(enterprise_on=False), scope={"path": "/x"}, method="POST")
    seen: list[object] = []

    async def run():
        return await env.page.code_tx(req, lambda tx: seen.append(tx) or "done")

    assert anyio.run(run) == "done"
    assert seen == [None]
    assert env.store.setup_code_opens() == []
    assert not _denied(env)


def test_signed_in_user_keeps_the_old_path(env):
    req = SimpleNamespace(state=SimpleNamespace(enterprise_on=True, enterprise_user={"id": UID, "role": "administrator"}),
                          scope={"path": "/x"}, method="POST")
    seen: list[object] = []

    async def run():
        return await env.page.code_tx(req, lambda tx: seen.append(tx))

    anyio.run(run)
    assert seen == [None]
    assert env.store.setup_code_opens() == []


def test_run_under_setup_code_grant_refuses_an_empty_reference(env):
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant("", lambda tx: None)
    assert env.store.setup_code_opens() == []


def test_sessions_revoke_with_tx_uses_only_that_tx(env):
    tx = SimpleNamespace(kind="setup_code")
    assert sessions.revoke_session(SID, tx=tx) is True
    assert [c[:2] for c in env.db] == [("revoke", tx)]
    assert env.store.opened == []


# ---------------------------------------------------------------- against PostgreSQL


CLIENT = "127.0.0.1"           # the client key the grants below are issued to


def _issue(pg_store, ref: str, *, admin_level: bool = True, ttl_s: int = 60) -> None:
    from spoolwarden.enterprise.store import repos
    with pg_store["helper"].write.helper() as tx:
        repos.sessions.code_grant_issue(tx, ref_hash=_hash(ref), client=CLIENT, admin_level=admin_level,
                                        ttl_s=ttl_s)


def test_pg_grant_opens_setup_code_context_and_expires(pg_store):
    ref = "gr_pg_" + "a" * 40
    _issue(pg_store, ref, ttl_s=1)

    def probe(tx):
        tx.cur.execute("SELECT ctx.kind(), ctx.is_admin()")
        return tuple(tx.cur.fetchone())

    assert setup_page.run_under_setup_code_grant(ref, probe, write=False, client=CLIENT) == ("setup_code", True)
    # the grant opens only for the client it was issued to
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant(ref, probe, write=False, client="10.9.9.9")
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant(ref, lambda tx: None, client="10.9.9.9")
    # a code-authorised write really runs under the setup_code context: api.session_revoke admits it as admin
    assert setup_page.run_under_setup_code_grant(
        ref, lambda tx: sessions.revoke_session("ses_none000000000000", tx=tx), client=CLIENT) is False
    time.sleep(1.5)
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant(ref, probe, write=False, client=CLIENT)
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant(ref, lambda tx: None, client=CLIENT)


def test_pg_unknown_grant_and_non_admin_grant(pg_store):
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant("gr_never_issued_" + "b" * 30, lambda tx: None, client=CLIENT)
    ref = "gr_pg_noadmin_" + "c" * 32
    _issue(pg_store, ref, admin_level=False)
    # the grant opens, but a non-administrator setup-code context may not revoke sessions: refused in the database
    with pytest.raises(PermissionDenied):
        setup_page.run_under_setup_code_grant(ref, lambda tx: sessions.revoke_session("ses_none000000000000", tx=tx),
                                              client=CLIENT)
