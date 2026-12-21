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


def pool_seen(api, pool: str):
    """What the write role is told about `pool`, asked inside the signed-in person's own write transaction."""
    from spoolwarden.enterprise.store.repos import production_fleet
    from spoolwarden.plugins.print_management.companion import auth

    request = SimpleNamespace(
        state=SimpleNamespace(token=api.token, user={"id": api.user, "type": "user"}, client_ip="127.0.0.1",
                              mtls_verified=False),
        client=SimpleNamespace(host="127.0.0.1"))
    principal = auth.proof(request)    # no route right is asked for here: only the function's own checks decide
    with auth.store.get("service").write.user(principal.token_hash, expected_user_id=api.user) as (tx, _):
        return production_fleet.pool_visible(tx, pool)


def test_f1_the_write_role_sees_no_pool_of_another_person(webhook_api):
    from test_enterprise_pg_ctx_catalog_grants import _seed_user

    with webhook_api.root.transaction(), webhook_api.root.cursor() as cur:
        other = _seed_user(cur, "t05-other", "administrator")
    webhook_api.root.execute(
        "INSERT INTO production.printer_profile(printer_id,owner_id,pool_id,registry_generation,revision,"
        "config_digest) VALUES(%s,%s,%s,1,1,%s)", ("t05-other-printer", other, "pool-other", "b" * 64))
    assert pool_seen(webhook_api, POOL) is True
    assert pool_seen(webhook_api, "pool-other") is False


def test_f1_the_write_role_sees_no_pool_outside_the_callers_scope(webhook_api):
    assert pool_seen(webhook_api, POOL) is True
    webhook_api.root.execute("INSERT INTO production.scope_deployment(enabled) VALUES (true)"    # scoping on,
                             " ON CONFLICT (singleton) DO UPDATE SET enabled=true")    # and no membership for them
    assert pool_seen(webhook_api, POOL) is False


def test_f1_the_write_role_is_told_nothing_without_the_fleet_right(webhook_api):
    """A role change ends the account's sessions (0001 user_role_ends_sessions), so the person signs in again under
    the role without the right; ctx.begin_user asks for no grant, only a live session."""
    import hashlib
    from uuid import uuid4

    from spoolwarden.enterprise.store.errors import PermissionDenied

    assert pool_seen(webhook_api, POOL) is True
    webhook_api.root.execute("INSERT INTO policy.role(id,name) VALUES ('t05-none','T05 none')")    # no grant at all
    webhook_api.root.execute("UPDATE identity.app_user SET role_id='t05-none' WHERE id=%s", (webhook_api.user,))
    with pytest.raises(PermissionDenied):
        pool_seen(webhook_api, POOL)        # the session of the old role is gone
    token = "fks_" + uuid4().hex
    webhook_api.root.execute(
        "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
        "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) VALUES (sha256(%s),%s,'browser','web','local',"
        "ARRAY['pwd'],1,false,now(),now()+interval '1 hour',now()+interval '8 hours',1800,0)",
        (hashlib.sha256(token.encode()).digest(), webhook_api.user))
    assert pool_seen(SimpleNamespace(token=token, user=webhook_api.user), POOL) is None


def role_gone(api):
    return lambda: api.root.execute("UPDATE identity.app_user SET role_id = 'viewer' WHERE id = %s", (api.user,))


def scope_gone(monkeypatch):
    """From now on the caller's project and pool scope covers no subscription (as when a project is taken away)."""
    from spoolwarden.enterprise.store.repos import production_gateway_clients
    return lambda: monkeypatch.setattr(production_gateway_clients, "scope_match", lambda tx, **kw: False)


def queued_delivery(api) -> tuple[dict, dict]:
    from spoolwarden.plugins.print_management import webhooks
    sub = json.loads(create(api).body)
    [queued] = webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": api.user,
                                              "project_key": "default", "pool_id": POOL, "idempotency_key": "evt-1"})
    return sub, queued


