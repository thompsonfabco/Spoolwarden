"""The same cases as test_telemetry_clock_back, with the readings in PostgreSQL."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - fixture
from spoolwarden import moved_store
from test_telemetry_clock_back import (  # noqa: F401 - the tests and the fixture they share
    ahead, configure, test_new_readings_are_taken, test_the_clean_up_runs_and_keeps_the_later_dated_readings,
    test_the_monthly_summary_is_available, test_the_review_page_answers, test_the_sensor_page_answers)


@pytest.fixture
def store(moved_pg, monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    with moved_store.write() as tx:    # a paired station: enroll checks it again inside its write (T05-3)
        tx.cur.execute("INSERT INTO devices.paired_device (device_id, name, token_hash, scope, paired_at, claimed_at)"
                       " VALUES ('station1', 'station', %s, 'station', now(), now()) ON CONFLICT DO NOTHING", ("d" * 64,))
