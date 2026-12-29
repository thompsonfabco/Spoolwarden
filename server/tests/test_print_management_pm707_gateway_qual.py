"""AT-043 scope, StatusBroker fan-out, subscription caps, revocation, disabled media/native routes, and restore."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from starlette.testclient import TestClient

from spoolwarden import backup, config, demo
from spoolwarden.api import create_app
from spoolwarden.bridge import registry
from spoolwarden.bridge.family import Printers
from spoolwarden.core.hooks import DefaultAuthorizationProvider
from spoolwarden.enterprise import policy, store
from spoolwarden.plugins.print_management import gateway_status_api, service
from spoolwarden.plugins.print_management.external_runs import ExternalRuns
from test_enterprise_pg_restore_scope import _release
from test_print_management_load_at027 import _FleetReports
from test_print_management_ownership import _login
from test_print_management_recovery_pm211 import _setup_backup_env


_CONFIG_DIGEST = "b" * 64  # Deterministic 64-hex printer configuration digest for AT-043 gateway fixtures.
_DISABLED_NATIVE_MEDIA_ROUTES = (
    ("GET", "gateway/endpoints/{}/camera"),
    ("POST", "gateway/endpoints/{}/submit"),
    ("POST", "gateway/endpoints/{}/commands"),
    ("GET", "gateway/qualification"),
)  # Disabled native/media routes that must return 404 even when DB enabled=true.
_PHASE_TIMEOUT_S = 120  # Overall limit for one cap phase (open, hold, probe, release); a hang fails the test instead.
# Hang guard for one cap probe, and for the held streams to end after release. Not a product limit: with 100 held
# streams each re-authorizing once a second through the shared thread pool (40 threads), a probe's own authorization
# queues behind them, and on a loaded test host that wait passed 5 s. The AT-043 revocation limit (5 s) is checked
# separately in _watch_until_close.
_PROBE_TIMEOUT_S = 30  # Hang guard for one cap probe and for held streams to end after release (see above).
# A slow database answers 503 (no free connection), which says nothing about a cap: the cap phases ask again after this
# pause, within their phase limit.
_BUSY_RETRY_S = 1  # Pause before a cap phase repeats a request answered 503.


def _sse_scope(url: str, token: str, port: int, query: dict | None = None) -> dict:
    """Build the ASGI HTTP scope for a GET of an SSE route with a bearer token and an optional query."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": url,
        "raw_path": url.encode(),
        "query_string": urlencode(query or {}).encode(),
        "headers": [(b"authorization", ("Bearer " + token).encode())],
        "client": ("127.0.0.1", port),
        "server": ("testserver", 80),
        "root_path": "",
    }


async def _hold_sse(app, url: str, token: str, ready: asyncio.Event, release: asyncio.Event):
    """Open an SSE stream, signal ready on 200 + first chunk, and hold until release.

    No time limit of its own: the stream ends when release is set, or when the server ends it, which the
    caller checks before each cap probe. The caller bounds the whole phase with _run_phase.
    An open answered 503 (database busy) is repeated.
    """
    first = True
    busy = False  # Whether the current open was answered 503.

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await release.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal busy
        if message["type"] == "http.response.start":
            busy = message["status"] == 503
            assert busy or message["status"] == 200, message["status"]
        elif message.get("body") and not busy:
            ready.set()

    try:
        while True:
            await app(_sse_scope(url, token, 3456), receive, send)
            if not busy:
                break
            await asyncio.sleep(_BUSY_RETRY_S)
            first = True
    finally:
        ready.set()


async def _probe_sse_status(app, url: str, token: str, query: dict | None = None) -> tuple[int, bytes]:
    """GET an SSE route and return (status, body) without ever holding a stream open.

    A refused request (429) completes on its own. An accepted one (200) is disconnected as soon as its
    response starts, so a probe that is wrongly accepted ends at once instead of streaming forever.
    """
    first = True
    disconnect = asyncio.Event()
    status = None
    body = []

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            if status == 200:
                disconnect.set()
        elif message["type"] == "http.response.body":
            body.append(message.get("body", b""))

    try:
        await asyncio.wait_for(app(_sse_scope(url, token, 5678, query), receive, send), timeout=_PROBE_TIMEOUT_S)
    except TimeoutError:
        pytest.fail(f"cap probe of {url} did not end within {_PROBE_TIMEOUT_S}s (status {status})")
    return status, b"".join(body)