def test_f1_create_refused_when_the_role_goes_before_the_write(webhook_api, monkeypatch):
    at_next_write(monkeypatch, role_gone(webhook_api))
    assert create(webhook_api).status_code == 403
    assert count("SELECT count(*) FROM delivery.pm_webhook_subscription") == 0


@pytest.mark.parametrize("take_away,status", [("role", 403), ("scope", 404)])
def test_f1_revoke_refused_when_the_role_or_scope_goes_before_the_write(webhook_api, monkeypatch, take_away, status):
    sub = json.loads(create(webhook_api).body)
    at_next_write(monkeypatch, role_gone(webhook_api) if take_away == "role" else scope_gone(monkeypatch))
    refused = call(webhook_api, "DELETE", f"/api/production/v1/webhooks/{sub['id']}", sub_id=sub["id"])
    assert refused.status_code == status, refused.body
    assert count("SELECT count(*) FROM delivery.pm_webhook_subscription WHERE revoked_at IS NULL") == 1


@pytest.mark.parametrize("take_away,status", [("role", 403), ("scope", 404)])
def test_f1_replay_refused_when_the_role_or_scope_goes_before_the_write(webhook_api, monkeypatch, take_away, status):
    sub, queued = queued_delivery(webhook_api)
    at_next_write(monkeypatch, role_gone(webhook_api) if take_away == "role" else scope_gone(monkeypatch))
    refused = call(webhook_api, "POST", f"/api/production/v1/webhooks/{sub['id']}/replay",
                   {"delivery_id": queued["delivery_id"]}, sub_id=sub["id"])
    assert refused.status_code == status, refused.body
    assert webhook_api.sent == []
    assert count("SELECT count(*) FROM delivery.pm_webhook_delivery WHERE delivery_id = %s AND lease_until IS NULL",
                 queued["delivery_id"]) == 1


# ---- F2: the web unit's routes (push subscriptions, connector sign-ins)

WEB_UNIT = "dev-t05-web"  # the web unit's paired device id in the F2 cases
PHONE = {"endpoint": "https://fcm.googleapis.com/fcm/send/t05", "keys": {"p256dh": "k1", "auth": "a1"}}  # a phone


