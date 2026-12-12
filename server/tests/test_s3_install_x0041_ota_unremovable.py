"""RTA-X0041 (review note): a station OTA request that cannot be removed is not done. Its path unit starts the service
again for as long as the file is there, so doing it would run the update (or the restart) again on every start."""
from __future__ import annotations

from pathlib import Path

import pytest

from spoolwarden import hostlayout, updates
from spoolwarden.profiles import statexml
from spoolwarden.station import ota_apply, pair_apply


@pytest.fixture
def ota_folder(tmp_path, monkeypatch):
    state = tmp_path / "state"
    (state / "station-ota").mkdir(parents=True)
    monkeypatch.setenv("STATE_DIRECTORY", str(state))
    ran = []
    monkeypatch.setattr(ota_apply, "_run", lambda cmd: ran.append(list(cmd)) or 0)
    return state / "station-ota", ran


def _ask(where: Path, action: str) -> None:
    (where / ota_apply.REQUEST_FILE).write_bytes(statexml.dumps("request", {"action": action, "target_version": None}))


@pytest.mark.parametrize("action", ["restart", "update"])
def test_x0041_a_request_that_cannot_be_removed_is_not_done(ota_folder, monkeypatch, action):
    where, ran = ota_folder
    _ask(where, action)
    real = pair_apply._remove
    # as with an immutable file: the removal fails and says so only in the log
    monkeypatch.setattr(pair_apply, "_remove",
                        lambda name, dfd=None: None if Path(name).name == ota_apply.REQUEST_FILE else real(name, dfd))
    monkeypatch.setattr(updates, "update", lambda cfg: pytest.fail("ran an update"))
    assert ota_apply.main() == 1
    assert ran == []
    r = statexml.loads((where / ota_apply.RESULT_FILE).read_bytes(), "result")
    assert r["state"] == "error" and "removed" in r["error"]


def test_x0041_a_request_that_is_removed_is_still_done(ota_folder):
    where, ran = ota_folder
    _ask(where, "restart")
    assert ota_apply.main() == 0 and ran == [["systemctl", "restart", hostlayout.STATION_UNIT]]
    assert not (where / ota_apply.REQUEST_FILE).exists()
