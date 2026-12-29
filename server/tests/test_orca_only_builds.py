"""A PC with only Orca Slicer, on which Bambu Studio was never installed, gets its presets from a build.
SW_TEST_PC_ROOT names another checkout's folder that holds `pc-sync` (an older release) to run that PC Sync."""
import asyncio
import io
import json
import os
import sys
from pathlib import Path

import pytest

from spoolwarden import config, profiles_api
from spoolwarden.bridge import loading
from spoolwarden.cli import cmd_catalog_presets, cmd_config, common, context
from spoolwarden.enterprise.store import import_registry
from spoolwarden.profiles import builds
from spoolwarden.setup_console import presets_tab
from spoolwarden.web import presets as web_presets, printers_app
from spoolwarden.web.slots import SlotError

import test_builds as TB
import test_builds_orca as TBO
import test_generate as TG
import test_generate_orca as TGO
from moved_store_fixtures import moved_pg  # noqa: F401  (the fixture)
from test_builds import env  # noqa: F401  (the fixture)
from test_loading import SERIAL, fil, report, rig, sm, spool  # noqa: F401  (rig's parts are fixtures)

PC_ROOT = Path(os.environ.get("SW_TEST_PC_ROOT") or Path(__file__).resolve().parents[2])  # checkout PC Sync runs from
sys.path[:0] = [str(PC_ROOT / "pc-sync"), str(PC_ROOT / "pc-sync" / "tests")]

import orca_fixture  # noqa: E402
from sw_sync import client, store, sync  # noqa: E402
from sw_sync.studio import StudioFolders  # noqa: E402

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


def _asks(orca_hash: str | None = None, device: str = "a") -> None:
    """The rebuild request of a sync PC that found no Bambu Studio."""
    builds.request_rebuild("pc sync", orca_live_hash=orca_hash, device_id=device)


def _orca_pc() -> None:
    """What a PC with only Orca Slicer sends: Orca's presets, then the request for a build."""
    TBO.orca_synced()
    _asks(builds.meta()["orca_live_hash"])


def test_a_pc_with_only_orca_slicer_gets_presets(hub):
    _orca_pc()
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
    _orca_pc()
    TB.tick()
    builds.store_upload("orca_live", io.BytesIO(TB.zip_of({"other.json": "{}"})), device_id="a", user_id=TBO.OUSER)
    assert builds.status()["pc"]["last_upload"] == builds.meta()["orca_live_at"] > builds.meta()["orca_system_at"]


def test_without_orca_presets_asked_for_the_build_says_it_has_none(hub):
    config.save({"slicer_printers": [], "presets_orca": False})
    _orca_pc()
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
    assert result["waiting"] is True and builds.state_view("a")["last_attempt"]["wait"] == "presets_wait_sync", result
    assert "install and pair" not in result["error"]


class PcHub(client.Client):
    """PC Sync's own client, with each request answered by the Hub's code."""

    def __init__(self):
        self.reports: list = []  # the install reports the Hub took

    def state(self):
        return profiles_api._state_view("a")

    def upload(self, kind, data, **kw):
        return {kind + "_hash": builds.store_upload(kind, io.BytesIO(data), device_id="a", **kw)}

    def rebuild(self, live_hash, orca_live_hash=None):
        builds.request_rebuild("sync", live_hash, orca_live_hash=orca_live_hash, device_id="a")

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