@pytest.fixture
def web_unit(moved_pg, pg_role_conn, monkeypatch):
    """The web unit paired in the database, and a client that calls the push and connector routes as that unit."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.api import routes_oauth, routes_push, routes_web_station

    root = pg_role_conn("postgres", autocommit=True)
    root.execute("INSERT INTO devices.paired_device (device_id, name, token_hash, role, paired_at, claimed_at)"
                 " VALUES (%s, 'web', %s, 'web', now(), now())", (WEB_UNIT, "f" * 64))
    for module in (routes_push, routes_oauth, routes_web_station):    # the first check; the one in the write is real
        monkeypatch.setattr(module, "_device_kind", lambda d, scope: "web" if d == WEB_UNIT else "device")

    def as_unit(handler):
        async def inner(request):
            request.state.device = WEB_UNIT
            return await handler(request)
        return inner

    routes = [Route(s.path, as_unit(s.handler), methods=["POST"]) for s in (*routes_push.ROUTES, *routes_oauth.ROUTES,
                                                                *routes_web_station.ROUTES)]
    return SimpleNamespace(root=root, client=TestClient(Starlette(routes=routes)))


def unpair(unit):
    return lambda: unit.root.execute("DELETE FROM devices.paired_device WHERE device_id = %s", (WEB_UNIT,))


def add_phone(unit, session=None):
    from spoolwarden.web import push
    return unit.client.post(push.HUB_PATHS["add"], json={"subscription": PHONE, "session": session})


def test_f2_a_paired_web_unit_adds_a_subscription(web_unit, monkeypatch):
    from spoolwarden.api import middleware
    monkeypatch.setattr(middleware, "_auth_on", lambda: False)
    assert add_phone(web_unit).status_code == 200
    assert count("SELECT count(*) FROM delivery.push_subscription") == 1


def test_f2_push_refused_when_the_web_unit_is_unpaired_before_the_write(web_unit, monkeypatch):
    from spoolwarden.api import middleware
    monkeypatch.setattr(middleware, "_auth_on", lambda: False)
    at_next_write(monkeypatch, unpair(web_unit))
    refused = add_phone(web_unit)
    assert refused.status_code == 403 and refused.json()["error"] == "forbidden"
    assert count("SELECT count(*) FROM delivery.push_subscription") == 0
    assert count("SELECT count(*) FROM ops.sealed_secret WHERE store = 'O16'") == 0


def test_f2_push_refused_when_the_person_signs_out_before_the_write(web_unit, pg_role_conn, monkeypatch):
    from test_print_management_ownership import _login
    from spoolwarden.api import middleware

    monkeypatch.setattr(middleware, "_auth_on", lambda: True)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        user_id, token = _login(cur, "t05-person", "administrator")
    at_next_write(monkeypatch, lambda: web_unit.root.execute("DELETE FROM auth.session WHERE user_id = %s", (user_id,)))
    refused = add_phone(web_unit, session=token)
    assert refused.status_code == 403 and refused.json()["error"] == "session_expired"
    assert count("SELECT count(*) FROM delivery.push_subscription") == 0


def test_f2_connector_change_refused_when_the_web_unit_is_unpaired_before_the_write(web_unit, monkeypatch):
    from spoolwarden.api import routes_oauth

    change = {"put": {"clients": {"c1": {"client_id": "c1", "client_secret": "client-secret-value"}}}}
    at_next_write(monkeypatch, unpair(web_unit))
    refused = web_unit.client.post(routes_oauth.PREFIX + "change", json=change)
    assert refused.status_code == 403 and refused.json()["error"] == "forbidden"
    assert count("SELECT count(*) FROM devices.connector_client") == 0
    assert count("SELECT count(*) FROM ops.sealed_secret WHERE store = 'C29'") == 0


def phones() -> list[str]:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT row_to_json(p)::text FROM delivery.push_subscription p ORDER BY 1")
        return [row[0] for row in tx.cur.fetchall()]



@pytest.mark.parametrize("op", ["preferences", "remove"])
def test_f2_push_change_refused_when_the_web_unit_is_unpaired_before_the_write(web_unit, monkeypatch, op):
    from spoolwarden.api import middleware
    from spoolwarden.web import push
    monkeypatch.setattr(middleware, "_auth_on", lambda: False)
    assert add_phone(web_unit).status_code == 200
    before = phones()
    body = ({"subscription": PHONE, "updates": {"schedule": {}}, "session": None} if op == "preferences"    # a person call
            else {"endpoints": [PHONE["endpoint"]]})
    at_next_write(monkeypatch, unpair(web_unit))
    refused = web_unit.client.post(push.HUB_PATHS[op], json=body)
    assert refused.status_code == 403 and refused.json()["error"] == "forbidden"
    assert phones() == before and len(before) == 1


def test_f2_first_pin_refused_when_the_web_unit_is_unpaired_before_the_write(web_unit, monkeypatch):
    from spoolwarden import station_client
    pin = {"kind": "tag", "key": "https://tags.example.test:5002", "fingerprint": "AB" * 32}  # a first pin
    at_next_write(monkeypatch, unpair(web_unit))
    refused = web_unit.client.post(station_client.HUB_PATH + "pin_first", json=pin)
    assert refused.status_code == 403 and refused.json()["error"] == "forbidden"
    assert count("SELECT count(*) FROM devices.endpoint_pin") == 0


def test_f2_a_paired_web_unit_keeps_a_first_pin(web_unit):
    from spoolwarden import station_client
    pin = {"kind": "tag", "key": "https://tags.example.test:5002", "fingerprint": "AB" * 32}  # a first pin
    kept = web_unit.client.post(station_client.HUB_PATH + "pin_first", json=pin)
    assert kept.status_code == 200 and kept.json()["fingerprint"] == "ab" * 32


# ---- F3: the sync PC's upload and reports (ENTERPRISE_PG only; HOME and LEGACY_SPLIT keep today's answers)

SYNC_PC = "pc-t05"  # the paired PC of the F3 cases


@pytest.fixture
def sync_pc(moved_pg, pg_role_conn):
    """A paired PC, and a superuser connection to take its pairing away."""
    root = pg_role_conn("postgres", autocommit=True)
    root.execute("INSERT INTO devices.paired_device (device_id, name, token_hash, paired_at, claimed_at)"
                 " VALUES (%s, 'pc', %s, now(), now())", (SYNC_PC, "e" * 64))
    return SimpleNamespace(root=root, unpair=lambda: root.execute(
        "DELETE FROM devices.paired_device WHERE device_id = %s", (SYNC_PC,)))


def live_zip() -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("base/x.json", "{}")
    return buf.getvalue()


def test_f3_a_paired_pc_becomes_the_sync_pc(sync_pc):
    import io
    from spoolwarden.profiles import builds
    builds.store_upload("live", io.BytesIO(live_zip()), device_id=SYNC_PC, user_id="1")
    assert builds.meta()["owner"] == SYNC_PC


def test_f3_an_upload_refused_when_the_pc_is_unpaired_before_the_write(sync_pc, monkeypatch):
    import io
    from spoolwarden.profiles import builds
    at_next_write(monkeypatch, sync_pc.unpair)
    with pytest.raises(builds.ProfileError) as refused:    # the check under the lock or the one in the write
        builds.store_upload("live", io.BytesIO(live_zip()), device_id=SYNC_PC, user_id="1")
    assert refused.value.status == 403 and refused.value.code == "unpaired"
    assert builds.meta().get("owner") is None
    assert count("SELECT count(*) FROM profiles.live_file") == 0


def test_f3_a_heartbeat_refused_when_the_pc_is_unpaired_before_the_write(sync_pc, monkeypatch):
    from spoolwarden.profiles import builds, store_tx
    at_next_write(monkeypatch, sync_pc.unpair)
    with pytest.raises(builds.NotPaired):
        builds.record_heartbeat(SYNC_PC, "studio_running", None, "Bambu Studio")
    assert store_tx.document_row("pc_heartbeat") is None


def test_f3_an_install_report_refused_when_the_pc_is_unpaired_before_the_write(sync_pc, monkeypatch):
    import io
    from spoolwarden.profiles import builds
    builds.store_upload("live", io.BytesIO(live_zip()), device_id=SYNC_PC, user_id="1")
    before = builds._installed()
    at_next_write(monkeypatch, sync_pc.unpair)
    with pytest.raises(builds.NotPaired):
        builds.record_installed("20990101-000000", SYNC_PC)
    assert builds._installed() == before


def test_f3_a_rebuild_request_refused_when_the_pc_is_unpaired_before_the_write(sync_pc, monkeypatch):
    from spoolwarden.profiles import builds, store_tx
    builds.request_rebuild("pc sync", "a" * 64, device_id=SYNC_PC)
    asked = store_tx.document_row("rebuild_request")["body"]
    at_next_write(monkeypatch, sync_pc.unpair)
    with pytest.raises(builds.NotPaired):
        builds.request_rebuild("pc sync", "b" * 64, device_id=SYNC_PC)
    assert store_tx.document_row("rebuild_request")["body"] == asked


# ---- F5: digest schedules, one user's row at a time

NOW = 1_800_000_000.0  # a fixed wall clock for the digest cases


def saved_elsewhere(who: str, cadence: str):
    """Another Hub process saves `who`'s schedule (it shares no process lock with this one)."""
    import hashlib
    from spoolwarden import alert_delivery, workshop_digest

    def save():
        spec = {"cadence": cadence, "quiet": alert_delivery.schedule({}), "since": NOW}
        with moved_store.write() as tx:
            workshop_digest._SCHEDULES.put(tx, workshop_digest._row(hashlib.sha256(who.encode()).hexdigest(), spec))
    return save


