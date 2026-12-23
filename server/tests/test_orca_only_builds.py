"""A PC with only Orca Slicer, on which Bambu Studio was never installed, gets its presets from a build.
SW_TEST_PC_ROOT names another checkout's folder that holds `pc-sync` (an older release) to run that PC Sync."""
import io
import os
import sys
from pathlib import Path

import pytest

from spoolwarden import config, profiles_api
from spoolwarden.profiles import builds

import test_builds as TB
import test_builds_orca as TBO
import test_generate as TG
import test_generate_orca as TGO
from moved_store_fixtures import moved_pg  # noqa: F401  (the fixture)
from test_builds import env  # noqa: F401  (the fixture)

PC_ROOT = Path(os.environ.get("SW_TEST_PC_ROOT") or Path(__file__).resolve().parents[2])  # checkout PC Sync runs from
sys.path[:0] = [str(PC_ROOT / "pc-sync"), str(PC_ROOT / "pc-sync" / "tests")]

import orca_fixture  # noqa: E402
from sw_sync import client, store, sync  # noqa: E402

H2D = "Bambu Lab H2D"  # the Bambu printer of the test Hub
T_PC = 1_800_000_000.0  # the PC's clock at its first run


@pytest.fixture(params=["file", pytest.param("database", marks=pytest.mark.datastore_legacy_split)])
def hub(request, monkeypatch, tmp_path):
    """The test Hub's inventory, in each storage mode, with Orca presets asked for both kinds of printer."""
    if request.param == "database":
        request.getfixturevalue("moved_pg")
    sm = request.getfixturevalue("env")
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    config.save({"slicer_printers": [TGO.SV08], "presets_orca": True})
    return sm


def _rows(stamp: str, tree: str) -> list[dict]:
    """The build's preset rows of one slicer."""
    return [r for r in builds.manifest(stamp)["presets"] if (r.get("target") == "orca") == (tree == "orca")]


def test_a_pc_with_only_orca_slicer_gets_presets(hub):
    TBO.orca_synced()
    result = builds.run_build(hub, now=TG.NOW)
    assert result["ok"] is True, result
    stamp = result["stamp"]
    assert _rows(stamp, "base") == []
    h2d = [r for r in _rows(stamp, "orca") if r["printer"] == H2D]
    assert h2d, result["problems"]
    assert all(r["parent"] in TGO.orca_bbl() for r in h2d), h2d  # Orca Slicer's own system presets, by name
    problems = builds.manifest(stamp)["problems"]
    assert not any("no Bambu parent" in p or p.endswith(f"no {H2D} presets") for p in problems), problems
    builds.record_installed(stamp, "a", ["orca"])
    view = builds.status()
    assert view["orca_presets"] and not view["presets"]
    assert view["pc"]["last_upload"] == builds.meta()["orca_live_at"]  # "last reported" moves with Orca Slicer
    assert "failure" not in view["pc"]


def test_last_reported_takes_the_later_orca_upload(hub):
    TBO.orca_synced()
    TB.tick()
    builds.store_upload("orca_live", io.BytesIO(TB.zip_of({"other.json": "{}"})), device_id="a", user_id=TBO.OUSER)
    assert builds.status()["pc"]["last_upload"] == builds.meta()["orca_live_at"] > builds.meta()["orca_system_at"]


def test_without_orca_presets_asked_for_the_build_says_it_has_none(hub):
    config.save({"slicer_printers": [], "presets_orca": False})
    TBO.orca_synced()
    result = builds.run_build(hub, now=TG.NOW)
    assert result["ok"] is True, result
    assert builds.status()["pc"]["failure"]["class"] == "empty_build"


def test_a_pc_that_sent_bambu_studio_presets_still_waits_for_its_system_presets(hub):
    builds.store_upload("live", io.BytesIO(TB.zip_of({"keep.json": "{}"})), device_id="a", user_id="1")
    TBO.orca_synced()
    result = builds.run_build(hub, now=TG.NOW)
    assert result["waiting"] is True and result["error"] == builds.NO_SYSTEM, result


def test_orca_live_presets_alone_are_not_enough(hub):
    builds.store_upload("orca_live", io.BytesIO(TB.zip_of({"keep.json": "{}"})), device_id="a", user_id=TBO.OUSER)
    result = builds.run_build(hub, now=TG.NOW)
    assert result["waiting"] is True and result["error"] == builds.NO_SYSTEM, result


class PcHub(client.Client):
    """PC Sync's own client, with each request answered by the Hub's code."""

    def __init__(self):
        self.reports: list = []  # the install reports the Hub took

    def state(self):
        return profiles_api._state_view("a")

    def upload(self, kind, data, **kw):
        return {kind + "_hash": builds.store_upload(kind, io.BytesIO(data), device_id="a", **kw)}

    def rebuild(self, live_hash, orca_live_hash=None):
        builds.request_rebuild("sync", live_hash, orca_live_hash=orca_live_hash)

    def heartbeat(self, outcome, waiting_since=None, app=None):
        return builds.record_heartbeat("a", outcome, waiting_since, app)

    def build(self, stamp):
        return builds.build_zip(stamp, "xml")

    def installed(self, stamp, *args, **kw):
        trees = args[0] if args else kw.pop("trees", None)
        result = builds.record_installed(stamp, "a", trees, **kw)
        self.reports.append(trees)
        return {"installed": result}


def test_pc_sync_with_only_orca_slicer_installs_the_build(hub, tmp_path):
    system = {f"{n}.json": cfg for n, cfg in TGO.orca_bbl().items()}
    orca = orca_fixture.make(tmp_path / "appdata", system=system, install=tmp_path / "pf" / "OrcaSlicer",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    pc = PcHub()

    def run(at: float) -> str:
        return sync.run_once(pc, None, dirs, running=lambda: False, now=at, orca=orca, orca_running=lambda: False)

    first = run(T_PC)
    built = builds.run_build(hub, now=TG.NOW)
    assert built["ok"] is True, (first, built)
    second = run(T_PC + 600)
    names = sorted(r["name"] for r in _rows(built["stamp"], "orca"))
    assert second == "installed" and names, (first, second)
    assert sorted(p.stem for p in orca.user_filament.glob("*.json")) == names
    assert pc.reports
    assert builds.status()["installed"]
    assert "failure" not in builds.status()["pc"]
