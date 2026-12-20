import json

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from spoolwarden import reader_config, reader_tokens
from spoolwarden.setup_console import device_tab
from test_remote_ota_config import _FakePage, reader_env


@pytest.mark.parametrize("start", [True, False], ids=["withdraw", "restore"])
@pytest.mark.parametrize("reports,build", [
    ((100,), 100), ((None,), None), ((100, None), 100), ((300,), 300)
], ids=["first-known", "first-omitted", "later-omitted", "newer"])
def test_snapshot(reader_env, monkeypatch, start, reports, build):
    tid, _ = reader_tokens.TokenStore().issue("Synthetic reader")
    rid = "reader-" + tid
    for i, value in enumerate(reports):
        mark = {"id": tid, "seen_at": f"2026-12-01T00:00:0{i}+00:00"}
        if value is not None:
            mark["build"] = value
        assert reader_tokens.record_seen([mark], now=1800000000) == {"ok": True}
    offer = 200 if start else None
    monkeypatch.setattr(reader_tokens, 'offered_build', lambda: offer)
    monkeypatch.setattr(device_tab, "_pairings", lambda: [])
    monkeypatch.setattr(device_tab.station_client, "station_reach", lambda devs, url: {})
    pending = reader_config.pending
    changes = []

    def switch_once(reader_id, *args, **kwargs):
        assert reader_id == tid
        if not changes:
            before = reader_tokens.offered_build()
            nonlocal offer
            offer = None if start else 200
            changes.append([before, reader_tokens.offered_build()])
        return pending(reader_id, *args, **kwargs)

    routes = [Route(path, handler, methods=[method])
              for path, handler, method in device_tab.routes(_FakePage()) if method == "GET"]
    trace = {"reports": reports, "start": start, "switch": changes}
    with TestClient(Starlette(routes=routes)) as client:
        def get(label, path):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 200
            data = response.json()
            if path == "/devices":
                row, = data["devices"]
                data = {"device": row}
            trace[label] = {k: data[k] for k in (
                "device", "offered_build", "ota_capable", "pending_ota", "pending_reboot"
            ) if k in data}

        get("initial_list", "/devices")
        monkeypatch.setattr(reader_config, "pending", switch_once)
        get("transition", "/device/" + rid)
        monkeypatch.setattr(reader_config, "pending", pending)
        get("steady", "/device/" + rid)
        get("final_list", "/devices")
    print("SNAPSHOT", json.dumps(trace), flush=True)
    assert changes == ([[200, None]] if start else [[None, 200]])
    for label in ("initial_list", "transition", "steady", "final_list"):
        data = trace[label]
        row = data["device"]
        # only the first list read the earlier offer; the detail follows the offer it ends on, as its ota_capable does
        available = start if label == "initial_list" else not start
        assert row["id"] == rid and row["kind"] == "reader" and row["last_seen"]
        assert row.get("version") == (str(build) if build is not None else None)
        assert ("newest" in row) is available
        assert row.get("newest") == ("200" if available else None)
        assert row["out_of_date"] is (available and build == 100)
        assert bool(row.get("advice")) is row["out_of_date"]
        if label in ("transition", "steady"):
            assert data["ota_capable"] is (not start)
            assert data["offered_build"] == (None if start else 200)
            assert data["pending_ota"] is data["pending_reboot"] is False

