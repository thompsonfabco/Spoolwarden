"""T03-7 (AT03-9): /api/ready in ENTERPRISE_PG includes the native inventory, within a bounded wait."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from spoolwarden import config, datastore_mode as dm, inventory_backends, readiness


@pytest.fixture
def hub(monkeypatch):
    """A Hub in ENTERPRISE_PG whose database binding is fine; the settings it reads."""
    settings = {"inventory_backend": "native"}      # what the settings files hold
    state = dm.ModeState(dm.ENTERPRISE_PG, record=dm.Record(dm.ENTERPRISE_PG, generation=1))
    monkeypatch.setattr(dm, "read_mode", lambda: state)
    monkeypatch.setattr(readiness, "_probe_database", lambda: {"ready": True, "mode": dm.ENTERPRISE_PG})
    monkeypatch.setattr(readiness, "_cache", None)
    monkeypatch.setattr(readiness, "_listener_pending", lambda: False)
    monkeypatch.setattr(config, "load_files_raw", lambda: settings)
    return settings


@pytest.fixture
def native(monkeypatch):
    """A stand-in for the native service; the status it answers /ready with."""
    answer = [200]      # the next status

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(answer[0] if self.path == "/ready" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", f"http://127.0.0.1:{server.server_port}")
    yield answer
    server.shutdown()
    server.server_close()


def test_a_ready_inventory_leaves_the_hub_ready(hub, native):
    assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}


def test_an_inventory_that_is_not_ready_makes_the_hub_not_ready(hub, native):
    native[0] = 503
    body = readiness.probe()
    assert set(body) == {"ready", "mode", "reason", "action"}
    assert (body["ready"], body["reason"]) == (False, "inventory_unavailable")


def test_a_stopped_inventory_service_is_unavailable(hub, monkeypatch):
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", "http://127.0.0.1:1")
    assert readiness.probe()["reason"] == "inventory_unavailable"


def test_an_external_backend_is_not_asked(hub, monkeypatch):
    hub["inventory_backend"] = "external"
    monkeypatch.setattr(inventory_backends, "NATIVE_URL", "http://127.0.0.1:1")
    assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}
