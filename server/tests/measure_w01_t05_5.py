"""TF-28: what the datastore epoch costs, per dump and per bind, under the roles' own lock and statement limits.

Not collected with the suite; run it by name on Linux and record the printed line with that command:

    python -m pytest server/tests/measure_w01_t05_5.py -s

`dump` is `record_epoch`, the whole step after a dump and each hour (connect, raise, commit, copy into the mode record).
`raise` is its first part alone. `bind` is the binding check that every connection checkout of a pool makes."""
from __future__ import annotations

import json
import os
import statistics
import time
from contextlib import closing

import pytest

from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import datastore_epoch, datastore_identity, pool
from test_datastore_conn import authority, bound  # noqa: F401

# Linux authority record only.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Linux Hub authority")]
RUNS = 30  # timed runs of each step


def _cost(step) -> dict[str, float]:
    """Milliseconds that `step` took over RUNS runs."""
    spent = []
    for _ in range(RUNS):
        began = time.perf_counter()
        step()
        spent.append((time.perf_counter() - began) * 1000)
    return {"median_ms": round(statistics.median(spent), 3), "max_ms": round(max(spent), 3)}


def test_measure_epoch_costs(bound, pg_role_conn, monkeypatch):
    monkeypatch.setattr(helper_client, "root_process", lambda: True)    # the raise and the copy as the root helper

    def epoch():
        with pg_role_conn("sw_service_r") as conn:
            return conn.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone()[0]

    costs = {"runs": RUNS, "dump": _cost(datastore_epoch.record_epoch)}
    assert epoch() == bound.epoch + RUNS    # record_epoch only warns when it fails: every run has to have raised
    assert datastore_epoch.epoch_warning() == ""
    costs["raise"] = _cost(lambda: datastore_epoch._raise_epoch(None))
    datastore_epoch.record_epoch()          # the mode record follows the raises made without a copy
    with closing(pool.open_store("service")) as store, store._read_connector.connection() as conn:
        with conn.cursor() as cur:
            costs["bind"] = _cost(lambda: datastore_identity.check_binding(cur))
    print("EPOCH-COST", json.dumps(costs))