def test_f5_a_save_keeps_the_other_users_save_made_meanwhile(moved_pg, monkeypatch):
    from spoolwarden import workshop_digest
    at_next_write(monkeypatch, saved_elsewhere("bob", "weekly"))
    workshop_digest.settings("ann", {"cadence": "daily"}, now=NOW)
    assert workshop_digest.settings("ann")["cadence"] == "daily"
    assert workshop_digest.settings("bob")["cadence"] == "weekly"
    workshop_digest.settings("ann", {"cadence": "off"}, now=NOW)
    assert workshop_digest.settings("ann") == {"cadence": "off"}
    assert workshop_digest.settings("bob")["cadence"] == "weekly"


def test_f5_the_timer_keeps_a_save_made_meanwhile(moved_pg, monkeypatch):
    from spoolwarden import workshop_digest
    workshop_digest.settings("ann", {"cadence": "daily"}, now=NOW)
    workshop_digest.settings("bob", {"cadence": "daily"}, now=NOW)
    at_next_write(monkeypatch, saved_elsewhere("bob", "weekly"))
    workshop_digest.tick(now=NOW + 3 * 86400)
    ann, bob = workshop_digest.settings("ann"), workshop_digest.settings("bob")
    assert ann["cadence"] == "daily" and ann["start"] < ann["period"]
    assert bob["cadence"] == "weekly"


