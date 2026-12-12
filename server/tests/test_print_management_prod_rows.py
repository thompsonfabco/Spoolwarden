"""Regression tests for the production telemetry, gateway control and assignment rows of release 0.8.2."""
from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden.plugins.print_management.gateway import commands
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof

_ENDPOINT = str(uuid4())  # endpoint id used by the command-route tests
_ATTEMPT = str(uuid4())  # attempt id used by the command-route tests


def _telemetry_item(sequence: int) -> dict:
    """One valid telemetry sample envelope."""
    return {
        "owner_id": "owner-x0023", "source_kind": "meter", "source_id": "meter-1", "provider": "fixture",
        "acquisition_id": "acq-1", "boot_epoch": "boot-1", "source_sequence": sequence, "sequence_origin": "device",
        "observed_at_utc": "2026-06-01T10:00:00+00:00", "time_origin": "device", "quantity": "power_w", "unit": "W",
        "numeric_value": "120", "power_w": "120", "quality": "valid", "calibration_revision": "cal-1",
    }


def test_x0023_a_batch_with_a_bad_element_writes_nothing(pg_role_conn):
    from spoolwarden.enterprise.store.repos import production_analytics

    writer = pg_role_conn("sw_service_w", autocommit=True)
    owner = pg_role_conn("sw_owner", autocommit=True)
    before = owner.execute("SELECT count(*) FROM production.telemetry_sample").fetchone()[0]
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_telemetry_ingest')")
        res = production_analytics.ingest_samples(SimpleNamespace(cur=cur), [_telemetry_item(1), "not an object"])
    assert res == {"outcome": "invalid"}
    assert owner.execute("SELECT count(*) FROM production.telemetry_sample").fetchone()[0] == before
    with writer.transaction(), writer.cursor() as cur:
        cur.execute("SELECT ctx.begin_task('production_telemetry_ingest')")
        good = production_analytics.ingest_samples(SimpleNamespace(cur=cur), [_telemetry_item(1), _telemetry_item(2)])
    assert good["outcome"] == "ok" and good["inserted"] == 2
    assert owner.execute("SELECT count(*) FROM production.telemetry_sample").fetchone()[0] == before + 2