async def _probe_cap_status(app, url: str, token: str) -> tuple[int, bytes]:
    """Probe a cap, repeating a 503 (database busy); the caller's phase limit bounds the repeats."""
    while True:
        status, body = await _probe_sse_status(app, url, token)
        if status != 503:
            return status, body
        await asyncio.sleep(_BUSY_RETRY_S)


def _probe_events(app, url: str, token: str, cursor: str) -> tuple[int, dict | None]:
    """GET an events route with a cursor, bounded like a cap probe; return (status, JSON body, or None for a stream).

    The refusals checked with it (401, 404, 409) end on their own; a stream wrongly accepted is disconnected at once,
    and one that never ends fails the test after _PROBE_TIMEOUT_S instead of hanging it.
    """
    status, body = asyncio.run(_probe_sse_status(app, url, token, {"cursor": cursor}))
    return status, (json.loads(body) if status != 200 and body else None)


def _assert_holds_alive(tasks, broker, expected: dict) -> None:
    """Fail naming the ended streams if any held stream ended before a cap probe, then check the broker counts."""
    ended = [idx for idx, (_, t) in enumerate(tasks) if t.done()]
    if ended:
        results = ["cancelled" if tasks[idx][1].cancelled() else repr(tasks[idx][1].exception()) for idx in ended]
        pytest.fail(
            f"{len(ended)} of {len(tasks)} held streams ended before the cap probe "
            f"(indexes {ended}, results {results}), so the cap is not full"
        )
    counts = {user: broker._subscribers.get(user, 0) for user in expected}
    assert counts == expected, f"held stream counts {counts} != expected {expected} before the cap probe"
    assert sum(broker._subscribers.values()) == sum(expected.values()), dict(broker._subscribers)


async def _release_holds(release: asyncio.Event, tasks) -> None:
    """Release every held stream and wait (bounded) for them to end; cancel any that do not."""
    release.set()
    pending = [t for _, t in tasks]
    if not pending:
        return
    _done, stuck = await asyncio.wait(pending, timeout=_PROBE_TIMEOUT_S)
    for t in stuck:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    assert not stuck, f"{len(stuck)} held streams did not end within {_PROBE_TIMEOUT_S}s of release"


def _run_phase(name: str, coro) -> None:
    """Run one async test phase under an overall time limit, so a slow or broken run fails instead of hanging."""

    async def _bounded():
        try:
            await asyncio.wait_for(coro, timeout=_PHASE_TIMEOUT_S)
        except TimeoutError:
            pytest.fail(f"{name} did not finish within {_PHASE_TIMEOUT_S}s")

    asyncio.run(_bounded())


async def _watch_until_close(app, url: str, token: str, on_snapshot=None) -> tuple[list[bytes], float]:
    """Stream SSE until server closes or timeout, returning received chunks and elapsed seconds."""
    first = True
    closed = asyncio.Event()
    chunks = []
    started = time.perf_counter()

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await closed.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200, message["status"]
        elif message.get("body"):
            chunks.append(message["body"])
            if len(chunks) == 1 and on_snapshot is not None:
                await on_snapshot(message["body"])
        elif message["type"] == "http.response.body" and not message.get("more_body", False):
            closed.set()

    await asyncio.wait_for(app(_sse_scope(url, token, 4567), receive, send), timeout=5.0)
    return chunks, time.perf_counter() - started


