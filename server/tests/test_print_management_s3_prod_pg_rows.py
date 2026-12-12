"""Server wave 3, group prod, PostgreSQL rows (migration 0036): environment correlation reads only environmental
telemetry (RTA-X0143); concurrent tariff creates and report publishes number in turn (RTA-X0145)."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

from spoolwarden.enterprise.store.repos import production_analytics


def _sample(owner, kind, source, sequence, minute, quantity="power_w", unit="W"):
    """One valid telemetry sample of the given kind, observed at 10:<minute> UTC."""
    return {
        "owner_id": owner, "source_kind": kind, "source_id": source, "provider": "fixture",
        "acquisition_id": "acq-1", "boot_epoch": "boot-1", "source_sequence": sequence, "sequence_origin": "device",
        "observed_at_utc": f"2026-06-01T10:{minute:02d}:00+00:00", "time_origin": "device", "quantity": quantity,
        "unit": unit, "numeric_value": "21.5", "quality": "valid", "calibration_revision": "cal-1",
    }


def _seed(pg_role_conn, name, perms):
    """A user with the given production permissions and a session token."""
    from test_enterprise_pg_ctx_catalog_grants import _seed_policy, _seed_role, _seed_session, _seed_user

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_policy(cur)
        _seed_role(cur, f"{name}-role", perms)
        uid = _seed_user(cur, f"{name}-user", f"{name}-role")
        token = _seed_session(cur, uid)
    return owner, uid, token


def test_x0143_the_environment_read_skips_printer_and_meter_samples_before_the_page(pg_role_conn):
    _owner, uid, token = _seed(pg_role_conn, "x143", {"production.analytics__view": 1})
    writer = pg_role_conn("sw_service_w", autocommit=True)
    batch = [_sample(uid, "environment", "room-1", 1, 1, "temperature_c", "C")]
    batch += [_sample(uid, "printer", "prn-1", n, 10 + n) for n in range(3)]
    batch += [_sample(uid, "meter", "meter-1", n, 20 + n) for n in range(3)]
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_telemetry_ingest')")
        assert production_analytics.ingest_samples(SimpleNamespace(cur=cur), batch)["inserted"] == 7
    reader = pg_role_conn("sw_service_r", autocommit=True)
    with reader.transaction(), reader.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (token,))
        env = production_analytics.query_telemetry(SimpleNamespace(cur=cur), limit=2, source_kind="environment")
        every = production_analytics.query_telemetry(SimpleNamespace(cur=cur), limit=2)
    assert env["outcome"] == "ok"
    assert [(s["source_kind"], s["source_id"]) for s in env["samples"]] == [("environment", "room-1")]
    assert {s["source_kind"] for s in every["samples"]} == {"meter"}  # the unfiltered read is unchanged
    assert isinstance(env["attempts"], list)


def _race(pg_role_conn, token, call):
    """Run `call` in two transactions; the first holds its transaction open until the second has started."""
    holding, release = threading.Event(), threading.Event()  # first call has written / may now commit

    def run(conn, wait):
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (token,))
            result = call(cur)
            if wait:
                holding.set()
                release.wait(15)
        return result

    first, second = pg_role_conn("sw_service_w", autocommit=True), pg_role_conn("sw_service_w", autocommit=True)
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(run, first, True)
        try:
            assert holding.wait(15)
            two = pool.submit(run, second, False)
            time.sleep(1.5)
            waited = not two.done()  # the second call must wait for the first one's transaction
        finally:
            release.set()
        results = [one.result(30), two.result(30)]
    return waited, results


def test_x0145_two_tariff_creates_at_once_take_revisions_one_and_two(pg_role_conn):
    owner, uid, token = _seed(pg_role_conn, "x145t", {"production.meters__view": 1, "production.meters__manage": 2})

    def create(cur):
        cur.execute(
            "SELECT api.production_tariff_create(%s, '', 'night', 'EUR', 'Europe/Berlin', %s, NULL, '{}'::jsonb)",
            (uid, datetime(2026, 6, 1, tzinfo=timezone.utc)))
        return cur.fetchone()[0]

    waited, results = _race(pg_role_conn, token, create)
    assert waited, "the second create did not wait for the first"
    assert sorted((r["outcome"], r["revision"]) for r in results) == [("created", 1), ("created", 2)]
    assert owner.execute("SELECT count(*) FROM production.tariff_version WHERE owner_id = %s", (uid,)).fetchone()[0] == 2


def test_x0145_two_report_publishes_at_once_take_versions_one_and_two(pg_role_conn):
    owner, uid, token = _seed(pg_role_conn, "x145r", {"production.analytics__view": 2})
    start, end = datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 6, 2, tzinfo=timezone.utc)

    def publish(cur):
        cur.execute(
            "SELECT api.production_report_publish(%s, '', %s, 'daily', %s, %s, 'UTC', 'EUR', 'provisional', "
            "NULL, 'calc-1', '{}'::jsonb, '{}'::jsonb, true, '[]'::jsonb, %s)",
            (uid, "a" * 64, start, end, end))
        return cur.fetchone()[0]

    waited, results = _race(pg_role_conn, token, publish)
    assert waited, "the second publish did not wait for the first"
    assert sorted((r["outcome"], r["version"]) for r in results) == [("ok", 1), ("ok", 2)]
    assert owner.execute("SELECT count(*) FROM production.report_rollup WHERE owner_id = %s", (uid,)).fetchone()[0] == 2