def test_f5_a_look_with_nothing_due_opens_no_write(moved_pg, monkeypatch):
    from spoolwarden import workshop_digest
    workshop_digest.settings("ann", {"cadence": "daily"}, now=NOW)

    def no_write():
        raise AssertionError("a write was opened with nothing due")

    monkeypatch.setattr(moved_store, "write", no_write)
    workshop_digest.tick(now=NOW)
    assert workshop_digest.settings("ann")["cadence"] == "daily"


def test_f5_saves_of_many_users_at_once_all_stay(moved_pg):
    import threading
    from spoolwarden import workshop_digest
    names = [f"user{i}" for i in range(3)]  # one saving thread each, and one timer thread (within the pool's size)
    start = threading.Barrier(len(names) + 1)
    failed = []  # what any thread raised

    def run(action):
        try:
            start.wait(timeout=30)
            action()
        except Exception as e:    # reported below; a thread's exception is lost otherwise
            failed.append(e)

    threads = [threading.Thread(target=run, args=(lambda n=n: workshop_digest.settings(
        n, {"cadence": "weekly" if n.endswith("1") else "daily"}, now=NOW),)) for n in names]
    threads.append(threading.Thread(target=run, args=(lambda: workshop_digest._tick_database(NOW + 3 * 86400),)))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert failed == [] and not any(t.is_alive() for t in threads)
    assert [workshop_digest.settings(n)["cadence"] for n in names] == [
        "daily", "weekly", "daily"]
    assert count("SELECT count(*) FROM ops.digest_schedule") == len(names)


# ---- F4: sensor enrollment

STATION = "station-t05"  # the paired Weigh Station of the F4 cases


def enroll_form() -> dict:
    from datetime import datetime, timedelta, timezone
    at = datetime.now(timezone.utc) - timedelta(days=1)
    return {"revision": 0, "location": "Cabinet", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
            "calibrated_at": at.isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100,
            "battery_policy": "fixture detector", "battery_fresh_s": 60}


@pytest.fixture
def station(moved_pg, pg_role_conn, monkeypatch):
    """A paired station, environment monitoring on, and a superuser connection to take the pairing away."""
    from spoolwarden import config
    monkeypatch.setattr(config, "load", lambda: {"inventory_backend": "native",
                                                 "modules": {"server": True, "environment_monitoring": True}})
    root = pg_role_conn("postgres", autocommit=True)
    root.execute("INSERT INTO devices.paired_device (device_id, name, token_hash, scope, paired_at, claimed_at)"
                 " VALUES (%s, 'station', %s, 'station', now(), now())", (STATION, "c" * 64))
    return SimpleNamespace(unpair=lambda: root.execute("DELETE FROM devices.paired_device WHERE device_id = %s",
                                                       (STATION,)))


