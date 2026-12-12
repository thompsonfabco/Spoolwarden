"""RTA-X0041 (root side): the station's OTA update and restart requests have a root consumer.

The station runs unprivileged and leaves station-ota/request.xml in its own state folder; a path unit starts a root
service that does what the request asks and answers in result.xml beside it."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fakes.hub_settings import NATIVE

from spoolwarden import apply, config, hostlayout, modules, updates
from spoolwarden.profiles import statexml
from spoolwarden.station import ota_apply

ROOT = Path(__file__).resolve().parents[2]      # the repository root
SYSTEMD = ROOT / "install" / "systemd"        # where the shipped unit files are
PATH_UNIT = hostlayout.STATION_OTA_PATH                      # the path unit's file name
SERVICE_UNIT = hostlayout.STATION_OTA_UNIT                   # the root service's file name


# ---- the units and their wiring

def test_x0041_the_path_unit_watches_the_stations_request_and_starts_the_root_service():
    text = (SYSTEMD / PATH_UNIT).read_text()
    assert f"PathExists={hostlayout.STATION_STATE}/station-ota/request.xml" in text
    assert f"Unit={SERVICE_UNIT}" in text and "WantedBy=multi-user.target" in text
    svc = (SYSTEMD / SERVICE_UNIT).read_text()
    assert "Type=oneshot" in svc and "-m spoolwarden.station.ota_apply" in svc
    assert "User=" not in svc                       # root: it restarts units and runs the update


def test_x0041_the_units_are_shipped_planned_enabled_and_removed_with_the_station():
    assert PATH_UNIT.endswith("-ota.path") and SERVICE_UNIT.endswith("-ota.service")
    assert {PATH_UNIT, SERVICE_UNIT} <= set(hostlayout.UNIT_FILES)
    assert PATH_UNIT in modules.MODULES["station"].units
    assert apply._unit_files(PATH_UNIT) == [PATH_UNIT, SERVICE_UNIT]
    with_station = config._merge(config.DEFAULTS, {**NATIVE, "modules": {"server": True, "station": True}})
    with_station["station"]["allow"] = ["192.0.2.5"]
    acts = apply.plan(with_station)
    assert PATH_UNIT in [a.arg for a in acts if a.kind == "enable"]
    assert PATH_UNIT in [a.arg for a in acts if a.kind == "install_unit"]
    off = apply.plan(config._merge(config.DEFAULTS, {**NATIVE, "modules": {"server": True}}))
    assert PATH_UNIT in [a.arg for a in off if a.kind == "disable"]
    assert PATH_UNIT in (ROOT / "install" / "uninstall.sh").read_text()


def test_x0041_the_stations_state_folder_is_the_state_it_writes_its_request_into():
    cfg = config.load()
    assert f"SPOOLWARDEN_STATE={hostlayout.STATION_STATE}" in apply.station_dropin(cfg, ["192.0.2.5"])


# ---- the consumer

@pytest.fixture
def folder(tmp_path, monkeypatch):
    """The station's state folder with its station-ota folder; the commands the consumer ran are in `ran`."""
    state = tmp_path / "state"
    (state / "station-ota").mkdir(parents=True)
    monkeypatch.setenv("STATE_DIRECTORY", str(state))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    (tmp_path / "etc").mkdir()
    ran = []
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: ran.append(list(cmd)) or 0)
    return state / "station-ota", ran


def _ask(folder_path, action, target_version=None):
    (folder_path / "request.xml").write_bytes(statexml.dumps("request", {"action": action, "target_version": target_version}))


def _result(folder_path) -> dict:
    return statexml.loads((folder_path / "result.xml").read_bytes(), "result")


def test_x0041_a_restart_request_restarts_the_station_and_is_answered(folder):
    where, ran = folder
    _ask(where, "restart")
    assert ota_apply.main() == 0
    assert ran == [["systemctl", "restart", hostlayout.STATION_UNIT]]
    assert not (where / "request.xml").exists()
    r = _result(where)
    assert r["action"] == "restart" and r["state"] == "done" and r["error"] is None and r["finished_at"] > 0


def test_x0041_an_update_request_runs_the_update_and_a_failure_is_answered(folder, monkeypatch):
    where, ran = folder
    calls = []
    monkeypatch.setattr(updates, "update", lambda cfg: calls.append(cfg) or 0)
    _ask(where, "update")
    assert ota_apply.main() == 0 and len(calls) == 1
    assert _result(where)["state"] == "done" and not (where / "request.xml").exists()
    monkeypatch.setattr(updates, "update", lambda cfg: 3)
    _ask(where, "update")
    assert ota_apply.main() == 1
    r = _result(where)
    assert r["state"] == "error" and "3" in r["error"]


@pytest.mark.parametrize("action,version", [("format", None), ("update", "9.9.9"), ("", None), (5, None)])
def test_x0041_a_request_that_is_not_one_we_do_is_answered_as_an_error_and_runs_nothing(folder, monkeypatch, action, version):
    where, ran = folder
    monkeypatch.setattr(updates, "update", lambda cfg: pytest.fail("ran an update"))
    _ask(where, action, version)
    assert ota_apply.main() == 1
    assert ran == [] and not (where / "request.xml").exists()
    assert _result(where)["state"] == "error"


def test_x0041_no_request_is_nothing_to_do(folder):
    where, ran = folder
    assert ota_apply.main() == 0 and ran == [] and not (where / "result.xml").exists()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs POSIX links")
def test_x0041_a_request_that_is_a_link_is_removed_and_not_followed(folder, tmp_path):
    where, ran = folder
    secret = tmp_path / "elsewhere.xml"
    secret.write_bytes(statexml.dumps("request", {"action": "restart"}))
    (where / "request.xml").symlink_to(secret)
    assert ota_apply.main() == 1
    assert ran == [] and secret.exists() and not (where / "request.xml").exists()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs POSIX links")
def test_x0041_a_result_link_planted_by_the_station_is_not_written_through(folder, tmp_path):
    where, ran = folder
    target = tmp_path / "victim"
    target.write_text("keep")
    (where / "result.xml").symlink_to(target)
    _ask(where, "restart")
    assert ota_apply.main() == 0
    assert target.read_text() == "keep" and not (where / "result.xml").is_symlink()
    assert _result(where)["state"] == "done"


def test_x0041_a_request_that_is_too_large_is_answered_as_an_error(folder):
    where, ran = folder
    (where / "request.xml").write_bytes(b"<request>" + b"x" * 8192 + b"</request>")
    assert ota_apply.main() == 1 and ran == []


def test_x0041_the_unit_has_the_updates_time_limit_and_its_restart_safety_net():
    ota = (SYSTEMD / SERVICE_UNIT).read_text()
    upd = (SYSTEMD / hostlayout.UPDATE_UNIT).read_text()
    assert "TimeoutStartSec=1h" in ota and "TimeoutStartSec=1h" in upd
    line = next(ln for ln in upd.splitlines() if ln.startswith("ExecStopPost="))
    assert line in ota.splitlines()


def test_x0041_the_path_units_comment_names_no_product():
    comments = [ln for ln in (SYSTEMD / PATH_UNIT).read_text().splitlines() if ln.startswith("#")]
    assert comments and not [ln for ln in comments if ".service" in ln]