def _seed_at043_fleet(db, tmp_path, monkeypatch):
    """Seed 100 printers across 4 departments/pools and 6 scoped users."""
    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true) ON CONFLICT DO NOTHING")
    for dept_idx in range(4):
        db.execute(
            "INSERT INTO production.scope_domain(department_key,site_key,project_scope) VALUES(%s,%s,%s)",
            (f"dept-{dept_idx}", f"site-{dept_idx}", f"scope-{dept_idx}"),
        )

    users = []
    with db.transaction(), db.cursor() as cur:
        for u_idx in range(6):
            uid, tok = _login(cur, f"at043-user-{u_idx}", "administrator")
            users.append((uid, tok, u_idx % 4))

    for uid, _, dept_idx in users:
        project = f"proj-{dept_idx}"
        pool = f"pool-{dept_idx}"
        db.execute(
            "INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
            "VALUES(%s,%s,%s,%s,%s)",
            (uid, project, f"dept-{dept_idx}", f"site-{dept_idx}", f"scope-{dept_idx}"),
        )
        db.execute(
            "INSERT INTO production.scope_pool_map(owner_id,project_key,pool_id,pool_scope) VALUES(%s,%s,%s,%s)",
            (uid, project, pool, f"pool-scope-{dept_idx}"),
        )
        for pool_scope in ("", f"pool-scope-{dept_idx}"):
            db.execute(
                "INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
                "VALUES(%s,%s,%s,%s,%s)",
                (uid, f"dept-{dept_idx}", f"site-{dept_idx}", f"scope-{dept_idx}", pool_scope),
            )

    printer_ids = [f"pm707-printer-{idx:03d}" for idx in range(100)]
    reg_records = {}
    for idx, pid in enumerate(printer_ids):
        dept_idx = idx % 4
        owner_id = users[idx][0] if idx < len(users) else users[dept_idx][0]
        reg_records[pid] = registry.Printer(serial=pid, family="bambu", configured=True)
        db.execute(
            "INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,"
            "registry_generation,revision,config_digest) VALUES(%s,%s,%s,%s,1,1,%s)",
            (pid, owner_id, f"proj-{dept_idx}", f"pool-{dept_idx}", _CONFIG_DIGEST),
        )
    monkeypatch.setattr(registry, "load", lambda: reg_records)
    reports = _FleetReports(printer_ids)
    return users, printer_ids, reports