def test_f4_a_paired_station_is_enrolled(station):
    from spoolwarden.plugins.environment_monitoring import observations
    row = observations.enroll(STATION, "workshop", enroll_form(), {STATION})
    assert row["revision"] == 1
    assert count("SELECT count(*) FROM monitoring.sensor_binding WHERE device = %s", STATION) == 1


def test_f4_enrollment_refused_when_the_station_is_unpaired_before_the_write(station, monkeypatch):
    from spoolwarden.plugins.environment_monitoring import observations
    at_next_write(monkeypatch, station.unpair)
    with pytest.raises(ValueError, match="paired station"):
        observations.enroll(STATION, "workshop", enroll_form(), {STATION})
    assert count("SELECT count(*) FROM monitoring.sensor_binding WHERE device = %s", STATION) == 0


def test_f4_transfer_refused_when_the_station_is_unpaired_before_the_write(station, monkeypatch):
    from spoolwarden.plugins.environment_monitoring import observations
    row = observations.enroll(STATION, "workshop", enroll_form(), {STATION})
    at_next_write(monkeypatch, station.unpair)
    with pytest.raises(observations.NotAStation):
        observations.transfer(STATION, row["epoch"], row["revision"], "usr_t05", "usr_admin")
    assert count("SELECT count(*) FROM monitoring.sensor_binding WHERE device = %s", STATION) == 1


# ---- F6: a sealed row names the person or device the change was made for

PERSON = {"type": "user", "id": "usr_t05", "name": "a person"}  # the actor of the F6 cases


def sealed_by(store: str) -> list[str]:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT updated_by FROM ops.sealed_secret WHERE store = %s ORDER BY key", (store,))
        return [row[0] for row in tx.cur.fetchall()]


def test_f6_a_printer_code_names_the_caller_and_else_the_request_actor(moved_pg):
    from spoolwarden import event_sink
    from spoolwarden.bridge import registry
    registry.set_code("01P00A000000001", "12345678", actor=PERSON)
    assert sealed_by("S04") == ["user:usr_t05"]
    with event_sink.acting({"type": "device", "id": "dev-t05"}):
        registry.set_code("01P00A000000001", "87654321", replace=True)
    assert sealed_by("S04") == ["device:dev-t05"]


def test_f6_a_single_secret_names_the_request_actor(moved_pg):
    from spoolwarden import event_sink
    from spoolwarden.enterprise.store.repos import intake_state_c
    with event_sink.acting(PERSON), moved_store.write() as tx:
        intake_state_c.set_secret(tx, "O17", "reader-token")
    assert sealed_by("O17") == ["user:usr_t05"]
    with moved_store.write() as tx:    # no request: the Hub itself
        intake_state_c.set_secret(tx, "O17", "reader-token-2")
    assert sealed_by("O17") == ["hub"]


def test_f6_a_webhook_rule_key_names_the_request_actor(moved_pg, monkeypatch):
    import socket
    from spoolwarden import event_sink, webhooks
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))])
    with event_sink.acting(PERSON):
        webhooks.configure({"url": "https://hooks.example.test/delivery", "kinds": ["backup.finished"]})
    assert sealed_by("O20") == ["user:usr_t05"]


def test_f6_a_station_request_secret_keeps_who_sealed_it_when_another_request_changes(moved_pg):
    from spoolwarden import config, event_sink, pairing, station_requests as sr
    pairing.make_cert("fkhost", ["192.168.1.5"], config.paths().etc)
    first, second = ("a" * 64, "b" * 64), ("c" * 64, "d" * 64)  # (request id, secret) of the two stations
    with event_sink.acting(PERSON):
        sr._ask(first[0], sr.commitment(first[1]), "bench", "10.0.0.9")
        sr._reveal(*first)
    with event_sink.acting({"type": "device", "id": "dev-t05"}):
        sr._ask(second[0], sr.commitment(second[1]), "shelf", "10.0.0.10")
        sr._reveal(*second)
    with moved_store.read() as tx:
        tx.cur.execute("SELECT r.request_id, s.updated_by FROM devices.station_request r "
                       "JOIN ops.sealed_secret s ON s.store = 'C15' AND s.key = r.row_id || ':secret' "
                       "ORDER BY r.request_id")
        assert tx.cur.fetchall() == [(first[0], "user:usr_t05"), (second[0], "device:dev-t05")]