def test_pc_sync_reads_a_packed_orca_slicer(hub, tmp_path):
    """Orca Slicer 2.5 keeps BBL.opc and no unpacked folder: the Hub gets the same presets from it."""
    system = {f"{n}.json": {"name": n, **cfg} for n, cfg in TGO.orca_bbl().items()}
    pack = orca_fixture.vendor_opc(orca_fixture.as_presets(system))
    orca = orca_fixture.make(tmp_path / "appdata", pack=pack, install=tmp_path / "pf" / "OrcaSlicer",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    sync.run_once(PcHub(), None, dirs, running=lambda: False, now=T_PC, orca=orca, orca_running=lambda: False)
    built = builds.run_build(hub, now=TG.NOW)
    assert built["ok"] is True, built
    h2d = [r for r in _rows(built["stamp"], "orca") if r["printer"] == H2D]
    assert h2d and all(r["parent"] in TGO.orca_bbl() for r in h2d), built["problems"]


def _orca_off() -> None:
    """The Hub's default: neither kind of Orca Slicer preset is asked for."""
    config.save({"slicer_printers": [], "presets_orca": False})


def test_orca_only_pc_is_told_that_orca_presets_are_off(hub, tmp_path, capsys):
    _orca_off()
    orca = orca_fixture.make(tmp_path / "appdata", install=tmp_path / "pf" / "OrcaSlicer",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    sync.run_once(PcHub(), None, dirs, running=lambda: False, now=T_PC, orca=orca, orca_running=lambda: False)
    off, on = (builds._words(key) for key in builds.WAIT_KEYS[:2])
    result = builds.run_build(hub, now=TG.NOW)
    assert result["waiting"] is True and result["error"] == off and "presets_orca" in off, result
    assert builds.state_view("a")["last_attempt"]["error"] == off
    assert web_presets.status(_Spools())["build_wait"] == "presets_wait_orca_off"
    assert presets_tab._view()["last_attempt"]["wait"] == "presets_wait_orca_off"
    cmd_catalog_presets.cmd_profiles_status()
    assert off.split(".")[0] in " ".join(capsys.readouterr().out.split())
    body = {"last_attempt": builds._state()["last_attempt"], "handled": {"started": 1.0}}
    assert import_registry._waiting_build(body)
    config.save({"slicer_printers": [], "presets_orca": True})     # turned on, nothing of Orca's sent yet
    assert builds.state_view("a")["last_attempt"]["error"] == on


def test_a_pc_with_bambu_studio_is_told_what_it_was_told_before(hub):
    _orca_off()
    builds.request_rebuild("pc sync", "a" * 64, device_id="a")
    assert builds.run_build(hub, now=TG.NOW)["error"] == builds.NO_SYSTEM
    builds.store_upload("live", io.BytesIO(TB.zip_of({"keep.json": "{}"})), device_id="a", user_id="1")
    builds.request_rebuild("pc sync", device_id="a")
    assert "no_studio" not in builds.meta()
    assert builds.run_build(hub, now=TG.NOW)["error"] == builds.NO_SYSTEM


def test_a_build_request_of_the_hub_itself_says_nothing_about_the_pc(hub):
    builds.request_rebuild("intake")
    assert not builds.without_studio()


class _Spools:
    """An inventory with no filament, for the phone page's status."""

    def get(self, _path):
        return []


@pytest.mark.parametrize("never_studio", [True, False])
def test_a_load_says_why_there_is_no_preset(rig, sm, fil, never_studio):
    manager, _printer, _client = rig
    if never_studio:
        builds.request_rebuild("pc sync", device_id="a")
    with pytest.raises(loading.NoPreset) as refused:
        loading.load(manager, sm, SERIAL, "A2", spool(sm, fil, "Rack 1")["id"], False)
    assert (builds.SLOT_NEEDS_STUDIO in str(refused.value)) is never_studio
    assert str(refused.value).count("slot left unchanged") == 1


@pytest.mark.parametrize("why", [True, False])
def test_the_phone_keeps_the_hubs_own_reason_for_a_refused_load(why):
    said = "no preset; slot left unchanged" + (f". {builds.SLOT_NEEDS_STUDIO}" if why else "")

    class Intake:
        def api(self, fn):
            return fn

    class App:
        intake = Intake()

    async def refuse(_request):
        raise SlotError(said, code="no_preset", http=409)

    reply = asyncio.run(printers_app.PrintersApp.guard(App(), refuse)(None))
    assert json.loads(reply.body)["error"] == (said if why else printers_app.REFUSALS["no_preset"])


@pytest.mark.parametrize("command", ["presets_orca", "slicer_printers"])
def test_the_command_the_wait_names_gets_the_presets(hub, tmp_path, monkeypatch, command):
    _orca_off()
    monkeypatch.setattr(context, "_no_systemd", lambda: True)    # no root, no units
    system = {f"{n}.json": cfg for n, cfg in TGO.orca_bbl().items()}
    orca = orca_fixture.make(tmp_path / "appdata", system=system, install=tmp_path / "pf" / "OrcaSlicer",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    pc = PcHub()

    def run(at: float) -> str:
        return sync.run_once(pc, None, dirs, running=lambda: False, now=at, orca=orca, orca_running=lambda: False)

    run(T_PC)
    said = builds.run_build(hub, now=TG.NOW)["error"]
    if command == "presets_orca":
        assert "sudo spoolwarden config set presets_orca on" in said
        assert cmd_config.cmd_config_set("presets_orca", "on") == 0
    else:
        assert "sudo spoolwarden config set slicer_printers --file printers.json" in said
        printers = tmp_path / "printers.json"
        printers.write_text(json.dumps([TGO.SV08]), encoding="utf-8")
        assert cmd_config.cmd_config_set("slicer_printers", None, str(printers)) == 0
    run(T_PC + 600)
    built = builds.run_build(hub, now=TG.NOW)
    assert built["ok"] is True and _rows(built["stamp"], "orca"), built


def _bambu(tmp_path: Path) -> StudioFolders:
    """A PC's Bambu Studio folders, holding one preset of the user's and one of the system's."""
    root = tmp_path / "BambuStudio"
    user, system = root / "user" / "1" / "filament", root / "system" / "BBL" / "filament"
    for folder in (user, system):
        folder.mkdir(parents=True)
        (folder / "keep.json").write_text("{}", encoding="utf-8")
    return StudioFolders(root=root, variant="BambuStudio", user_id="1", user_filament=user, system_filament=system)


def test_a_bambu_studio_folder_that_cannot_be_read_is_not_a_missing_bambu_studio(hub, tmp_path, monkeypatch):
    system = {f"{n}.json": cfg for n, cfg in TGO.orca_bbl().items()}
    orca = orca_fixture.make(tmp_path / "appdata", system=system, install=tmp_path / "pf" / "OrcaSlicer",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    bambu = _bambu(tmp_path)
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    tree_hash = sync.Run._tree_hash

    def refused(self, folder):
        if folder == bambu.user_filament:
            raise PermissionError(13, "Permission denied", str(folder))
        return tree_hash(self, folder)

    monkeypatch.setattr(sync.Run, "_tree_hash", refused)
    with pytest.raises(PermissionError):
        sync.run_once(PcHub(), bambu, dirs, running=lambda: False, now=T_PC, orca=orca, orca_running=lambda: False)
    assert builds.meta()["orca_system_hash"]                 # Orca Slicer's presets did arrive
    result = builds.run_build(hub, now=TG.NOW)
    assert result["waiting"] is True, result
    assert builds.state_view("a")["last_attempt"]["wait"] == "presets_wait_sync"
    assert not builds.without_studio()


def test_an_orca_upload_cut_off_does_not_say_to_pair(hub, tmp_path):
    system = {f"{n}.json": cfg for n, cfg in TGO.orca_bbl().items()}
    orca = orca_fixture.make(tmp_path / "appdata", system=system, install=tmp_path / "pf" / "OrcaSlicer",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()

    class CutOff(PcHub):
        def upload(self, kind, data, **kw):
            if kind == "orca_system":
                raise client.Offline("cut off")
            return super().upload(kind, data, **kw)

    with pytest.raises(client.Offline):
        sync.run_once(CutOff(), None, dirs, running=lambda: False, now=T_PC, orca=orca, orca_running=lambda: False)
    result = builds.run_build(hub, now=TG.NOW)
    assert result["waiting"] is True, result
    assert builds.state_view("a")["last_attempt"]["wait"] == "presets_wait_sync"
    assert "install and pair" not in result["error"]


def test_a_further_pc_with_bambu_studio_is_told_that_the_sync_pc_has_none(hub, tmp_path):
    _orca_pc()
    assert builds.run_build(hub, now=TG.NOW)["ok"] is True
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    said: list = []  # what the run printed

    class Second(PcHub):
        def build(self, stamp):
            raise AssertionError("nothing in this build is for this PC")

    outcome = sync.run_once(Second(), _bambu(tmp_path), dirs, running=lambda: False, now=T_PC, echo=said.append,
                            role="secondary")
    assert outcome == "no_build", said
    assert any(sync.NO_BAMBU_BUILD in line for line in said), said


def test_a_stored_wait_is_known_by_its_key_not_its_words(hub):
    _orca_off()
    _asks()
    builds.run_build(hub, now=TG.NOW)
    old = {"at": 1.0, "ok": False, "error": "an older wording", "wait": "presets_wait_orca_off"}
    builds._set_state(last_attempt=old)
    view = builds.state_view("a")["last_attempt"]
    assert view["error"] == builds._words("presets_wait_orca_off")
    assert web_presets.status(_Spools())["build_wait"] == "presets_wait_orca_off"
    assert common._attempt_failed({"last_attempt": old}) is None
    assert import_registry._waiting_build({"last_attempt": old, "handled": {"started": 1.0}})
    failed = {"at": 1.0, "ok": False, "error": "OSError: disk full"}
    assert not import_registry._waiting_build({"last_attempt": failed, "handled": {"started": 1.0}})


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("hub", ["database"], indirect=True)
def test_a_request_of_an_unpaired_pc_leaves_nothing(hub):
    with pytest.raises(builds.NotPaired):
        _asks(device="gone")
    assert "no_studio" not in builds.meta()
    _asks()
    assert builds.meta()["no_studio"] is True
