"""The 60 s setup-code grant (build check item 9): the setup page's code-authorised Enterprise database work opens
`store.write/read.setup_code` with the request's own grant, so `ctx.begin_setup_code` checks the proof; no grant, a
lapsed one, a reused one and one the database refuses are refused (401, an `auth.denied` event); a signed-in user and
Enterprise off keep the path they had."""
from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from filament_kit import config, event_sink, setup_page
from filament_kit.enterprise import sessions
from filament_kit.enterprise.store.errors import PermissionDenied
from filament_kit.enterprise.store.types import PublicPolicyRow
from filament_kit.setup_console import enterprise_tab

GRANT = "gr_" + "k" * 43
SID = "ses_1111222233334444"
UID = "usr_1111222233334444"


def _hash(ref: str) -> bytes:
    return hashlib.sha256(ref.encode("utf-8")).digest()


class _FakeStore:
    """A store whose setup_code handles accept only the grant hashes in `valid`, and which records every handle."""

    def __init__(self, valid: set[bytes], *, toggles: tuple[str, ...] = ("local_accounts", "setup_code_fallback")):
        self.valid = valid
        self.opened: list[tuple[str, str, object]] = []      # (read|write, kind, argument)
        self.txs: list[object] = []
        self.pub = PublicPolicyRow(version=1, toggles_on=frozenset(toggles), admins_local_only=False,
                                   active_admin_exists=True)
        store = self

        class _Read:
            def public_policy(self):
                return store.pub

            @contextmanager
            def setup_code(self, grant_hash, *, consistency="fresh"):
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
            def setup_code(self, grant_hash):
                store.opened.append(("write", "setup_code", bytes(grant_hash)))
                if bytes(grant_hash) not in store.valid:
                    raise PermissionDenied("setup code grant rejected by ctx.begin_setup_code")
                tx = SimpleNamespace(kind="setup_code", read_only=False)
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

    def setup_code_opens(self) -> list[tuple[str, str, object]]:
        return [o for o in self.opened if o[1] == "setup_code"]


@pytest.fixture
def env(monkeypatch):
    """A setup page with Enterprise on, multi-user login off and the setup code set; the helper's `check` hands out
    GRANT (or what `env.check_reply` says)."""
    state = SimpleNamespace(helper_calls=[], events=[], revoked=[], listed=[],
                            check_reply={"ok": True, "grant_ref": GRANT, "admin_level": True})
    state.store = _FakeStore({_hash(GRANT)})

    def fake_helper(req):
        state.helper_calls.append(dict(req))
        if req.get("op") == "check":
            reply = dict(state.check_reply)
            if "grant_ref" in reply and "expires_at" not in reply:
                reply["expires_at"] = time.time() + 60
            return reply
        return {"ok": True, "users": [], "roles": [], "sessions": []}

    monkeypatch.setattr(config, "load", lambda: {
        "server_name": "Test Hub",
        "modules": {"server": True, "enterprise": True},
        "web": {"lan": ["127.0.0.0/8"]},
    })
    monkeypatch.setattr("filament_kit.setup_code.is_set", lambda: True)
    monkeypatch.setattr("filament_kit.enterprise.policy.load_policy",
                        lambda: {"toggles": {"multiuser_login": False}, "network": {}})
    monkeypatch.setattr("filament_kit.enterprise.policy.setup_code_fallback_break_glass", lambda: None)
    monkeypatch.setattr("filament_kit.enterprise.store.get", lambda proc="service": state.store)
    from filament_kit.enterprise.auth.types import Principal
    monkeypatch.setattr(setup_page, "_setup_code_principal", lambda admin_level: Principal.from_setup_code(bool(admin_level), {}))
    monkeypatch.setattr(enterprise_tab.demo, "is_on", lambda: False)
    monkeypatch.setattr(enterprise_tab.demo, "stop", lambda: None)

    from filament_kit.enterprise.store.repos import sessions as sessions_repo
    monkeypatch.setattr(sessions_repo, "revoke", lambda tx, sid: state.revoked.append((tx, sid)) or True)
    monkeypatch.setattr(sessions_repo, "list_sessions",
                        lambda tx, user_id=None: state.listed.append(tx) or [])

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


def test_code_authorised_write_runs_under_the_setup_code_handle(env):
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": "12345678"})
    assert r.status_code == 200, r.text
    # ctx.begin_setup_code was opened once, with sha256 of this request's grant, on the write handle
    assert env.store.setup_code_opens() == [("write", "setup_code", _hash(GRANT))]
    # the revoke itself ran in that transaction, not under a task or the helper's roles
    assert len(env.revoked) == 1
    tx, sid = env.revoked[0]
    assert sid == SID and tx is env.store.txs[0] and tx.kind == "setup_code" and tx.read_only is False
    assert not [o for o in env.store.opened if o[1] in ("task", "helper")]
    assert not _denied(env)


def test_code_authorised_read_runs_under_the_setup_code_read_handle(env):
    with TestClient(env.app) as client:
        r = client.get("/setup/api/enterprise/sessions", headers={"X-Setup-Code": "12345678"})
    assert r.status_code == 200, r.text
    assert env.store.setup_code_opens() == [("read", "setup_code", _hash(GRANT))]
    assert env.listed == [env.store.txs[0]]


