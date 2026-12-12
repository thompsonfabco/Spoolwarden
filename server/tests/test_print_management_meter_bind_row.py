"""RTA-X0024: concurrent meter binds keep the no-overlap rule (migration 0034)."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

from spoolwarden.enterprise.store.repos import production_analytics


def _register_meter(writer, token, owner_id, name):
    """Register one read-only fixture meter for the user and return its id."""
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_user(%s)", (token,))
        reg = production_analytics.register_meter(
            SimpleNamespace(cur=cur), owner_id=owner_id, project_key="", pool_id=None, parent_meter_id=None, name=name,
            protocol="fixture_ro", endpoint_ref=f"fixture/{name}", unit="Wh", counter_width_bits=32,
            calibration_revision="cal-1", accuracy_envelope_pct=1.0, read_only_verified=True, enabled=True)
    assert reg["outcome"] == "created"
    return reg["meter_id"]


def test_x0024_two_meters_bound_to_one_printer_at_once_leave_one_binding(pg_role_conn):
    from test_enterprise_pg_ctx_catalog_grants import _seed_policy, _seed_role, _seed_session, _seed_user

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_policy(cur)
        _seed_role(cur, "x24-op", {"production.meters__view": 1, "production.meters__manage": 2})
        uid = _seed_user(cur, "x24-user", "x24-op")
        token = _seed_session(cur, uid)
    setup = pg_role_conn("sw_service_w", autocommit=True)
    meters = [_register_meter(setup, token, uid, f"x24-meter-{n}") for n in (1, 2)]
    span = (datetime(2026, 6, 1, 10, tzinfo=timezone.utc), datetime(2026, 6, 1, 12, tzinfo=timezone.utc))
    holding, release = threading.Event(), threading.Event()  # first bind has inserted / may now commit

    def bind(conn, meter, wait):
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (token,))
            cur.execute("SELECT api.production_bind_meter(%s::uuid, 'printer', 'x24-printer', %s, %s, 'site walk')",
                        (meter, *span))
            outcome = cur.fetchone()[0]["outcome"]
            if wait:
                holding.set()
                release.wait(15)
        return outcome

    first, second = pg_role_conn("sw_service_w", autocommit=True), pg_role_conn("sw_service_w", autocommit=True)
    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(bind, first, meters[0], True)
        try:
            assert holding.wait(15)
            two = pool.submit(bind, second, meters[1], False)
            time.sleep(1.5)
            waited = not two.done()  # the second bind must wait for the first one's transaction
        finally:
            release.set()
        outcomes = sorted([one.result(30), two.result(30)])
    assert waited, "the second bind did not wait for the first"
    assert outcomes == ["conflict", "created"]
    assert owner.execute("SELECT count(*) FROM production.meter_binding WHERE target_id = 'x24-printer'").fetchone()[0] == 1
