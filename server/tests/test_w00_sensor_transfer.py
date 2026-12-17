"""A workshop handoff serializes ownership with enrollment and telemetry."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import anyio

from spoolwarden import event_sink, pairing, telemetry
from spoolwarden.plugins.environment_monitoring import hub
from spoolwarden.plugins.environment_monitoring import observations as obs
from spoolwarden.telemetry_history import TelemetryHistory
from test_environment_observations import sensor  # noqa: F401 -- isolated sensor state


def test_only_one_transfer_commits_and_audits(sensor, monkeypatch):
    binding, _, _, _ = sensor
    start = Barrier(2)
    audit = []
    monkeypatch.setattr(event_sink, "emit", lambda *args, **kwargs: audit.append((args, kwargs)))

    def move(target):
        start.wait(timeout=10)
        try:
            return obs.transfer("station1", binding["epoch"], 1, target, "admin")
        except obs.SessionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, = filter(None, pool.map(move, ["alice", "bob"]))
    assert winner["scope"] in {"user:alice", "user:bob"}
    assert winner["revision"] == 2 and winner["epoch"] != binding["epoch"]
    assert obs._bindings()["station1"] == [binding, winner]
    for key in ("firmware", "calibration", "location", "reference", "battery", "contact"):
        assert winner[key] == binding[key]
    ((kind, subject, data), kwargs), = audit
    assert kind == "settings.changed" and subject == {"type": "device", "id": "station1"}
    assert kwargs["actor"] == {"type": "user", "id": "admin"}
    assert "workshop" in data["changes"] and winner["scope"] in data["changes"]


def test_transfer_during_daily_read_keeps_recipient_sample_private(sensor, monkeypatch):
    binding, _, sample, registry = sensor
    monkeypatch.setattr(pairing, "devices", lambda: [{"id": "station1", "type": "station", "name": "Cabinet"}])
    monkeypatch.setattr(telemetry, "configured_registry", lambda: registry)
    monkeypatch.setattr(event_sink, "emit", lambda *args, **kwargs: None)
    assert obs.ingest("station1", sample, TelemetryHistory(registry)) == 1
    page = SimpleNamespace(guard=lambda handler, **kwargs: handler)
    get_sensors = next(handler for path, handler, method in hub.routes(page)
                       if path == "/environment/sensors" and method == "GET")

    def read(user_id, role, **params):
        user = SimpleNamespace(type="user", id=user_id, session_id="session", role_id=role)
        state = SimpleNamespace(multiuser_login=True, principal=user)
        request = SimpleNamespace(state=state, query_params={"device": "station1", **params})
        return anyio.run(get_sensors, request, None)

    daily = TelemetryHistory.daily_observations

    def transfer_then_read(history, metric, source):
        # The workshop snapshot predates the handoff, but the station totals span both epochs.
        moved = obs.transfer("station1", binding["epoch"], 1, "recipient", "admin")
        private = {**sample, "epoch": moved["epoch"], "humidity_pct": 77, "sample_age_s": 0}
        assert obs.ingest("station1", private, history) == 1
        return daily(history, metric, source)

    with monkeypatch.context() as patch:
        patch.setattr(TelemetryHistory, "daily_observations", transfer_then_read)
        workshop = read("admin", "administrator", scope="workshop")
    recipient = read("recipient", "operator")
    assert [row["humidity_pct"] for row in workshop["observations"]] == [50]
    assert [row["humidity_pct"] for row in recipient["observations"]] == [77]
    assert workshop["daily"] == []
    assert recipient["daily"] == []