def test_grant_used_once_per_request_and_dropped_after_it(env):
    with TestClient(env.app) as client:
        r1 = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": "12345678"})
        assert setup_page.current_setup_code_grant() == ""
        r2 = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": "12345678"})
    assert r1.status_code == 200 and r2.status_code == 200
    checks = [c for c in env.helper_calls if c.get("op") == "check"]
    assert len(checks) == 2                               # each request asks the helper for its own grant
    assert len(env.store.setup_code_opens()) == 2         # and opens it for its own transaction only
    assert setup_page.current_setup_code_grant() == ""


def test_no_grant_is_refused(env):
    env.check_reply = {"ok": True}                        # the helper accepted the code but issued no grant
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": "12345678"})
    assert r.status_code == 401
    assert r.json().get("field") == "code"
    assert env.revoked == []
    assert env.store.setup_code_opens() == []
    assert not [o for o in env.store.opened if o[1] in ("task", "helper")]   # no silent fallback to another handle
    assert len(_denied(env)) == 1


def test_expired_grant_is_refused_before_the_database(env):
    env.check_reply = {"ok": True, "grant_ref": GRANT, "admin_level": True, "expires_at": time.time() - 1}
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": "12345678"})
    assert r.status_code == 401
    assert env.revoked == []
    assert env.store.setup_code_opens() == []
    assert len(_denied(env)) == 1


def test_grant_the_database_refuses_is_refused(env):
    env.store.valid = set()                               # lapsed in the database (or swept): begin_setup_code false
    with TestClient(env.app) as client:
        r = client.post(f"/setup/api/enterprise/sessions/{SID}/revoke", json={"code": "12345678"})
    assert r.status_code == 401
    assert env.store.setup_code_opens() == [("write", "setup_code", _hash(GRANT))]
    assert env.revoked == []
    assert len(_denied(env)) == 1


def test_grant_reused_outside_its_request_is_refused(env):
    seen: list[str] = []

    async def probe(request, body):
        seen.append(setup_page.current_setup_code_grant())
        return {"ok": True}

    app = Starlette(routes=[Route("/setup/api/enterprise/probe", env.page.guard(probe, write=True), methods=["POST"])])
    with TestClient(app) as client:
        assert client.post("/setup/api/enterprise/probe", json={"code": "12345678"}).status_code == 200
    assert seen == [GRANT]

    # a later caller holding the old reference (in request state, as a replay would) has no grant bound to it
    later = SimpleNamespace(state=SimpleNamespace(enterprise_on=True, enterprise_user=None,
                                                  setup_code_grant_ref=GRANT, setup_code_grant_expires_at=None),
                            scope={"path": "/setup/api/enterprise/probe"}, method="POST",
                            headers={}, client=SimpleNamespace(host="127.0.0.1"))
    called: list[object] = []

    async def run():
        return await env.page.code_tx(later, lambda tx: called.append(tx))

    import anyio
    with pytest.raises(setup_page.Refused) as exc:
        anyio.run(run)
    assert exc.value.status == 401
    assert called == []
    assert env.store.setup_code_opens() == []
    assert len(_denied(env)) == 1


def test_enterprise_off_keeps_the_old_path(env, monkeypatch):
    req = SimpleNamespace(state=SimpleNamespace(enterprise_on=False), scope={"path": "/x"}, method="POST")
    seen: list[object] = []

    import anyio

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

    import anyio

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
    assert env.revoked == [(tx, SID)]
    assert env.store.opened == []


# ---------------------------------------------------------------- against PostgreSQL


def _issue(pg_store, ref: str, *, admin_level: bool = True, ttl_s: int = 60) -> None:
    from filament_kit.enterprise.store import repos
    with pg_store["helper"].write.helper() as tx:
        repos.sessions.code_grant_issue(tx, ref_hash=_hash(ref), client="127.0.0.1", admin_level=admin_level,
                                        ttl_s=ttl_s)


def test_pg_grant_opens_setup_code_context_and_expires(pg_store):
    ref = "gr_pg_" + "a" * 40
    _issue(pg_store, ref, ttl_s=1)

    def probe(tx):
        tx.cur.execute("SELECT ctx.kind(), ctx.is_admin()")
        return tuple(tx.cur.fetchone())

    assert setup_page.run_under_setup_code_grant(ref, probe, write=False) == ("setup_code", True)
    # a code-authorised write really runs under the setup_code context: api.session_revoke admits it as admin
    assert setup_page.run_under_setup_code_grant(
        ref, lambda tx: sessions.revoke_session("ses_none000000000000", tx=tx)) is False
    time.sleep(1.5)
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant(ref, probe, write=False)
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant(ref, lambda tx: None)


def test_pg_unknown_grant_and_non_admin_grant(pg_store):
    with pytest.raises(setup_page.GrantRefused):
        setup_page.run_under_setup_code_grant("gr_never_issued_" + "b" * 30, lambda tx: None)
    ref = "gr_pg_noadmin_" + "c" * 32
    _issue(pg_store, ref, admin_level=False)
    # the grant opens, but a non-administrator setup-code context may not revoke sessions: refused in the database
    with pytest.raises(PermissionDenied):
        setup_page.run_under_setup_code_grant(ref, lambda tx: sessions.revoke_session("ses_none000000000000", tx=tx))