def test_at043_gateway_fanout_caps_revocation_and_disabled_routes(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-043: 100-printer fan-out, 20/user & 100/Hub caps, revocation <= 5s, reset, cursor forgery, and 404s."""
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)

    db = pg_role_conn("sw_owner", autocommit=True)
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "printers": True,
            "klipper": True,
            "print_management": True,
        },
        "print_management": {"profile": "manual_core", "draining": False},
    }
    config.save(cfg)
    (config.paths().etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))

    users, printer_ids, reports = _seed_at043_fleet(db, tmp_path, monkeypatch)
    printers = Printers(bambu=reports)
    producer = ExternalRuns(printers.production_fleet)
    broker = printers.production_fleet.gateway

    # Sweep all 100 printers into StatusBroker (32 per tick -> 4 ticks).
    for _ in range(4):
        producer.tick()
    assert len(broker._sources) == 100

    app = create_app(sm=object(), printers=printers)
    route = "/api/production/v1/gateway/endpoints"
    user_endpoints = {}
    with TestClient(app) as client:
        for u_idx, (_, tok, _dept_idx) in enumerate(users):
            hdr = {"Authorization": "Bearer " + tok}
            pid = printer_ids[u_idx]
            rev = client.post(route, headers=hdr, json={"review": True, "printer_id": pid})
            assert rev.status_code == 200, rev.text
            created = client.post(
                route,
                headers=hdr,
                json={
                    "slug": f"pm707-gw-{u_idx}",
                    "display_name": f"PM707 {u_idx}",
                    "printer_id": pid,
                    "binding_digest": rev.json()["binding_digest"],
                },
            )
            assert created.status_code == 201, created.text
            user_endpoints[u_idx] = created.json()["id"]
        dept_endpoints = {d: user_endpoints[d] for d in range(4)}

        # 1. Cross-department fan-out: own endpoint -> 200, other depts -> 404.
        async def _fanout():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as ac:
                for u_idx, (_, tok, dept_idx) in enumerate(users):
                    hdr = {"Authorization": "Bearer " + tok}
                    own_ep = user_endpoints[u_idx]
                    r_own = await ac.get(f"{route}/{own_ep}/status", headers=hdr)
                    assert r_own.status_code == 200
                    for other_idx, other_ep in dept_endpoints.items():
                        if other_idx != dept_idx:
                            assert (await ac.get(f"{route}/{other_ep}/status", headers=hdr)).status_code == 404

        asyncio.run(_fanout())

        # 2. 20/user cap (429 subscription_limit) + clean disconnect release + double-release guard.
        uid0, tok0, d0 = users[0]
        ep0 = dept_endpoints[d0]

        async def _check_per_user_cap():
            release = asyncio.Event()
            tasks = []
            try:
                for _ in range(20):
                    ready = asyncio.Event()
                    tasks.append((ready, asyncio.create_task(_hold_sse(app, f"{route}/{ep0}/events", tok0, ready, release))))
                await asyncio.gather(*(r.wait() for r, _ in tasks))
                _assert_holds_alive(tasks, broker, {uid0: 20})
                status, body = await _probe_cap_status(app, f"{route}/{ep0}/events", tok0)
                assert status == 429, f"per-user cap probe got {status}, not 429 (accepted as a stream)"
                assert json.loads(body)["error"] == "subscription_limit"
            finally:
                await _release_holds(release, tasks)

        with monkeypatch.context() as cap_patch:
            # The cap phases count held streams, so slow reads must not end one (the busy ending has its own test).
            cap_patch.setattr(gateway_status_api, "BUSY_STREAM_S", float("inf"))
            _run_phase("per-user cap phase", _check_per_user_cap())
        assert broker._subscribers.get(uid0, 0) == 0
        broker.release(uid0)
        broker.release("missing-user-id")

        # 3. 100/Hub cap across 5 users (20 each = 100) -> 6th user gets 429; disconnect frees capacity.
        async def _check_hub_cap():
            release = asyncio.Event()
            tasks = []
            try:
                for u_idx in range(5):
                    _, tok, _d_idx = users[u_idx]
                    ep = user_endpoints[u_idx]
                    batch = []
                    for _ in range(20):
                        ready = asyncio.Event()
                        item = (ready, asyncio.create_task(_hold_sse(app, f"{route}/{ep}/events", tok, ready, release)))
                        batch.append(item)
                        tasks.append(item)
                    await asyncio.gather(*(r.wait() for r, _ in batch))
                    _assert_holds_alive(tasks, broker, {users[i][0]: 20 for i in range(u_idx + 1)})
                _, tok5, _d5 = users[5]
                ep5 = user_endpoints[5]
                status, body = await _probe_cap_status(app, f"{route}/{ep5}/events", tok5)
                assert status == 429, f"Hub cap probe got {status}, not 429 (accepted as a stream)"
                assert json.loads(body)["error"] == "subscription_limit"
            finally:
                await _release_holds(release, tasks)

        with monkeypatch.context() as cap_patch:
            cap_patch.setattr(gateway_status_api, "BUSY_STREAM_S", float("inf"))  # As in the per-user cap phase.
            _run_phase("Hub cap phase", _check_hub_cap())
        assert sum(broker._subscribers.values()) == 0

        # 4. Cross-scope cursor forgery denial & tampered cursor denial.
        cursor_0 = client.get(f"{route}/{ep0}/status", headers={"Authorization": "Bearer " + tok0}).json()["cursor"]
        _, tok1, d1 = users[1]
        ep1 = dept_endpoints[d1]
        assert _probe_events(app, f"{route}/{ep0}/events", tok1, cursor_0)[0] == 404
        forged_status, forged = _probe_events(app, f"{route}/{ep1}/events", tok1, cursor_0)
        assert forged_status == 409 and forged["error"] == "snapshot_required"
        tampered_status, tampered = _probe_events(
            app, f"{route}/{ep0}/events", tok0, cursor_0[:-1] + ("0" if cursor_0[-1] != "0" else "1"))
        assert tampered_status == 409 and tampered["error"] == "snapshot_required"

        # 5. Endpoint revision bump emits event: reset (snapshot_required) and invalidates old cursor.
        async def _bump_revision(_chunk):
            res = await asyncio.to_thread(
                client.patch,
                f"{route}/{ep0}",
                headers={"Authorization": "Bearer " + tok0},
                json={"revision": 1, "display_name": "PM707-Revised"},
            )
            assert res.status_code == 200, res.text

        rev_chunks, rev_elapsed = asyncio.run(_watch_until_close(app, f"{route}/{ep0}/events", tok0, _bump_revision))
        assert rev_elapsed <= 5.0
        assert any(b"event: reset" in c and b"snapshot_required" in c for c in rev_chunks)
        assert _probe_events(app, f"{route}/{ep0}/events", tok0, cursor_0)[0] == 409

        # 6. Disabled native/media routes return 404 even if DB enabled=true.
        db.execute("UPDATE production.endpoint_binding SET enabled=true WHERE endpoint_id=%s", (ep0,))
        db.execute("UPDATE production.gateway_endpoint SET enabled=true WHERE endpoint_id=%s", (ep0,))
        for method, template in _DISABLED_NATIVE_MEDIA_ROUTES:
            res = client.request(method, "/api/production/v1/" + template.format(ep0), headers={"Authorization": "Bearer " + tok0})
            assert (res.status_code, res.json()["error"]) == (404, "not_found"), (method, template, res.text)

        # 7. Live scope revocation & live session revocation close SSE <= 5 s.
        uid4, tok4, _d4 = users[4]
        ep4 = user_endpoints[4]

        async def _revoke_scope(_chunk):
            await asyncio.to_thread(db.execute, "DELETE FROM production.scope_membership WHERE user_id=%s", (uid4,))

        scope_chunks, scope_elapsed = asyncio.run(_watch_until_close(app, f"{route}/{ep4}/events", tok4, _revoke_scope))
        assert scope_elapsed <= 5.0 and len(scope_chunks) == 1 and b"event: snapshot" in scope_chunks[0]

        uid5, tok5, _d5 = users[5]
        ep5 = user_endpoints[5]

        async def _revoke_session(_chunk):
            await asyncio.to_thread(db.execute, "DELETE FROM auth.session WHERE user_id=%s", (uid5,))

        sess_chunks, sess_elapsed = asyncio.run(_watch_until_close(app, f"{route}/{ep5}/events", tok5, _revoke_session))
        assert sess_elapsed <= 5.0 and len(sess_chunks) == 1 and b"event: snapshot" in sess_chunks[0]
        assert sum(broker._subscribers.values()) == 0


def test_at043_stream_ends_when_reads_stay_busy(monkeypatch):
    """A stream whose right cannot be read sends heartbeats for BUSY_STREAM_S (4 s), then ends."""
    clock = [0.0]  # Simulated monotonic seconds, advanced only by the stream's own pauses.

    async def sleep(seconds):
        clock[0] += seconds

    def busy(*_args):
        raise store.StoreBusy()

    monkeypatch.setattr(gateway_status_api, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(gateway_status_api, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(gateway_status_api, "_authorized", busy)
    # An app built by an earlier test can leave its own provider registered, which would end the stream before any read.
    providers = SimpleNamespace(authorization=DefaultAuthorizationProvider())  # The built-in authorization only.
    monkeypatch.setattr(gateway_status_api, "get_providers", lambda: providers)

    async def _drain():
        chunks = []
        async for chunk in gateway_status_api._events(None, None, None, None, None, None, None):
            chunks.append(chunk)
            if len(chunks) > 4:  # One past the expected end, so a stream that never ends fails instead of hanging.
                break
        return chunks

    assert asyncio.run(_drain()) == [b": heartbeat\n\n"] * 4


def test_at043_post_restore_disables_endpoints_and_invalidates_cursors(pg_store, pg_role_conn, tmp_path, monkeypatch):
    """AT-043: Backup/restore disables gateway endpoints and invalidates prior sessions and cursors."""
    if os.name != "posix":
        pytest.skip("POSIX admission anchor rotation requires Unix permissions")
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)

    owner = pg_role_conn("sw_owner", autocommit=True)
    _setup_backup_env(tmp_path, monkeypatch, pg_store)
    with owner.transaction(), owner.cursor() as cur:
        uid, token = _login(cur, "pm707-restore-admin", "administrator")

    device = "pm707-restore-printer"
    monkeypatch.setattr(registry, "load", lambda: {device: registry.Printer(serial=device, family="bambu", configured=True)})
    owner.execute(
        "INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,config_digest) "
        "VALUES(%s,%s,1,1,%s)",
        (device, uid, _CONFIG_DIGEST),
    )

    printers = Printers(bambu=_FleetReports([device]))
    route = "/api/production/v1/gateway/endpoints"
    hdr = {"Authorization": "Bearer " + token}
    with TestClient(create_app(sm=object(), printers=printers)) as client:
        rev = client.post(route, headers=hdr, json={"review": True, "printer_id": device})
        assert rev.status_code == 200, rev.text
        created = client.post(
            route,
            headers=hdr,
            json={"slug": "pm707-restore", "display_name": "Restore GW", "printer_id": device, "binding_digest": rev.json()["binding_digest"]},
        )
        assert created.status_code == 201, created.text
        ep_id = created.json()["id"]
        pre_cursor = client.get(f"{route}/{ep_id}/status", headers=hdr).json()["cursor"]

    archive = backup.create()
    _release(owner)
    assert backup.restore(archive, yes=True, run=lambda cmd: 0) == 0
    (tmp_path / "etc" / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(config.load()))

    owner = pg_role_conn("sw_owner", autocommit=True)
    assert owner.execute("SELECT enabled FROM production.gateway_endpoint WHERE endpoint_id=%s", (ep_id,)).fetchone() == (False,)
    assert owner.execute("SELECT enabled FROM production.endpoint_binding WHERE endpoint_id=%s", (ep_id,)).fetchone() == (False,)

    with owner.transaction(), owner.cursor() as cur:
        fresh_token = "fks_" + uuid4().hex
        digest = hashlib.sha256(fresh_token.encode()).digest()
        cur.execute(
            "INSERT INTO auth.session(token_hash,user_id,kind,client_type,auth_method,amr,aal,phishing_resistant,"
            "auth_time,expires_at,abs_expires_at,idle_s,sliding_s) "
            "VALUES (sha256(%s),%s,'browser','web','local',ARRAY['pwd'],1,false,now(),"
            "now()+interval '1 hour',now()+interval '8 hours',1800,0)",
            (digest, uid),
        )

    app = create_app(sm=object(), printers=printers)
    with TestClient(app) as client:
        # Old session token is invalidated after restore.
        assert client.get(f"{route}/{ep_id}/status", headers=hdr).status_code == 401
        assert _probe_events(app, f"{route}/{ep_id}/events", token, pre_cursor)[0] == 401

        # Fresh session sees disabled endpoint as review_required and rejects pre-restore cursor with 409.
        fresh_hdr = {"Authorization": "Bearer " + fresh_token}
        post_status = client.get(f"{route}/{ep_id}/status", headers=fresh_hdr)
        assert post_status.status_code == 200
        body = post_status.json()
        assert body["connection_state"] == "unknown"
        assert body["null_reasons"]["progress_percent"] == "review_required"
        stale_status, stale_ev = _probe_events(app, f"{route}/{ep_id}/events", fresh_token, pre_cursor)
        assert stale_status == 409 and stale_ev["error"] == "snapshot_required"
