"""RTA-X0158: the sync PC's failure as the interfaces get it. A PC that once uploaded Bambu Studio presets and now
syncs Orca Slicer only refuses a build with Bambu Studio presets and no Orca Slicer preset (`empty_build`): the Hub
cannot tell from its own data, the PC's report says it, and the status shows it. `pc.failure.at` is ISO text like the
other times of the status (null when the Hub flagged the build itself), and the phone web view's preset data carries
the same failure (`pc_failure`, absent when there is none)."""
from __future__ import annotations

import pytest
import test_builds as TB
import test_generate as TG
from test_api_profiles import ISO, auth, built, c, put_zip, sm, token  # noqa: F401  (c, sm are fixtures)
from test_builds import zip_of

from spoolwarden import config, library, pairing
from spoolwarden.bridge import registry
from spoolwarden.bridge.registry import Printer
from spoolwarden.profiles import builds
from spoolwarden.web import presets


@pytest.fixture(autouse=True)
def state_dirs(tmp_path, monkeypatch):
    """The routes' own test setup (test_api_profiles): state folders, the Hub's certificate, one printer."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}})
    monkeypatch.setattr(library, "load", lambda: TG.make_lib())
    registry.upsert(Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))


def _sync_pc(c, sm):  # noqa: F811
    """The sync PC uploaded its Bambu Studio folder once and the Hub built Bambu Studio presets from it."""
    tok = token()
    assert put_zip(c, tok, "live", zip_of({"base/x.json": "{}"})).status_code == 200
    built(c, tok, sm)
    assert builds.current()["presets"] > 0
    return tok


def test_orca_only_pc_refusal_is_shown_with_an_iso_time(c, sm):  # noqa: F811
    tok = _sync_pc(c, sm)
    assert "failure" not in c.get("/api/profiles/status", headers=auth(tok)).json()["pc"]
    assert c.post("/api/sync/heartbeat", json={"outcome": "empty_build"}, headers=auth(tok)).status_code == 200
    pc = c.get("/api/profiles/status", headers=auth(tok)).json()["pc"]
    failure = pc["failure"]
    assert set(failure) == {"class", "text", "at"}
    assert failure["class"] == "empty_build" and failure["text"] == builds.PC_FAILURES["empty_build"]
    assert ISO.fullmatch(failure["at"]) and ISO.fullmatch(pc["last_upload"])
    # the PC installs again: its next report clears it
    assert c.post("/api/sync/heartbeat", json={"outcome": "installed"}, headers=auth(tok)).status_code == 200
    assert "failure" not in c.get("/api/profiles/status", headers=auth(tok)).json()["pc"]


def test_the_hubs_own_flag_has_no_time(c, sm):  # noqa: F811
    tok = token()
    assert put_zip(c, tok, "live", zip_of({"base/x.json": "{}"})).status_code == 200
    for pid in list(registry.load()):
        registry.remove(pid)
    built(c, tok, sm)
    assert builds.current()["presets"] == 0
    failure = c.get("/api/profiles/status", headers=auth(tok)).json()["pc"]["failure"]
    assert failure == {"class": "empty_build", "text": builds.PC_FAILURES["empty_build"], "at": None}


def test_phone_web_view_carries_the_failure(c, sm):  # noqa: F811
    tok = _sync_pc(c, sm)
    assert "pc_failure" not in presets.status(sm)
    assert c.post("/api/sync/heartbeat", json={"outcome": "error_crash"}, headers=auth(tok)).status_code == 200
    failure = presets.status(sm)["pc_failure"]
    assert failure["class"] == "error_crash" and failure["text"] == builds.PC_FAILURES["error_crash"]
    assert ISO.fullmatch(failure["at"])
    assert failure == c.get("/api/profiles/status", headers=auth(tok)).json()["pc"]["failure"]


def test_phone_web_view_hub_flag_has_no_time(c, sm):  # noqa: F811
    tok = token()
    assert put_zip(c, tok, "live", zip_of({"base/x.json": "{}"})).status_code == 200
    for pid in list(registry.load()):
        registry.remove(pid)
    built(c, tok, sm)
    assert presets.status(sm)["pc_failure"] == {"class": "empty_build", "text": builds.PC_FAILURES["empty_build"],
                                                "at": None}


def _failure(c, tok):  # noqa: F811
    return c.get("/api/profiles/status", headers=auth(tok)).json()["pc"].get("failure")


def test_an_install_report_after_the_failure_clears_it(c, sm):  # noqa: F811
    """A lost "it works again" heartbeat leaves no stale failure: the PC's later install of the current build clears
    it, as an upload or install ends a slicer wait."""
    tok = _sync_pc(c, sm)
    stamp = builds.current()["stamp"]
    assert c.post("/api/sync/heartbeat", json={"outcome": "error_crash"}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok)["class"] == "error_crash"
    TB.tick()
    assert c.post("/api/sync/installed", json={"stamp": stamp}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok) is None


def test_an_install_of_an_older_build_keeps_a_newer_failure(c, sm):  # noqa: F811
    tok = _sync_pc(c, sm)
    old = builds.current()["stamp"]
    TB.tick()
    builds.request_rebuild("again")
    assert builds.run_build(sm, now=TG.NOW + 60)["ok"]
    new = builds.current()["stamp"]
    assert new != old
    assert c.post("/api/sync/heartbeat", json={"outcome": "error_server"}, headers=auth(tok)).status_code == 200
    TB.tick()
    assert c.post("/api/sync/installed", json={"stamp": old}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok)["class"] == "error_server"
    TB.tick()
    assert c.post("/api/sync/installed", json={"stamp": new}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok) is None


def test_an_install_before_the_failure_keeps_it(c, sm):  # noqa: F811
    tok = _sync_pc(c, sm)
    stamp = builds.current()["stamp"]
    assert c.post("/api/sync/installed", json={"stamp": stamp}, headers=auth(tok)).status_code == 200
    TB.tick()
    assert c.post("/api/sync/heartbeat", json={"outcome": "empty_build"}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok)["class"] == "empty_build"


def test_a_cleared_failure_stays_cleared_when_a_newer_build_exists(c, sm):  # noqa: F811
    tok = _sync_pc(c, sm)
    assert c.post("/api/sync/heartbeat", json={"outcome": "error_crash"}, headers=auth(tok)).status_code == 200
    TB.tick()
    assert c.post("/api/sync/installed", json={"stamp": builds.current()["stamp"]}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok) is None
    TB.tick()
    assert put_zip(c, tok, "live", zip_of({"base/y.json": "{}"})).status_code == 200
    assert builds.run_build(sm, now=TG.NOW + 60)["ok"]
    assert _failure(c, tok) is None


def test_a_crash_reported_after_an_install_shows(c, sm):  # noqa: F811
    """A run that installs and then fails: the failure is newer than the install report, so it shows."""
    tok = _sync_pc(c, sm)
    assert c.post("/api/sync/installed", json={"stamp": builds.current()["stamp"]}, headers=auth(tok)).status_code == 200
    TB.tick()
    assert c.post("/api/sync/heartbeat", json={"outcome": "error_crash"}, headers=auth(tok)).status_code == 200
    assert _failure(c, tok)["class"] == "error_crash"


def test_another_pcs_install_report_is_refused_and_keeps_the_failure(c, sm):  # noqa: F811
    tok = _sync_pc(c, sm)
    assert c.post("/api/sync/heartbeat", json={"outcome": "error_crash"}, headers=auth(tok)).status_code == 200
    TB.tick()
    other = token()
    r = c.post("/api/sync/installed", json={"stamp": builds.current()["stamp"]}, headers=auth(other))
    assert r.status_code == 409
    assert _failure(c, tok)["class"] == "error_crash"
