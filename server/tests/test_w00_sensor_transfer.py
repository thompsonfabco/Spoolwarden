"""A workshop handoff serializes ownership with enrollment and telemetry."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from spoolwarden import event_sink
from spoolwarden.plugins.environment_monitoring import observations as obs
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
