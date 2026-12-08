"""Sensor-free manual history, authority boundaries, optional module gates and isolated restore."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from spoolwarden import backup, config, modules
from spoolwarden.plugins.environment_monitoring import manual
from test_backup import Runner, kit  # noqa: F401 -- isolated backup roots and disarmed command recorder
from fakes.workshop_hub import hub_app  # noqa: F401 -- disposable inventory authority
from test_setup_page import CODE


def test_interrupted_state_and_retry_identity(tmp_path):
    path = tmp_path / "drying.json"
    at = datetime.now(timezone.utc)
    sid = str(uuid.uuid4())
    definition = manual.properties({"spool_ids": [4, 1], "temperature_kind": "unknown"})
    original = manual.start(path, sid, definition, now=at)
    assert original == manual.start(path, sid, definition, now=at + timedelta(minutes=2))
    assert original["temperature_c"] is None and original["spool_ids"] == [1, 4]
    assert manual.history(path)["sessions"][0]["state"] == "in_progress"
    with pytest.raises(manual.SessionConflict):
        manual.start(path, sid, {**definition, "spool_ids": [2]})
    with pytest.raises(ValueError, match="confirmation"):
        manual.finish(path, sid, {"state": "completed"})
    body = {"state": "interrupted", "outcome": "Power outage"}
    ended = manual.finish(path, sid, body, now=at + timedelta(minutes=5))
    assert ended["duration_seconds"] == 300 and ended["state"] == "interrupted" and ended == manual.finish(path, sid, body)
    with pytest.raises(manual.SessionConflict):
        manual.finish(path, sid, {"state": "completed", "confirmed": True})


@pytest.mark.parametrize("kind,value", [("measured", 46.5), ("setpoint", 50), ("unknown", None)])
def test_source_and_explicit_confirmation(tmp_path, kind, value):
    sid = str(uuid.uuid4())
    path = tmp_path / "drying.json"
    manual.start(path, sid, manual.properties({"spool_ids": [1], "temperature_kind": kind, "temperature_c": value}))
    finished = manual.finish(path, sid, {"state": "completed", "confirmed": True})
    assert finished["temperature_kind"] == kind and finished["temperature_c"] == value


def test_module_enable_disable_and_scope(hub_app):  # noqa: F811
    cfg = config.load()
    assert "environment_monitoring" not in modules.enabled(cfg)
    assert "environment_monitoring" in modules.MODULES
    path = "/setup/api/environment/drying"
    headers = {"Origin": "https://127.0.0.1"}
    with TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert client.get(path).status_code == 403
        cfg["modules"]["environment_monitoring"] = True
        config.save(cfg)
        before = client.get(path).json()
        assert before["sessions"] == []
        sid = client.get("/setup/api/spools").json()["spools"][0]["id"]
        body = {"authority": before["authority"], "action": "start", "id": str(uuid.uuid4()), "spool_ids": [sid],
                "temperature_kind": "unknown"}
        assert client.post(path, json=body, headers=headers).status_code != 200
        body["code"] = CODE
        assert client.post(path, json={**body, "authority": "old"}, headers=headers).status_code == 409
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 200, response.text
        cfg["modules"]["environment_monitoring"] = False
        config.save(cfg)
        assert client.post(path, json={**body, "action": "end", "state": "completed", "confirmed": True}, headers=headers).status_code == 403
        cfg["modules"]["environment_monitoring"] = True
        config.save(cfg)
        assert client.get(path).json()["sessions"][0] == response.json()


def test_restore_disarmed_history_to_separate_destination(kit, monkeypatch):  # noqa: F811
    original = manual.path_for("workshop", "authority")
    sid = str(uuid.uuid4())
    record = manual.start(original, sid, manual.properties({"spool_ids": [2], "temperature_kind": "setpoint", "temperature_c": 48}))
    archive = backup.create()
    destination = kit / "isolated-destination"
    for env, leaf in (("ETC", "etc"), ("STATE", "state"), ("OPT", "opt"), ("WEB_STATE", "state-web"),
                      ("BACKUPS", "backups"), ("NATIVE_INVENTORY_DB", "native/inventory.db")):
        monkeypatch.setenv("FK_" + env, str(destination / leaf))
    (destination / "native").mkdir(parents=True)        # restore never makes the native folder (restore_flow.py:85, no make_dirs for it); the service's StateDirectory does
    run = Runner()
    assert backup.restore(archive, yes=True, run=run) == 0
    restored = manual.path_for("workshop", "authority")
    assert restored != original
    assert manual.history(restored)["sessions"] == manual.history(original)["sessions"] == [record]
    assert manual.history(manual.path_for("other-account", "authority"))["sessions"] == []



def test_review_replay_score_and_desiccant_reset_then_new_crossing(hub_app, monkeypatch):
    import time
    from datetime import datetime, timedelta, timezone
    from spoolwarden import telemetry
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.plugins.environment_monitoring import observations, policies, review
    from spoolwarden.telemetry_history import TelemetryHistory

    cfg = config.load()
    cfg["modules"]["environment_monitoring"] = True
    config.save(cfg)
    noon = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    report_clock = [noon]

    class ReportTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return report_clock[0].astimezone(tz)

    monkeypatch.setattr(review, "datetime", ReportTime)
    authority = authority_id(cfg)
    settings = policies.path_for("workshop", authority)
    origin = noon - timedelta(days=2)
    binding = observations.enroll("cabinet-probe", "workshop", {
        "revision": 0, "location": "Cabinet A", "firmware": "1.2", "model": "AHT20", "reference": "fixture",
        "calibrated_at": origin.isoformat(), "min_c": 0, "max_c": 60, "min_rh": 0, "max_rh": 100},
        {"cabinet-probe"}, now=origin)
    policies.change(settings, {"revision": 0, "action": "threshold", "material": "PLA", "source": "cabinet card",
        "warn_rh": 60, "clear_rh": 40, "min_temp_c": 10, "max_temp_c": 30, "max_gap_s": 3600,
        "sustained_s": 600, "min_coverage_pct": 10, "reminder_cooldown_days": 2}, now=origin)
    replacement = {"action": "desiccant", "location": "Cabinet A", "interval_days": 30}
    policies.change(settings, {**replacement, "revision": 1, "replaced_on": origin.date().isoformat()}, now=origin)
    history = TelemetryHistory(telemetry.configured_registry(cfg))

    def receive(seq, offset_hours, rh):
        stamp = (noon + timedelta(hours=offset_hours)).timestamp()
        payload = {"sequence": seq, "epoch": binding["epoch"], "quality": "valid", "temperature_c": 20,
                   "humidity_pct": rh, "sample_age_s": 0, "firmware": "1.2"}
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: stamp)
            return observations.ingest("cabinet-probe", payload, history)

    for seq, rh in enumerate((30, 80, 35, 30, 30)):
        assert receive(seq, seq - 4, rh) == 1
    params = {"authority": authority, "device": "cabinet-probe", "material": "PLA", "days": 1}
    with TestClient(hub_app[0], base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        def read():
            result = client.get("/setup/api/environment/review", params=params)
            assert result.status_code == 200, result.text
            return result

        first = read()
        assert first.json()["score"] == 12.5 and first.json()["unknown_seconds"] == 20 * 3600
        assert first.json()["inspect_desiccant"] == ["Cabinet A"]
        assert receive(4, 0, 30) == 0
        real_evidence = TelemetryHistory.projection_evidence
        with monkeypatch.context() as patch:
            patch.setattr(TelemetryHistory, "projection_evidence",
                          lambda self, *args: tuple(reversed(real_evidence(self, *args))))
            assert read().content == first.content
        with monkeypatch.context() as patch:
            patch.setattr(policies, "utc_now", lambda now=None: noon)
            saved = client.post("/setup/api/environment/policies", headers={"Origin": "https://127.0.0.1"},
                                json={**replacement, "revision": 2, "authority": authority, "code": CODE,
                                      "replaced_on": noon.date().isoformat()})
            assert saved.status_code == 200, saved.text
        assert read().json()["inspect_desiccant"] == []
        assert receive(5, 1, 80) and receive(6, 2, 35)
        report_clock[0] = noon + timedelta(hours=2)
        assert read().json()["inspect_desiccant"] == ["Cabinet A"]
