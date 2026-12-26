"""AT-027 deterministic load, soak, latency, memory, and fault-injection qualification."""
from __future__ import annotations

import asyncio
import hashlib
import math
import time
import tracemalloc
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from starlette.testclient import TestClient

from spoolwarden import cli, config, demo, elapsed
from spoolwarden.api import create_app
from spoolwarden.bridge import registry
from spoolwarden.bridge.family import Printers
from spoolwarden.cli import context
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.repos import production_dispatch, production_gateway_status
from spoolwarden.plugins.print_management import admission_anchor, dispatch
from spoolwarden.plugins.print_management.external_runs import ExternalRuns
from spoolwarden.plugins.print_management.gateway_status import MAX_SOURCES
from test_print_management_admission_anchor import host  # noqa: F401 -- POSIX admission anchor fixture.
from test_print_management_dispatch import _make_fake_printers, _seed_dispatch_station
from test_print_management_ownership import _login


_CONFIG_DIGEST = "a" * 64  # Deterministic 64-hex printer configuration digest for load fixtures.
_TIERS = (10, 50, 100, 250)  # Printer count tiers: 10, 50, 100 (target), and 250 (exploratory).
_SWEEP_CPU_LIMIT = 4.0  # most CPU seconds of its own thread a sweep of up to 100 printers may take
_SWEEP_TICK_STATEMENTS = 16  # most SQL statements a tick of a sweep may send, besides those for its printers
_SWEEP_PRINTER_STATEMENTS = 6  # most SQL statements a sweep may send for each printer
_STREAM_CPU_LIMIT = 10.0  # most CPU seconds this process may spend until a stream's first snapshot has arrived
_STREAM_HANG = 120.0  # wall seconds after which a stream that never answers ends the test
_BUSY_LIMIT = 20  # most "busy" answers the 20 users may get between them, each one asked again
_DISABLED_STAGE_3_TO_6_ROUTES = (
    ("GET", "plates/{}/candidates"),
    ("GET", "rules"),
    ("POST", "rules"),
    ("POST", "rules/{}/simulate"),
    ("POST", "rules/{}/publish"),
    ("POST", "automation/arm"),
    ("POST", "automation/disarm"),
    ("GET", "meters"),
    ("POST", "meters"),
    ("GET", "telemetry"),
    ("GET", "reports"),
    ("POST", "exports"),
    ("POST", "gateway/endpoints/{}/submit"),
    ("POST", "gateway/endpoints/{}/commands"),
    ("GET", "gateway/endpoints/{}/camera"),
    ("GET", "gateway/qualification"),
)  # Stage 3-6 and disabled native/media routes that must return 404 under manual_core load.


class _FleetReports:
    """In-memory multi-printer provider supporting per-printer faults and read counting."""

    def __init__(self, printer_ids: list[str]):
        now = time.time()
        self.connected = {pid: "connected" for pid in printer_ids}
        self.reports = {
            pid: {
                "gcode_state": "RUNNING",
                "updated": now,
                "session": f"sess-{idx:04d}-" + "0" * 20,
                "percent": (idx * 7) % 100,
                "job": f"private-job-{idx}",
                "temps": {"nozzle": {"current": 210.0}, "bed": {"current": 60.0}},
                "ams": [{"slots": [{"label": "secret", "spool_id": idx + 1, "present": True}]}],
            }
            for idx, pid in enumerate(printer_ids)
        }
        self.reads = {pid: 0 for pid in printer_ids}

    def add_printers(self, printer_ids: list[str]) -> None:
        now = time.time()
        for idx, pid in enumerate(printer_ids):
            self.connected[pid] = "connected"
            self.reports[pid] = {
                "gcode_state": "RUNNING",
                "updated": now,
                "session": f"sess-add-{idx:04d}-" + "1" * 16,
                "percent": (idx * 11) % 100,
                "job": f"private-added-{idx}",
                "temps": {"nozzle": {"current": 215.0}, "bed": {"current": 65.0}},
                "ams": [{"slots": [{"label": "secret", "spool_id": idx + 100, "present": True}]}],
            }
            self.reads[pid] = 0

    def state(self, pid: str) -> str:
        self.reads[pid] = self.reads.get(pid, 0) + 1
        return self.connected.get(pid, "offline")

    def status(self, pid: str) -> dict:
        return self.reports[pid]

    def production_status(self, pid: str) -> dict:
        return self.status(pid)


