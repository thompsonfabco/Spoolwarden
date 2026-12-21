"""Regression tests for the webhook store and API rows of maintenance release 0.8.2 (print management webhooks)."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden.plugins.print_management import webhooks


@pytest.fixture
def isolated_webhook_state(tmp_path, monkeypatch):
    """Point the webhook store at a private state folder."""
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(state=tmp_path, etc=tmp_path / "etc", web=tmp_path / "web", backups=tmp_path / "backups"))
    webhooks.set_egress_allowlist(["hooks.example.com"])
    return tmp_path


def _new_sub(owner: str = "usr_1", **kw):
    """Create one subscription on the isolated store."""
    return webhooks.create_subscription(
        owner_id=owner, url="https://hooks.example.com/wh", event_kinds=["job.held"], **kw
    )


def test_x0017_corrupt_state_is_kept_and_reported_not_reset(isolated_webhook_state):
    sub = _new_sub()
    store = isolated_webhook_state / "print-management" / "webhooks.json"
    good = store.read_bytes()
    store.write_bytes(good[: len(good) // 2])  # a torn file
    torn = store.read_bytes()
    with pytest.raises(webhooks.WebhookError):
        _new_sub(project_key="p2")
    with pytest.raises(webhooks.WebhookError):
        webhooks.deliver_pending(sender=lambda *_a: 200)
    with pytest.raises(webhooks.WebhookError):
        webhooks.list_subscriptions("usr_1")
    assert store.read_bytes() == torn  # nothing replaced it with an empty store
    store.write_bytes(good)  # recovery by the operator
    assert [s["id"] for s in webhooks.list_subscriptions("usr_1")] == [sub["id"]]


def test_x0017_non_object_state_is_reported(isolated_webhook_state):
    store = isolated_webhook_state / "print-management" / "webhooks.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("[]", encoding="utf-8")
    with pytest.raises(webhooks.WebhookError):
        webhooks.list_subscriptions("usr_1")
    assert store.read_text(encoding="utf-8") == "[]"


def test_x0018_short_writes_are_completed(isolated_webhook_state, monkeypatch):
    real_write = os.write

    def _short(fd, data):
        """Write at most 5 bytes per call, like a nearly full disk."""
        return real_write(fd, bytes(data[:5]))

    with monkeypatch.context() as patched:
        patched.setattr(os, "write", _short)
        sub = _new_sub()
    assert [s["id"] for s in webhooks.list_subscriptions("usr_1")] == [sub["id"]]


def test_x0018_a_stalled_write_fails_and_keeps_the_old_state(isolated_webhook_state, monkeypatch):
    sub = _new_sub()
    store = isolated_webhook_state / "print-management" / "webhooks.json"
    before = store.read_bytes()
    with monkeypatch.context() as patched:
        patched.setattr(os, "write", lambda _fd, _data: 0)
        with pytest.raises(OSError):
            _new_sub(project_key="p2")
    assert store.read_bytes() == before
    assert not [p for p in store.parent.iterdir() if p.name.endswith(".tmp")]
    assert [s["id"] for s in webhooks.list_subscriptions("usr_1")] == [sub["id"]]


def _queue_one(owner: str = "usr_1"):
    """Subscribe, enqueue one event and return (subscription, delivery id)."""
    sub = _new_sub(owner)
    made = webhooks.enqueue_scoped_event(
        {"event_kind": "job.held", "owner_id": owner, "idempotency_key": "evt-1", "payload": {}}
    )
    return sub, made[0]["delivery_id"]


class _SlowSender:
    """Sender that parks inside the send until released, and counts every send."""

    def __init__(self):
        self.calls = 0  # sends started
        self.entered = threading.Event()  # set once the first send is in flight
        self.release = threading.Event()  # lets the parked send finish

    def __call__(self, _url, _headers, _body):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(10)
        return 200


def test_x0019_two_pumps_send_a_due_delivery_once(isolated_webhook_state):
    _queue_one()
    slow = _SlowSender()
    first = {}
    pump = threading.Thread(target=lambda: first.update(webhooks.deliver_pending(sender=slow)))
    pump.start()
    assert slow.entered.wait(10)
    second = webhooks.deliver_pending(sender=slow)  # a second worker while the first send is in flight
    slow.release.set()
    pump.join(10)
    assert slow.calls == 1
    assert second["delivered"] == 0
    assert first["delivered"] == 1


def test_x0019_a_crashed_claim_expires(isolated_webhook_state):
    _queue_one()
    state = webhooks._load_state()
    state["queue"][0]["claim_until"] = time.time() + 5  # a sender that died mid-send
    webhooks._save_state(state)
    seen = []
    assert webhooks.deliver_pending(sender=lambda *_a: seen.append(1) or 200)["delivered"] == 0
    later = time.time() + webhooks.CLAIM_LEASE_S + 60
    assert webhooks.deliver_pending(sender=lambda *_a: seen.append(1) or 200, now=later)["delivered"] == 1
    assert len(seen) == 1


def test_x0144_concurrent_replays_send_once_and_both_see_a_result(isolated_webhook_state):
    sub, delivery_id = _queue_one()
    slow = _SlowSender()
    first = {}
    replay = threading.Thread(
        target=lambda: first.update(webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=slow))
    )
    replay.start()
    assert slow.entered.wait(10)
    second = webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=slow)  # no 404, no second send
    slow.release.set()
    replay.join(10)
    assert slow.calls == 1
    assert first["status"] == "delivered"
    assert second["status"] == "in_flight"
    assert second["idempotency_key"] == "evt-1"


def test_x0144_a_send_that_raises_releases_the_claim(isolated_webhook_state, monkeypatch):
    sub, delivery_id = _queue_one()
    real_validate = webhooks.validate_destination_url

    def _refuse(*_a, **_k):
        raise webhooks.WebhookValidationError("destination refused")

    with monkeypatch.context() as patched:
        patched.setattr(webhooks, "validate_destination_url", _refuse)
        with pytest.raises(webhooks.WebhookValidationError):
            webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=lambda *_a: 200)
    assert webhooks.validate_destination_url is real_validate
    again = webhooks.replay_delivery(sub["id"], delivery_id, "usr_1", sender=lambda *_a: 200)
    assert again["status"] == "delivered"


def _scoped_api(monkeypatch, visible_projects):
    """Wire the webhook API to stand-ins: one transaction object and a scope that covers only `visible_projects`."""
    from spoolwarden.enterprise.store.repos import production_gateway_clients
    from spoolwarden.plugins.print_management import service
    from spoolwarden.plugins.print_management.companion import auth as companion_auth

    monkeypatch.setattr(service, "capability_configured", lambda cap: cap == "webhooks")
    monkeypatch.setattr(service, "require_capability", lambda cap, during_drain=False: None)
    monkeypatch.setattr(
        companion_auth,
        "scoped_tx",
        lambda principal, *, action, min_level, op, callback, **_kw: callback(
            object(), {"actor_id": principal.principal_id}
        ),
    )
    monkeypatch.setattr(
        production_gateway_clients,
        "scope_match",
        lambda _tx, *, owner_id, project_key, pool_id=None: project_key in visible_projects,
    )
    return companion_auth


def _request(method: str, path: str, body: dict | None = None, user_id: str = "usr_1", path_params=None):
    """A minimal request for the webhook API handler."""
    import json as _json

    raw = _json.dumps(body).encode("utf-8") if body is not None else b""

    async def _body():
        return raw

    async def _stream():
        yield raw

    return SimpleNamespace(
        method=method,
        url=SimpleNamespace(path=path),
        path_params=path_params or {},
        headers={"content-length": str(len(raw)), "content-type": "application/json"},
        state=SimpleNamespace(token=f"tok_{user_id}", user={"id": user_id, "type": "user"}, client_ip="10.0.0.5", mtls_verified=False),
        client=SimpleNamespace(host="10.0.0.5"),
        body=_body,
        stream=_stream,
    )


def test_x0050_user_post_outside_the_project_scope_is_refused(isolated_webhook_state, monkeypatch):
    import asyncio
    import json as _json

    from spoolwarden.plugins.print_management import webhooks_api

    _scoped_api(monkeypatch, {"projA"})
    for project, want in (("projA", 201), ("projB", 403)):
        body = {"url": "https://hooks.example.com/x", "event_kinds": ["job.held"], "project_key": project}
        res = asyncio.run(webhooks_api.handle(_request("POST", "/api/production/v1/webhooks", body)))
        assert res.status_code == want, (project, res.status_code, res.body)
    assert [s["project_key"] for s in webhooks.list_subscriptions("usr_1")] == ["projA"]


def test_x0050_list_get_replay_and_revoke_hide_subscriptions_outside_the_scope(isolated_webhook_state, monkeypatch):
    import asyncio
    import json as _json

    from spoolwarden.plugins.print_management import webhooks_api

    _scoped_api(monkeypatch, {"projA"})
    mine = _new_sub(project_key="projA")
    foreign = _new_sub(project_key="projB")
    listed = asyncio.run(webhooks_api.handle(_request("GET", "/api/production/v1/webhooks")))
    assert [s["id"] for s in _json.loads(listed.body)["subscriptions"]] == [mine["id"]]
    got = asyncio.run(webhooks_api.handle(_request("GET", f"/webhooks/{foreign['id']}", path_params={"id": foreign["id"]})))
    assert got.status_code == 404
    got = asyncio.run(webhooks_api.handle(_request("GET", f"/webhooks/{mine['id']}", path_params={"id": mine["id"]})))
    assert got.status_code == 200
    replay = asyncio.run(webhooks_api.handle(_request(
        "POST", f"/webhooks/{foreign['id']}/replay", {"delivery_id": "whdel_x"}, path_params={"id": foreign["id"]}
    )))
    assert replay.status_code == 404
    gone = asyncio.run(webhooks_api.handle(_request("DELETE", f"/webhooks/{foreign['id']}", path_params={"id": foreign["id"]})))
    assert gone.status_code == 404
    assert webhooks.get_subscription(foreign["id"], "usr_1")["revoked_at"] is None


def test_x0050_service_account_is_held_to_its_allowed_projects(isolated_webhook_state, monkeypatch):
    from spoolwarden.plugins.print_management import webhooks_api

    companion_auth = _scoped_api(monkeypatch, {"projA", "projB"})
    monkeypatch.setattr(
        companion_auth,
        "resolve_companion_actor",
        lambda _tx, *, project=None, **_kw: {"actor_id": "usr_1"} if project == "projA" else None,
    )
    principal = companion_auth.PrincipalProof(
        token_hash=b"x", principal_kind="service_account", principal_id="sa_1", owner_id="usr_1", client_ip=None, mtls_verified=False
    )
    assert webhooks_api._sub_visible(object(), principal, "usr_1", {"project_key": "projA", "pool_id": "default"})
    assert not webhooks_api._sub_visible(object(), principal, "usr_1", {"project_key": "projB", "pool_id": "default"})


def test_x0050_only_the_service_roles_may_ask_the_scope_function(pg_db, pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.cursor() as cur:
        for role, granted in (("sw_service_r", True), ("sw_service_w", True), ("sw_web_r", False)):
            cur.execute(
                "SELECT has_function_privilege(%s, 'ctx.production_gateway_scope_match(text, text, text)', 'EXECUTE')",
                (role,),
            )
            assert cur.fetchone() == (granted,), role      # the web unit reads no production data
        cur.execute(
            "SELECT has_function_privilege('public', 'ctx.production_gateway_scope_match(text, text, text)', 'EXECUTE')"
        )
        assert cur.fetchone() == (False,)
