"""A refused storage rename keeps its public cause across the background job boundary."""
import time

import pytest

from spoolwarden import datastore_mode as dm, storage_api
from spoolwarden.inventory_client import InventoryError
from test_setup_page import env, post  # noqa: F401
from test_storage_api import FakeSm, current_body, hub, saved  # noqa: F401


@pytest.mark.parametrize("native", [False, True])
def test_refused_rename_and_resume_keep_safe_job_fields(hub, monkeypatch, native):
    sm = FakeSm([{"id": i, "location": "Rack 1"} for i in range(1, 46)])
    monkeypatch.setattr("spoolwarden.setup_console.storage_tab.Spoolman", lambda url: sm)
    monkeypatch.setattr(storage_api, "_job", None)
    refusal = dm.DatastoreRefused("sealed_source", "/private/record")
    fields = dm.refusal_fields(refusal)
    patch = sm.patch

    def deny(path, body):
        if native:
            raise InventoryError("/private/transport", 503, fields)
        raise refusal

    def submit(body):
        reply = post(hub, "settings/storage", body)
        assert reply.status_code == 200 and reply.json()["saved"] is False
        assert storage_api._lock.acquire(timeout=5)
        storage_api._lock.release()
        polled = hub.get("/setup/api/settings/storage/job")
        assert polled.status_code == 200 and polled.json() == storage_api.job_state()
        return polled.json()

    sm.patch = deny
    body = current_body(hub, lambda rows: rows[1].update(name="PLA rack 1"))
    for _ in range(2):  # New rename, then a retry of the pending plan.
        state = submit(body)
        assert state["state"] == "failed"
        assert fields.items() <= state.items()
        assert refusal.reason in state["error"] and refusal.action in state["error"]
        assert "/private/" not in str(state)
    sm.patch = patch
    result = submit(body)
    assert result["state"] == "done" and result["error"] is None
    assert not fields.keys() & result.keys()