# ---- F7: a kept inventory request names who asked, and is sent after a restart as accepted

DATASET = "a" * 64  # the inventory the F7 requests are for


class Service:
    """The native inventory service: records each keyed request; `away` = it does not answer."""

    def __init__(self, away: bool = False):
        self.away = away  # True: no answer, the request stays pending
        self.keys: list[str] = []  # the idempotency keys sent

    def keyed(self, method, path, body, headers):
        from spoolwarden.inventory_client import InventoryError
        self.keys.append(headers["Idempotency-Key"])
        if self.away:
            raise InventoryError("the service did not answer", status=None, unsure=True)
        return {"ok": True}


def requested_by(operation_id: str):
    with moved_store.write() as tx:    # the outbox is read by the writer's role
        tx.cur.execute("SELECT requested_by, state FROM ops.inventory_outbox WHERE operation_id = %s", (operation_id,))
        return tuple(tx.cur.fetchone())


def test_f7_a_kept_request_names_the_person_who_asked(moved_pg, monkeypatch):
    from spoolwarden import event_sink
    from spoolwarden.inventory import outbox
    service = Service()
    monkeypatch.setattr(outbox, "_service", lambda: service)
    with event_sink.acting(PERSON):
        assert outbox.send("op-t05-1", "POST", "spool/1/use", {"g": 1}, dataset_id=DATASET) == {"ok": True}
    assert requested_by("op-t05-1") == ("user:usr_t05", "confirmed")
    outbox.send("op-t05-2", "POST", "spool/2/use", {"g": 1}, dataset_id=DATASET)    # no request: the Hub itself
    assert requested_by("op-t05-2") == ("hub", "confirmed")


def test_f7_an_accepted_request_is_sent_after_a_restart_and_keeps_who_asked(moved_pg, monkeypatch):
    from spoolwarden import event_sink
    from spoolwarden.inventory import outbox
    from spoolwarden.inventory_client import InventoryError
    service = Service(away=True)
    monkeypatch.setattr(outbox, "_service", lambda: service)
    with event_sink.acting(PERSON), pytest.raises(InventoryError):
        outbox.send("op-t05-3", "POST", "spool/3/use", {"g": 1}, dataset_id=DATASET)
    assert requested_by("op-t05-3") == ("user:usr_t05", "pending")
    service.away = False    # after a restart: the person who asked may be gone; the accepted request is sent
    assert outbox.resend_pending(DATASET) == 1
    assert service.keys == ["op-t05-3", "op-t05-3"]
    assert requested_by("op-t05-3") == ("user:usr_t05", "confirmed")


def test_f7_a_hub_retry_of_a_refused_request_keeps_who_asked(moved_pg):
    from spoolwarden import event_sink
    from spoolwarden.inventory import outbox
    with event_sink.acting(PERSON):
        outbox.keep("op-t05-9", "POST", "spool/9/use", {"g": 1}, dataset_id=DATASET)
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE ops.inventory_outbox SET state = 'refused' WHERE operation_id = 'op-t05-9'")
    outbox.keep("op-t05-9", "POST", "spool/9/use", {"g": 1}, dataset_id=DATASET)    # the Hub tries again
    assert requested_by("op-t05-9") == ("user:usr_t05", "pending")


@pytest.mark.parametrize("enterprise", [True, False])
def test_f6_a_helper_operation_runs_as_who_asked(monkeypatch, enterprise):
    from spoolwarden import event_sink
    from spoolwarden.helper import server
    monkeypatch.setattr(server, "_is_enterprise_request", lambda: enterprise)
    monkeypatch.setattr(server, "_request_actor", lambda _req: PERSON)
    with server._as_requester({}):
        assert event_sink.actor_ref() == ("user:usr_t05" if enterprise else "hub")