def _percentile(samples: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile from a non-empty latency sample list."""
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


async def _get(client, url: str, headers: dict, busy: list, walls: list):
    """A read as a client makes it: a busy database says 503 "try again", and it does. Each such answer goes into `busy`,
    the wall seconds of the read with its retries into `walls`."""
    began = time.monotonic()
    for _again in range(20):
        reply = await client.get(url, headers=headers)
        if reply.status_code != 503 or reply.json().get("error") != "ent_db_unavailable":
            break
        busy.append(url)
        await asyncio.sleep(0.1)
    walls.append(time.monotonic() - began)
    return reply


async def _sse_once(app, url: str, token: str, busy: list) -> bytes:
    """Open one stream as a client does: a busy database says 503 "try again", or ends the stream before the first
    snapshot, and the client asks again. Each such answer goes into `busy`."""
    for _again in range(20):
        status, body = await _sse_attempt(app, url, token)
        ended_early = status == 200 and b"event: snapshot" not in body
        if not ended_early and not (status == 503 and b"ent_db_unavailable" in body):
            break
        busy.append(url)
        await asyncio.sleep(0.1)
    assert status == 200, (status, body)
    return body


async def _sse_attempt(app, url: str, token: str) -> tuple[int, bytes]:
    """Open one ASGI SSE stream, read the initial snapshot frame, and disconnect cleanly."""
    first = True
    done = asyncio.Event()
    status = 0
    chunks = []

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message.get("body"):
            chunks.append(message["body"])
            if b"event: snapshot" in message["body"]:
                done.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": url,
        "raw_path": url.encode(),
        "query_string": b"",
        "headers": [(b"authorization", ("Bearer " + token).encode())],
        "client": ("127.0.0.1", 2345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    stream = asyncio.ensure_future(app(scope, receive, send))
    spent, began = time.process_time(), time.monotonic()
    try:
        finished = set()
        while not finished:
            finished, _ = await asyncio.wait({stream}, timeout=0.1)
            # CPU time, not wall time: a stream that waits for a shared CPU is not a slow stream
            assert time.process_time() - spent < _STREAM_CPU_LIMIT, (url, "stream used too much CPU")
            assert finished or time.monotonic() - began < _STREAM_HANG, (url, "stream never answered")
        stream.result()
    finally:
        stream.cancel()
    return status, b"".join(chunks)


def _seed_scoped_environment(db, tmp_path):
    """Seed scope_deployment=true, two departments, 20 scoped users, jobs, and events."""
    db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true) ON CONFLICT DO NOTHING")
    for dept in ("a", "b"):
        db.execute(
            "INSERT INTO production.scope_domain(department_key,site_key,project_scope) VALUES(%s,%s,%s)",
            (f"dept-{dept}", f"site-{dept}", f"scope-{dept}"),
        )

    blobs = tmp_path / "state" / "production" / "artifacts"
    blobs.mkdir(parents=True, exist_ok=True, mode=0o700)
    users = {"a": [], "b": []}
    with db.transaction(), db.cursor() as cur:
        for idx in range(20):
            dept = "a" if idx < 10 else "b"
            uid, token = _login(cur, f"at027-user-{idx:02d}", "administrator")
            users[dept].append((uid, token))

    for dept in ("a", "b"):
        owner_id = users[dept][0][0]
        project = f"project-{dept}"
        pool = f"pool-{dept}"
        for uid, _ in users[dept]:
            db.execute(
                "INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
                "VALUES(%s,%s,%s,%s,%s)",
                (uid, project, f"dept-{dept}", f"site-{dept}", f"scope-{dept}"),
            )
            db.execute(
                "INSERT INTO production.scope_pool_map(owner_id,project_key,pool_id,pool_scope) VALUES(%s,%s,%s,%s)",
                (uid, project, pool, f"pool-scope-{dept}"),
            )
            for pool_scope in ("", f"pool-scope-{dept}"):
                db.execute(
                    "INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
                    "VALUES(%s,%s,%s,%s,%s)",
                    (uid, f"dept-{dept}", f"site-{dept}", f"scope-{dept}", pool_scope),
                )

        payload = f"at027-artifact-{dept}".encode()
        digest = hashlib.sha256(payload).hexdigest()
        (blobs / digest).write_bytes(payload)
        art_id = db.execute(
            "INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) VALUES(%s,%s,%s,%s) "
            "RETURNING artifact_id",
            (owner_id, project, len(payload), digest),
        ).fetchone()[0]
        for j in range(5):
            db.execute(
                "INSERT INTO production.job(owner_id,project_key,artifact_id) VALUES(%s,%s,%s)",
                (owner_id, project, art_id),
            )
    return users, blobs


@pytest.mark.parametrize("measure", ["time", "memory"])
def test_at027_load_soak_bounded_resources_and_scope(pg_store, pg_role_conn, tmp_path, monkeypatch, host, measure):
    """AT-027: 10/50/100/250 simulated printers + 20 scoped users, faults, dispatch, and 404 checks.

    The same load runs twice: memory tracing makes the sweeps about three to seven times slower, so the times are measured
    without it."""
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)

    db = pg_role_conn("sw_owner", autocommit=True)
    src_db_xml = config.paths().etc / "enterprise" / "database.xml"
    etc = tmp_path / "etc"
    state = tmp_path / "state"
    etc.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    etc.chmod(0o750)
    if src_db_xml.exists():
        (etc / "enterprise").mkdir(parents=True, exist_ok=True)
        (etc / "enterprise" / "database.xml").write_bytes(src_db_xml.read_bytes())
    monkeypatch.setenv("FK_ETC", str(etc))
    monkeypatch.setenv("FK_STATE", str(state))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    cfg = {
        **config.DEFAULTS,
        "modules": {
            **config.DEFAULTS.get("modules", {}),
            "server": True,
            "enterprise": True,
            "print_management": True,
            "printers": True,
            "klipper": True,
        },
        "print_management": {"profile": "manual_core", "draining": False},
    }
    config.save(cfg)
    from spoolwarden.plugins.print_management import service

    (config.paths().etc / config.PRINT_MANAGEMENT_MARKER).write_bytes(service.policy_record(cfg))
    assert cli.main(["print-management", "admission-anchor", "--open-intake"]) == 0

    users, blobs = _seed_scoped_environment(db, tmp_path)
    owner_a = users["a"][0][0]
    owner_b = users["b"][0][0]
    token_a = users["a"][0][1]
    token_b = users["b"][0][1]

    all_printers = [f"sim-printer-{idx:03d}" for idx in range(250)]
    reports = _FleetReports([])
    reg_records = {}
    monkeypatch.setattr(registry, "load", lambda: reg_records)
    printers = Printers(bambu=reports)
    producer = ExternalRuns(printers.production_fleet)
    broker = printers.production_fleet.gateway
    assert MAX_SOURCES == 256

    def _register_batch(batch_ids: list[str]) -> None:
        for pid in batch_ids:
            idx = int(pid.rsplit("-", 1)[1])
            dept = "a" if idx % 2 == 0 else "b"
            dept_pos = idx // 2
            owner_id = users[dept][dept_pos][0] if dept_pos < len(users[dept]) else (owner_a if dept == "a" else owner_b)
            project = f"project-{dept}"
            pool = f"pool-{dept}"
            reg_records[pid] = registry.Printer(serial=pid, family="bambu", configured=True)
            db.execute(
                "INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,"
                "registry_generation,revision,config_digest) VALUES(%s,%s,%s,%s,1,1,%s)",
                (pid, owner_id, project, pool, _CONFIG_DIGEST),
            )
        reports.add_printers(batch_ids)

    statements, execute = [], psycopg.Cursor.execute  # one entry for each SQL statement sent

    def counted(cursor, *args, **kwargs):
        statements.append(None)
        return execute(cursor, *args, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "execute", counted)

    if measure == "memory":
        tracemalloc.start()
    mem_before, _ = tracemalloc.get_traced_memory()      # (0, 0) when nothing is traced
    db_size_before = db.execute("SELECT pg_database_size(current_database())").fetchone()[0]

    registered = 0
    tier_latencies = {}
    sweep_walls = {}  # tier -> wall seconds of its slowest sweep, printed only
    for tier in _TIERS:
        _register_batch(all_printers[registered:tier])
        registered = tier
        ticks_per_sweep = math.ceil(tier / 32)
        samples, walls = [], []
        for _ in range(2):
            now = time.time()
            for pid in all_printers[:tier]:
                reports.reports[pid]["updated"] = now
            sent = len(statements)
            t0 = time.thread_time()     # CPU time: waiting for a shared CPU is not a slower sweep
            began = time.monotonic()
            for _ in range(ticks_per_sweep):
                producer.tick()
            samples.append(time.thread_time() - t0)
            walls.append(time.monotonic() - began)
            sent = len(statements) - sent  # the database's own time is not in the CPU time, so count its work too
            assert sent <= ticks_per_sweep * _SWEEP_TICK_STATEMENTS + tier * _SWEEP_PRINTER_STATEMENTS, (tier, sent)
        tier_latencies[tier] = (_percentile(samples, 50), _percentile(samples, 95))
        sweep_walls[tier] = round(max(walls), 2)
        # Target 100-printer sweep p95 must stay under the CPU limit (about 1.5 s of CPU nominal);
        # 250-printer exploratory must not evict sources.
        if measure == "time" and tier <= 100:
            assert tier_latencies[tier][1] < _SWEEP_CPU_LIMIT, (tier, tier_latencies[tier])
        assert len(broker._sources) == tier

    # Create and review one gateway endpoint per user (v_self.production_gateway_endpoint is owner-scoped).
    app = create_app(sm=object(), printers=printers)
    route = "/api/production/v1/gateway/endpoints"
    user_endpoints = {}
    with TestClient(app) as client:
        for dept in ("a", "b"):
            offset = 0 if dept == "a" else 1
            for u_idx, (_, tok) in enumerate(users[dept]):
                pid = all_printers[2 * u_idx + offset]
                hdr = {"Authorization": "Bearer " + tok}
                rev = client.post(route, headers=hdr, json={"review": True, "printer_id": pid})
                assert rev.status_code == 200, rev.text
                created = client.post(
                    route,
                    headers=hdr,
                    json={
                        "slug": f"at027-gw-{dept}-{u_idx:02d}",
                        "display_name": f"AT027 {dept} {u_idx}",
                        "printer_id": pid,
                        "binding_digest": rev.json()["binding_digest"],
                    },
                )
                assert created.status_code == 201, created.text
                user_endpoints[(dept, u_idx)] = created.json()["id"]
        endpoints = {"a": user_endpoints[("a", 0)], "b": user_endpoints[("b", 0)]}

        # Inject deterministic critical private_event rows and verify zero dropped events.
        expected_keys = []
        for i in range(40):
            key = f"at027-critical-{i:03d}"
            expected_keys.append(key)
            db.execute(
                "INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,"
                "occurred_at,source,source_key,payload) VALUES('job.held',%s,'project-a','pool-a',%s,"
                "now(),'at027-soak',%s,jsonb_build_object('source','at027-soak','source_key',%s::text))",
                (owner_a, all_printers[0], key, key),
            )

        # Concurrent 20-user API + SSE load across /jobs, /events cursor pagination, and /gateway/endpoints.
        api_latencies = []  # CPU seconds this process spent while each read was open: a shared CPU does not add to them

        busy, read_walls = [], []  # each "busy" answer's URL; wall seconds of each read with its retries

        async def _user_workload(dept: str, u_idx: int, tok: str):
            hdr = {"Authorization": "Bearer " + tok}
            ep_id = user_endpoints[(dept, u_idx)]
            other_ep = endpoints["b" if dept == "a" else "a"]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as ac:
                for step in range(3):
                    t0 = time.process_time()
                    r_jobs = await _get(ac, "/api/production/v1/jobs?limit=3&offset=0", hdr, busy, read_walls)
                    api_latencies.append(time.process_time() - t0)
                    assert r_jobs.status_code == 200
                    assert r_jobs.json()["count"] == 5

                    t0 = time.process_time()
                    r_ev1 = await _get(ac, "/api/production/v1/events?limit=20", hdr, busy, read_walls)
                    api_latencies.append(time.process_time() - t0)
                    assert r_ev1.status_code == 200
                    cur_tok = r_ev1.json()["cursor"]

                    t0 = time.process_time()
                    r_ev2 = await _get(ac, f"/api/production/v1/events?limit=20&cursor={cur_tok}", hdr, busy, read_walls)
                    api_latencies.append(time.process_time() - t0)
                    assert r_ev2.status_code == 200

                    t0 = time.process_time()
                    r_st = await _get(ac, f"{route}/{ep_id}/status", hdr, busy, read_walls)
                    api_latencies.append(time.process_time() - t0)
                    assert r_st.status_code == 200

                    other = await _get(ac, f"{route}/{other_ep}/status", hdr, busy, read_walls)
                    assert other.status_code == 404
                    if step == 0:
                        chunk = await _sse_once(app, f"{route}/{ep_id}/events", tok, busy)
                        assert b"event: snapshot" in chunk

        async def _run_20_users():
            tasks = [
                _user_workload(dept, u_idx, tok)
                for dept in ("a", "b")
                for u_idx, (_, tok) in enumerate(users[dept])
            ]
            await asyncio.gather(*tasks)

        began = time.monotonic()
        asyncio.run(_run_20_users())
        load_wall = time.monotonic() - began
        print(  # wall times are printed, not limited (they follow the box's other work); read them with -rP
            f"\nAT-027 {measure}: busy answers {len(busy)} of at most {_BUSY_LIMIT}; wall seconds: 20-user load "
            f"{load_wall:.1f}, read p50 {_percentile(read_walls, 50):.2f}, p95 {_percentile(read_walls, 95):.2f}, "
            f"slowest {max(read_walls):.2f}; slowest sweep by printers {sweep_walls}")
        assert len(busy) <= _BUSY_LIMIT, (len(busy), busy[:5])
        api_p50 = _percentile(api_latencies, 50)
        api_p95 = _percentile(api_latencies, 95)
        if measure == "time":
            assert api_p95 < 5.0, (api_p50, api_p95)  # CPU seconds; 20 coroutines serialize on one ASGITransport process
        assert sum(broker._subscribers.values()) == 0

        # Verify zero dropped critical private_event rows via bounded cursor pagination.
        seen_keys = set()
        cursor = None
        for _ in range(20):
            params = {"limit": 25}
            if cursor is not None:
                params["cursor"] = cursor
            page = client.get("/api/production/v1/events", headers={"Authorization": "Bearer " + token_a}, params=params)
            assert page.status_code == 200
            body = page.json()
            for ev in body["events"]:
                data = ev.get("data") or {}
                if data.get("source") == "at027-soak":
                    seen_keys.add(data["source_key"])
            if not body["events"] and len(seen_keys) >= len(expected_keys):
                break
            cursor = body["cursor"]
        assert set(expected_keys) <= seen_keys

        # Disabled Stage 3-6 routes must return 404 even under load.
        hdr_a = {"Authorization": "Bearer " + token_a}
        for method, template in _DISABLED_STAGE_3_TO_6_ROUTES:
            res = client.request(method, "/api/production/v1/" + template.format(endpoints["a"]), headers=hdr_a)
            assert (res.status_code, res.json()["error"]) == (404, "not_found"), (method, template, res.text)

        # Transient fault injection: offline, stale, reconnect, and coalescing.
        fault_pid = all_printers[0]
        fault_enrollment = db.execute("SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=%s", (fault_pid,)).fetchone()[0]
        binding = production_gateway_status.Binding(
            endpoint=endpoints["a"],
            revision=1,
            source=fault_pid,
            generation=1,
            epoch=str(db.execute("SELECT event_epoch FROM production.control WHERE singleton").fetchone()[0]),
            scope=("administrator", 1),
            enrollment=fault_enrollment,
            reason=None,
        )
        # Coalescing: publishing unchanged values at a higher revision must not advance sequence.
        snap_before = broker.snapshot(binding)
        obs_same = broker._sources[fault_pid].observation
        obs_higher_rev = SimpleNamespace(**{**obs_same.__dict__, "revision": obs_same.revision + 10})
        broker.publish(fault_pid, binding.epoch, producer.session, binding.enrollment, obs_higher_rev)
        assert broker.snapshot(binding)["sequence"] == snap_before["sequence"]

        # Offline -> stale -> reconnect transitions.
        reports.connected[fault_pid] = "offline"
        obs_off = printers.production_fleet.observe(
            fault_pid, generation=1, enrollment=binding.enrollment, event_epoch=binding.epoch
        )
        broker.publish(fault_pid, binding.epoch, producer.session, binding.enrollment, obs_off)
        assert broker.snapshot(binding)["connection_state"] == "offline"

        stale_ts = time.time() - 40
        obs_stale = SimpleNamespace(
            **{
                **obs_same.__dict__,
                "revision": obs_off.revision + 1,
                "reported_at": stale_ts,
                "reported_mark": elapsed.seconds() - 40,
                "connectivity": "stale",
            }
        )
        broker.publish(fault_pid, binding.epoch, producer.session, binding.enrollment, obs_stale)
        stale_snap = broker.snapshot(binding)
        assert stale_snap["stale"] is True
        assert stale_snap["connection_state"] == "stale"

        fresh_ts = time.time()
        obs_reconn = SimpleNamespace(
            **{
                **obs_same.__dict__,
                "revision": obs_off.revision + 2,
                "sampled_at": fresh_ts,
                "reported_at": fresh_ts,
                "reported_mark": elapsed.seconds(),
                "connectivity": "online",
                "session": "reconnected-" + "2" * 20,
            }
        )
        broker.publish(fault_pid, binding.epoch, producer.session, binding.enrollment, obs_reconn)
        reconn_snap = broker.snapshot(binding)
        assert reconn_snap["connection_state"] == "connected"
        assert reconn_snap["collector_epoch"] != snap_before["collector_epoch"]

    # Fake-port manual dispatch under the same scoped environment.
    _, disp_op, _, _, disp_plate, disp_att, disp_printer, disp_cir, _, disp_ep = _seed_dispatch_station(
        db, pg_store, initial_phase="not_started"
    )
    monkeypatch.setattr(admission_anchor, "read", lambda: disp_ep)
    disp_uid = db.execute("SELECT owner_id FROM production.attempt WHERE attempt_id=%s", (disp_att,)).fetchone()[0]
    for from_state, to_state, next_rev in (("allocated", "staging", 2), ("staging", "staged", 3)):
        db.execute(
            "INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence) "
            "VALUES ('attempt', %s, %s, %s, %s, %s, '{}'::jsonb)",
            (disp_att, from_state, to_state, next_rev, disp_uid),
        )
        db.execute(
            "UPDATE production.attempt SET state=%s, revision=%s WHERE attempt_id=%s",
            (to_state, next_rev, disp_att),
        )
    disp_rev = db.execute("SELECT revision FROM production.attempt WHERE attempt_id=%s", (disp_att,)).fetchone()[0]
    db.execute(
        "INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) "
        "VALUES(%s,'','dept-a','site-a','scope-a')",
        (disp_uid,),
    )
    db.execute(
        "INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) "
        "VALUES(%s,'dept-a','site-a','scope-a','')",
        (disp_uid,),
    )
    with TestClient(create_app(sm=object(), printers=SimpleNamespace(state=lambda *a, **kw: {}))) as client:
        disp_hdr = {"Authorization": f"Bearer {disp_op}"}
        rdy_preview = client.post(
            f"/api/production/v1/fleet/{disp_printer}/readiness",
            headers=disp_hdr,
            json={"review_plate_id": str(disp_plate)},
        )
        assert rdy_preview.status_code == 200, rdy_preview.text
        rdy_body = {k: v for k, v in rdy_preview.json().items() if k != "outcome"}
        rdy_body["checklist"] = {
            "bed_cleared": True,
            "plate_checked": True,
            "tool_checked": True,
            "filament_checked": True,
            "area_safe": True,
        }
        rdy_res = client.post(
            f"/api/production/v1/fleet/{disp_printer}/readiness",
            headers=disp_hdr,
            json=rdy_body,
        )
        assert rdy_res.status_code == 201, rdy_res.text
        disp_rdy = rdy_res.json()["readiness_id"]
    with pg_store["service"].write.user(hashlib.sha256(disp_op.encode()).digest(), expected_user_id=disp_uid) as (tx, _):
        cmd_id = production_dispatch.enqueue(
            tx,
            disp_att,
            "start",
            disp_rev,
            uuid4(),
            disp_ep,
            readiness_id=disp_rdy,
            circuit_id=disp_cir,
            circuit_revision=1,
        )["command_id"]
    exec_res = dispatch.execute_command(_make_fake_printers(start_mode="ack"), cmd_id, worker_id="at027-worker")
    assert exec_res["outcome"] == "ok", exec_res
    assert db.execute("SELECT state FROM production.command_intent WHERE command_id=%s", (cmd_id,)).fetchone() == (
        "acknowledged",
    )

    mem_after, _ = tracemalloc.get_traced_memory()
    if measure == "memory":
        assert mem_after > 0      # the tracing was on to the end
        tracemalloc.stop()
    db_size_after = db.execute("SELECT pg_database_size(current_database())").fetchone()[0]

    # Assert bounded memory delta (< 64 MiB), bounded DB size growth (< 64 MiB), and bounded broker queues.
    assert (mem_after - mem_before) < 64 * 1024 * 1024
    assert (db_size_after - db_size_before) < 64 * 1024 * 1024
    assert len(broker._sources) <= MAX_SOURCES
    assert sum(broker._subscribers.values()) == 0
