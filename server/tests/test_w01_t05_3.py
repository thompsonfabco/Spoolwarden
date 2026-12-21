"""T05-3: each change of the moved stores is made by the actor and inside the scope it was checked for.

The check of the right or the pairing is read again inside the write transaction that makes the change. Each case
takes the right away between the first check and the write (a hook at the start of the write transaction) and expects
a refusal and no changed row."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import moved_store
from spoolwarden.enterprise.store import handles

HOST = "hooks.example.com"  # the allowlisted receiver host of the webhook cases
POOL = "pool-1"  # the pool of the webhook cases' one printer


def at_next_write(monkeypatch, action) -> None:
    """Run `action` once, at the start of the next write transaction, before that transaction reads anything."""
    original = handles.WriteHandle._open_write_tx
    armed = [action]  # emptied when the hook has run

    @contextlib.contextmanager
    def hooked(self, *, context_kind):
        if armed:
            armed.pop()()
        with original(self, context_kind=context_kind) as got:
            yield got

    monkeypatch.setattr(handles.WriteHandle, "_open_write_tx", hooked)


def count(sql: str, *args) -> int:
    with moved_store.read() as tx:
        tx.cur.execute(sql, args)
        return int(tx.cur.fetchone()[0])


# ---- F1: print management webhooks (create, revoke, replay)

@pytest.fixture
def webhook_api(moved_pg, pg_role_conn, monkeypatch):
    """A signed-in administrator, one printer in POOL, the webhooks extension on, HOST allowlisted."""
    from test_print_management_ownership import _login
    from spoolwarden.plugins.print_management import service, webhooks

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        user_id, token = _login(cur, "t05-admin", "administrator")
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,pool_id,registry_generation,revision,"
                  "config_digest) VALUES(%s,%s,%s,1,1,%s)", ("t05-printer", user_id, POOL, "a" * 64))
    monkeypatch.setattr(service, "capability_configured", lambda cap: cap == "webhooks")
    monkeypatch.setattr(service, "require_capability", lambda cap, during_drain=False: {})
    webhooks.set_egress_allowlist([HOST])
    sent: list[str] = []  # the URLs a send was made to
    monkeypatch.setattr(webhooks, "_default_sender", lambda url, headers, body: sent.append(url) or 200)
    return SimpleNamespace(root=pg_role_conn("postgres", autocommit=True), user=user_id, token=token, sent=sent)


def call(api, method: str, path: str, body: dict | None = None, sub_id: str | None = None):
    from spoolwarden.plugins.print_management import webhooks_api

    request = SimpleNamespace(
        method=method, url=SimpleNamespace(path=path), path_params={"id": sub_id} if sub_id else {},
        state=SimpleNamespace(token=api.token, user={"id": api.user, "type": "user"}, client_ip="127.0.0.1",
                              mtls_verified=False),
        client=SimpleNamespace(host="127.0.0.1"))
    return webhooks_api._handle_sync(request, json.dumps(body).encode("utf-8") if body is not None else b"")


def create(api):
    return call(api, "POST", "/api/production/v1/webhooks",
                {"url": f"https://{HOST}/wh", "event_kinds": ["job.held"], "pool_id": POOL})


def sign_out(api):
    return lambda: api.root.execute("DELETE FROM auth.session WHERE user_id = %s", (api.user,))


def pool_gone(api):
    return lambda: api.root.execute("DELETE FROM production.printer_profile WHERE pool_id = %s", (POOL,))


def test_f1_a_session_and_scope_that_hold_create_a_subscription(webhook_api):
    made = create(webhook_api)
    assert made.status_code == 201, made.body
    assert count("SELECT count(*) FROM delivery.pm_webhook_subscription") == 1


@pytest.mark.parametrize("take_away,status", [(sign_out, 403), (pool_gone, 404)])
def test_f1_create_refused_when_the_right_goes_before_the_write(webhook_api, monkeypatch, take_away, status):
    at_next_write(monkeypatch, take_away(webhook_api))
    refused = create(webhook_api)
    assert refused.status_code == status, refused.body
    assert count("SELECT count(*) FROM delivery.pm_webhook_subscription") == 0
    assert count("SELECT count(*) FROM ops.sealed_secret WHERE store = 'O42'") == 0


def test_f1_revoke_refused_when_the_session_ends_before_the_write(webhook_api, monkeypatch):
    sub = json.loads(create(webhook_api).body)
    at_next_write(monkeypatch, sign_out(webhook_api))
    refused = call(webhook_api, "DELETE", f"/api/production/v1/webhooks/{sub['id']}", sub_id=sub["id"])
    assert refused.status_code == 403, refused.body
    assert count("SELECT count(*) FROM delivery.pm_webhook_subscription WHERE revoked_at IS NULL") == 1
    assert count("SELECT count(*) FROM ops.sealed_secret WHERE store = 'O42' AND key = %s", sub["id"]) == 1


def test_f1_replay_refused_when_the_session_ends_before_the_write(webhook_api, monkeypatch):
    from spoolwarden.plugins.print_management import webhooks

    sub = json.loads(create(webhook_api).body)
    [queued] = webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": webhook_api.user,
                                              "project_key": "default", "pool_id": POOL, "idempotency_key": "evt-1"})
    at_next_write(monkeypatch, sign_out(webhook_api))
    refused = call(webhook_api, "POST", f"/api/production/v1/webhooks/{sub['id']}/replay",
                   {"delivery_id": queued["delivery_id"]}, sub_id=sub["id"])
    assert refused.status_code == 403, refused.body
    assert webhook_api.sent == []
    assert count("SELECT count(*) FROM delivery.pm_webhook_delivery WHERE delivery_id = %s AND lease_until IS NULL",
                 queued["delivery_id"]) == 1
