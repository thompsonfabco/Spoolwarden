"""One sync run with Orca Slicer present (or not): uploads, install of the orca/ tree, rebuild triggers."""
import ctypes
import io
import json
import os
import sys
import zipfile

import pytest

import orca_fixture
import studio_fixture
from sw_sync import statexml
from sw_sync import __main__ as cli
from sw_sync import client, installer, store, sync, sync_io, treehash
from test_sync import INFO, PRESET, STAMP, T0, FakeClient

N = "Acme PLA @SV08 MAX 0.4"
OPRESET = {"name": N, "inherits": "Generic PLA @System", "from": "User", "filament_id": "Pabcdef1",
           "filament_flow_ratio": ["0.98"], "nozzle_temperature": ["215"]}
OINFO = {"sync_info": "", "user_id": orca_fixture.USER_ID, "setting_id": "", "base_id": "RcBNzytWgwRrwXXz"}


class OrcaClient(FakeClient):
    def __init__(self, state, build_zip=None):
        super().__init__(state, build_zip)
        self.fail_kind = {}

    def upload(self, kind, data, user_id=None, partial=None):
        exc = self.fail_kind.get(kind)
        if exc is not None:
            self.calls.append(("upload", kind, user_id))
            raise exc
        return super().upload(kind, data, user_id, partial)

    def rebuild(self, live_hash, orca_live_hash=None):
        self.rebuild_orca = getattr(self, "rebuild_orca", []) + [orca_live_hash]
        return super().rebuild(live_hash)


@pytest.fixture
def env(tmp_path):
    folders = studio_fixture.make(tmp_path / "appdata", base={"Acme PLA @BBL H2D": (PRESET, INFO)})
    orca = orca_fixture.make(tmp_path / "appdata", presets={N: (OPRESET, OINFO)},
                             install=tmp_path / "pf" / "OrcaSlicer 2.5.0",
                             opc=orca_fixture.opc_blob(orca_fixture.LIBRARY))
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    return folders, orca, dirs


def _hashes(folders, orca):
    return (treehash.tree_hash(folders.user_filament), treehash.tree_hash(folders.system_filament),
            treehash.tree_hash(orca.user_filament), sync.zips.orca_system(orca)[1])


def _state(folders, orca, build=None, installed=None, orca_keys=True, orca_target=True):
    live, system, olive, osys = _hashes(folders, orca)
    st = {"owner": "dev1", "you": "dev1", "user_id": folders.user_id, "live_hash": live, "system_hash": system,
          "build": build, "last_attempt": None, "installed": installed, "rebuild_requested": None}
    if orca_keys:
        st.update(orca_live_hash=olive, orca_system_hash=osys, orca_target=orca_target)
    return st


def _zip(stamp=STAMP, live_hash=None, orca_live_hash=None, orca=None, base=None):
    base = base if base is not None else {"Acme PLA @BBL H2D": dict(PRESET, nozzle_temperature=["220"])}
    orca = orca if orca is not None else {N: dict(OPRESET, nozzle_temperature=["225"])}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        meta = {"stamp": stamp, "live_hash": live_hash, "stale": []}
        if orca_live_hash:
            meta["orca_live_hash"] = orca_live_hash
        zf.writestr("BUILD.json", json.dumps(meta))
        for name, data in base.items():
            zf.writestr(f"base/{name}.json", json.dumps(data, indent=4))
            zf.writestr(f"base/{name}.info", "sync_info = \nsetting_id = \n")
        for name, data in orca.items():
            zf.writestr(f"orca/{name}.json", json.dumps(data, indent=4))
            zf.writestr(f"orca/{name}.info", "sync_info = \nsetting_id = \n")
    return buf.getvalue()


def _all(stamp):
    """The owner accepted every update of build `stamp` (the only way an existing preset is written over)."""
    return {"stamp": stamp, "base": ["Acme PLA @BBL H2D"], "orca": [N]}


def _log(dirs):
    return dirs.log_file.read_text(encoding="utf-8") if dirs.log_file.exists() else ""


def _run(c, folders, orca, dirs, now=T0, running=lambda: False, orca_running=lambda: False, **kw):
    return sync.run_once(c, folders, dirs, running=running, now=now, orca=orca, orca_running=orca_running, **kw)


def _uploads(c):
    return [x[1] for x in c.calls if x[0] == "upload"]


def test_orca_trees_uploaded_with_target(env):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(orca_live_hash=None, orca_system_hash=None)
    c = OrcaClient(st)
    assert _run(c, folders, orca, dirs) == "uploaded"
    assert _uploads(c) == ["orca_live", "orca_system"]
    assert ("upload", "orca_live", None) in c.calls                  # no Bambu user id on an Orca upload
    assert f"{N}.json" in c.uploaded["orca_live"]
    assert "OrcaFilamentLibrary/index.json" in c.uploaded["orca_system"]
    assert "BBL/filament/Bambu PLA Basic @BBL H2D.json" in c.uploaded["orca_system"]
    assert "Orca Slicer live presets" in _log(dirs)
    # the server has them now: nothing sent again
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=T0 + 60) == "no_build"
    assert _uploads(c) == []


def _assert_only_the_other_slicer_uploaded(env, broken, break_it):
    """Run once with every tree new to the Hub, after `break_it` made `broken` ("Bambu Studio" or "Orca Slicer")
    unreadable (the Hub's answer is built from the folders before that)."""
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(live_hash=None, system_hash=None, orca_live_hash=None, orca_system_hash=None)
    c = OrcaClient(st)
    break_it()
    if broken == "Bambu Studio":  # Orca Slicer finishes, then the run fails as it does without Orca Slicer
        with pytest.raises(PermissionError):
            _run(c, folders, orca, dirs)
    else:
        _run(c, folders, orca, dirs)
    want = ["orca_live", "orca_system"] if broken == "Bambu Studio" else ["live", "system"]
    assert sorted(_uploads(c)) == want
    assert f"{broken} not synced this run:" in _log(dirs) and "Permission denied" in _log(dirs)


@pytest.mark.parametrize("broken", ["Bambu Studio", "Orca Slicer"])
def test_a_folder_whose_walk_is_refused_stops_only_its_slicer(env, monkeypatch, broken):
    folders, orca, dirs = env
    bad = (folders if broken == "Bambu Studio" else orca).user_filament  # its walk raises
    real = treehash._all_files

    def walk(root):
        if root == bad:
            raise PermissionError(13, "Permission denied", str(root))
        return real(root)

    _assert_only_the_other_slicer_uploaded(env, broken, lambda: monkeypatch.setattr(treehash, "_all_files", walk))


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() == 0, reason="needs Linux file modes and a normal user")
@pytest.mark.parametrize("broken", ["Bambu Studio", "Orca Slicer"])
def test_a_folder_that_cannot_be_searched_stops_only_its_slicer(env, broken):
    folders, orca, dirs = env
    locked = (folders if broken == "Bambu Studio" else orca).user_filament / "locked"

    def lock():
        locked.mkdir()
        (locked / "x.json").write_bytes(b"{}")
        locked.chmod(0o400)  # it can be listed, not searched

    try:
        _assert_only_the_other_slicer_uploaded(env, broken, lock)
    finally:
        if locked.exists():
            locked.chmod(0o700)


def test_old_server_without_orca_keys_gets_no_orca_upload(env):
    folders, orca, dirs = env
    st = _state(folders, orca, orca_keys=False)
    st["live_hash"] = None
    c = OrcaClient(st)
    assert _run(c, folders, orca, dirs) == "uploaded"
    assert _uploads(c) == ["live"]                 # an old server would store target=orca as the Bambu live folder
    assert "does not take Orca Slicer presets" in _log(dirs)
    assert sync_io.load_state(dirs)["orca"]["note"].startswith("the server does not take Orca Slicer presets")
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert _log(dirs).count("does not take Orca Slicer presets") == 1   # noted once, not every run


@pytest.mark.parametrize("status", [400, 404])
def test_orca_upload_refused_skips_orca_quietly(env, status):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(orca_live_hash=None, live_hash=None)
    c = OrcaClient(st)
    c.fail_kind["orca_live"] = client.ApiError(status, "not_found" if status == 404 else "bad_request", "no")
    assert _run(c, folders, orca, dirs) == "uploaded"           # the Bambu Studio part went on
    assert "orca_live" in _uploads(c) and "live" in _uploads(c)
    c.calls.clear()
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert "orca_live" not in _uploads(c)                     # not retried for a while
    if status == 404:
        assert "Orca" in sync_io.load_state(dirs)["orca"]["note"]


def test_orca_running_does_nothing(env):
    folders, orca, dirs = env
    c = OrcaClient(_state(folders, orca))
    assert _run(c, folders, orca, dirs, orca_running=lambda: True) == "studio_running"
    assert c.calls == [("state",), ("heartbeat", "studio_running")]   # the state call (is Orca synced?), then the heartbeat
    assert "Orca Slicer is open" in _log(dirs)


# ---------- B-I2: Orca is synced only when the server makes Orca presets (orca_target) ----------

@pytest.mark.parametrize("target", [False, None])
def test_server_without_orca_target_skips_orca_entirely(env, monkeypatch, target):
    """No Orca printers on the server (orca_target false, or a server without the key): no Orca running check,
    no Orca zip packed, no Orca upload; Bambu Studio syncs with Orca Slicer open."""
    folders, orca, dirs = env
    st = _state(folders, orca, orca_target=bool(target))
    st.update(live_hash=None, orca_live_hash=None, orca_system_hash=None)
    if target is None:
        del st["orca_target"]
    c = OrcaClient(st)
    packed = []
    real_pack, real_sys = sync.zips.pack, sync.zips.orca_system
    monkeypatch.setattr(sync.zips, "pack", lambda root, *a: packed.append(root) or real_pack(root, *a))
    monkeypatch.setattr(sync.zips, "orca_system", lambda *a, **k: packed.append("orca_system") or real_sys(*a, **k))
    assert _run(c, folders, orca, dirs, orca_running=lambda: True) == "uploaded"
    assert _uploads(c) == ["live"]
    assert packed == [folders.user_filament]
    assert "makes no Orca Slicer presets" in sync_io.load_state(dirs)["orca"]["note"]
    _run(c, folders, orca, dirs, now=T0 + 60, orca_running=lambda: True)
    assert _log(dirs).count("makes no Orca Slicer presets") == 1


def test_server_without_orca_target_installs_bambu_only_with_orca_open(env):
    folders, orca, dirs = env
    live = _hashes(folders, orca)[0]
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live}, orca_target=False),
                   _zip(live_hash=live, orca={}))
    assert _run(c, folders, orca, dirs, orca_running=lambda: True) == "installed"
    assert c.trees == [["base"]]
    assert _uploads(c) == ["live"]


def test_orca_absent_is_bambu_only(env):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(live_hash=None, orca_live_hash=None)
    c = OrcaClient(st)
    assert _run(c, folders, None, dirs, orca_running=lambda: True) == "uploaded"
    assert _uploads(c) == ["live"]


def test_install_both_trees_then_report_and_upload_both(env):
    folders, orca, dirs = env
    live, _, olive, _ = _hashes(folders, orca)
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}),
                   _zip(live_hash=live, orca_live_hash=olive))
    c.st["accepted_updates"] = _all(STAMP)          # written over the existing presets
    assert _run(c, folders, orca, dirs) == "installed"
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["225"]
    names = [x[:2] for x in c.calls]
    assert names[-3:] == [("installed", STAMP), ("upload", "live"), ("upload", "orca_live")]
    assert (dirs.installed / "orca" / f"{N}.json").is_file()
    assert "Orca Slicer" in _log(dirs)


def test_orca_live_newer_than_build_asks_for_rebuild_but_installs_bambu_studio(env):
    """the Orca hash never gates the Bambu Studio install; the orca/ tree waits for a matching build."""
    folders, orca, dirs = env
    live = _hashes(folders, orca)[0]
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": "older"}),
                   _zip(live_hash=live, orca_live_hash="older"))
    c.st["accepted_updates"] = _all(STAMP)          # written over the existing presets
    assert _run(c, folders, orca, dirs) == "installed"
    assert ("rebuild", live) in c.calls
    assert c.rebuild_orca == [_hashes(folders, orca)[2]]           # both live hashes
    assert json.loads((folders.user_filament / "base" / "Acme PLA @BBL H2D.json").read_text())[
        "nozzle_temperature"] == ["220"]
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["215"]
    assert "Orca presets not installed this run" in _log(dirs)
    assert not (dirs.installed / "orca").exists()


def test_orca_edit_after_install_asks_for_rebuild(env):
    folders, orca, dirs = env
    live, _, olive, _ = _hashes(folders, orca)
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}),
                   _zip(live_hash=live, orca_live_hash=olive))
    assert _run(c, folders, orca, dirs) == "installed"
    c.st.update(_state(folders, orca, build=c.st["build"], installed={"stamp": STAMP}))
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=T0 + 60) == "up_to_date"
    data = json.loads((orca.user_filament / f"{N}.json").read_text())
    data["filament_flow_ratio"] = ["0.9"]
    (orca.user_filament / f"{N}.json").write_text(json.dumps(data))
    assert _run(c, folders, orca, dirs, now=T0 + 120) == "rebuild_requested"
    assert "orca_live" in _uploads(c)


def test_interrupted_install_not_resumed_after_orca_edit(env):
    folders, orca, dirs = env
    live, _, olive, _ = _hashes(folders, orca)

    def crashing_install(build_dir, folders, dirs, *, running, stamp_now, before_write=None, orca=None,
                         orca_running=None):
        backup = installer._backup(folders.user_filament, dirs.backups, stamp_now)
        installer._backup(orca.user_filament, dirs.orca_backups, backup.name)
        before_write(backup)
        raise OSError("disk full")

    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}),
                   _zip(live_hash=live, orca_live_hash=olive))
    with pytest.raises(OSError):
        _run(c, folders, orca, dirs, install=crashing_install)
    assert statexml.exists(sync_io.marker_path(dirs))
    data = json.loads((orca.user_filament / f"{N}.json").read_text())
    data["filament_flow_ratio"] = ["0.9"]                       # edited in Orca after the crash
    (orca.user_filament / f"{N}.json").write_text(json.dumps(data))
    c.calls.clear()
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert not statexml.exists(sync_io.marker_path(dirs))
    assert "edited in Orca Slicer since" in _log(dirs)


def test_orca_too_large_does_not_stop_the_bambu_sync(env, monkeypatch):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(live_hash=None, orca_live_hash=None)
    c = OrcaClient(st)
    real = sync.zips.pack

    def pack(root, max_bytes=None, generated=frozenset()):
        if root == orca.user_filament:
            raise sync.zips.TooLarge(f"{root} is too large to upload")
        return real(root, max_bytes)

    monkeypatch.setattr(sync.zips, "pack", pack)
    assert _run(c, folders, orca, dirs) == "uploaded"
    assert _uploads(c) == ["live"]
    assert "Orca Slicer not synced this run" in _log(dirs)


def test_orca_live_upload_names_the_partial_build(env):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(live_hash=None, orca_live_hash=None)
    c = OrcaClient(st)
    sync_io.save_state(dirs, {"partial": {"stamp": STAMP, "at": T0}})
    _run(c, folders, orca, dirs)
    assert ("upload", "orca_live", None, STAMP) in c.calls
    assert ("upload", "live", folders.user_id, STAMP) in c.calls


def test_orca_unreadable_opc_does_not_stop_the_bambu_sync(env, monkeypatch):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(live_hash=None, orca_system_hash=None)
    c = OrcaClient(st)

    def broken(opc):
        raise PermissionError(13, "Permission denied", str(opc))

    monkeypatch.setattr(sync.zips, "library_index", broken)
    assert _run(c, folders, orca, dirs) == "uploaded"
    assert _uploads(c) == ["live"]
    assert "Orca Slicer not synced this run" in _log(dirs) and "Permission denied" in _log(dirs)


def _matching(folders, orca):
    live, _, olive, _ = _hashes(folders, orca)
    return live, olive


def test_orca_pack_failure_skips_the_orca_install_and_backs_off(env, monkeypatch):
    """the Orca live folder cannot be packed (too large): Bambu Studio installs, orca/ does not, and
    the Orca pack is not tried again for 6 h (orca_live_owed included)."""
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    st = _state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive})
    st["orca_live_hash"] = "server-has-another"
    c = OrcaClient(st, _zip(live_hash=live, orca_live_hash=olive))
    real, tries = sync.zips.pack, []

    def pack(root, max_bytes=None, generated=frozenset()):
        if root == orca.user_filament:
            tries.append(root)
            raise sync.zips.TooLarge(f"{root} is too large to upload")
        return real(root, max_bytes)

    monkeypatch.setattr(sync.zips, "pack", pack)
    assert _run(c, folders, orca, dirs) == "installed"
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["215"]
    assert "Orca presets not installed this run" in _log(dirs)
    assert "orca_live" not in _uploads(c) and tries
    st2 = sync_io.load_state(dirs)
    st2["orca_live_owed"] = True
    sync_io.save_state(dirs, st2)
    tries.clear()
    c.calls.clear()
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert not tries and "orca_live" not in _uploads(c)          # backed off, owed or not
    tries.clear()
    _run(c, folders, orca, dirs, now=T0 + sync.UPLOAD_BACKOFF + 61)
    assert tries                                                   # tried again after 6 h


def test_orca_upload_refused_backs_off_and_bambu_studio_still_installs(env):
    """a 400 on the Orca live upload: no orca/ install, no rebuild asked for Orca, Bambu Studio
    installed; orca_live_owed never bypasses the 6 h backoff."""
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    st = _state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": "older"})
    st["orca_live_hash"] = "older"
    c = OrcaClient(st, _zip(live_hash=live, orca_live_hash="older"))
    c.st["accepted_updates"] = _all(STAMP)          # written over the existing presets
    c.fail_kind["orca_live"] = client.ApiError(400, "bad_zip", "no")
    assert _run(c, folders, orca, dirs) == "installed"
    assert not [x for x in c.calls if x[0] == "rebuild"]
    assert json.loads((folders.user_filament / "base" / "Acme PLA @BBL H2D.json").read_text())[
        "nozzle_temperature"] == ["220"]
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["215"]
    assert "Orca presets not installed this run" in _log(dirs)
    st2 = sync_io.load_state(dirs)
    st2["orca_live_owed"] = True
    sync_io.save_state(dirs, st2)
    c.st.update(installed={"stamp": STAMP})
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=T0 + 60) in ("up_to_date", "uploaded")
    assert "orca_live" not in _uploads(c)


# ---------- the install report says which trees went in ----------

def test_install_report_names_both_trees(env):
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}),
                   _zip(live_hash=live, orca_live_hash=olive))
    assert _run(c, folders, orca, dirs) == "installed"
    assert c.trees == [["base", "orca"]]


def test_install_report_names_base_only_when_orca_did_not_go_in(env):
    folders, orca, dirs = env
    live = _hashes(folders, orca)[0]
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": "older"}),
                   _zip(live_hash=live, orca_live_hash="older"))
    assert _run(c, folders, orca, dirs) == "installed"
    assert c.trees == [["base"]]


def test_resumed_install_reports_the_trees_it_was_started_with(env):
    folders, orca, dirs = env
    live = _hashes(folders, orca)[0]

    def crashing_install(build_dir, folders, dirs, *, running, stamp_now, before_write=None, orca=None,
                         orca_running=None):
        assert orca is None                                    # started base/ only
        backup = installer._backup(folders.user_filament, dirs.backups, stamp_now)
        before_write(backup)
        raise OSError("disk full")

    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": "older"}),
                   _zip(live_hash=live, orca_live_hash="older"))
    with pytest.raises(OSError):
        _run(c, folders, orca, dirs, install=crashing_install)
    assert statexml.read(sync_io.marker_path(dirs))["orca"] is False
    assert _run(c, folders, orca, dirs, now=T0 + 60) == "installed"
    assert c.trees == [["base"]]
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["215"]


def test_owed_report_keeps_its_trees(env):
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}),
                   _zip(live_hash=live, orca_live_hash=olive))
    c.fail_kind = {}
    real = c.installed

    def failing(stamp, trees=None, written=None, install_id=None):
        raise client.ApiError(503, "unavailable", "down")

    c.installed = failing
    with pytest.raises(client.ApiError):
        _run(c, folders, orca, dirs)
    assert sync_io.load_state(dirs)["report_trees"] == ["base", "orca"]
    c.installed = real
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert c.trees[0] == ["base", "orca"] and "report_trees" not in sync_io.load_state(dirs)


# ---------- B-I1: an Orca upload that was refused recovers: the installed build's Orca presets catch up ----------

def test_refused_orca_upload_recovers_and_asks_for_a_rebuild(env):
    """Orca live upload refused (400) -> the build (made from older Orca presets) is installed base/ only. After
    the backoff the upload goes through; the build is still the installed one, but its orca/ never went in and
    was not made from these Orca presets: a rebuild is asked for (not `up_to_date`), then that build installs
    both trees."""
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    st = _state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": "older"})
    st["orca_live_hash"] = "older"
    c = OrcaClient(st, _zip(live_hash=live, orca_live_hash="older"))
    c.st["accepted_updates"] = _all(STAMP)          # written over the existing presets
    c.fail_kind["orca_live"] = client.ApiError(400, "bad_zip", "no")
    assert _run(c, folders, orca, dirs) == "installed"
    assert c.trees == [["base"]]
    # recovered: the server takes the Orca upload now
    c.fail_kind = {}
    c.calls.clear()
    t = T0 + sync.UPLOAD_BACKOFF + 60
    assert _run(c, folders, orca, dirs, now=t) == "rebuild_requested"
    assert "orca_live" in _uploads(c)
    assert c.rebuild_orca[-1] == olive
    # the server builds from both live folders: both trees install
    live2 = treehash.tree_hash(folders.user_filament)
    c.st["build"] = {"stamp": "20261102-020000", "live_hash": live2, "orca_live_hash": olive}
    c.zip = _zip(stamp="20261102-020000", live_hash=live2, orca_live_hash=olive)
    c.st["accepted_updates"] = _all("20261102-020000")
    assert _run(c, folders, orca, dirs, now=t + 60) == "installed"
    assert c.trees[-1] == ["base", "orca"]
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["225"]


def test_installed_build_whose_orca_tree_did_not_go_in_installs_it_once_orca_syncs(env, monkeypatch):
    """The build was made from this PC's Orca presets, but Orca could not be synced on the run that installed it
    (pack failure): once Orca syncs again, the same build's orca/ tree is installed and reported."""
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    st = _state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive})
    st["orca_live_hash"] = "server-has-another"
    c = OrcaClient(st, _zip(live_hash=live, orca_live_hash=olive))
    c.st["accepted_updates"] = _all(STAMP)          # written over the existing presets
    real = sync.zips.pack

    def pack(root, max_bytes=None, generated=frozenset()):
        if root == orca.user_filament:
            raise sync.zips.TooLarge(f"{root} is too large to upload")
        return real(root, max_bytes)

    monkeypatch.setattr(sync.zips, "pack", pack)
    assert _run(c, folders, orca, dirs) == "installed"
    assert c.trees == [["base"]]
    monkeypatch.setattr(sync.zips, "pack", real)
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=T0 + sync.UPLOAD_BACKOFF + 60) == "installed"
    assert c.trees[-1] == ["base", "orca"]
    assert json.loads((orca.user_filament / f"{N}.json").read_text())["nozzle_temperature"] == ["225"]
    # and then it is settled: no rebuild, no further install
    c.st["orca_live_hash"] = treehash.tree_hash(orca.user_filament)
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=T0 + sync.UPLOAD_BACKOFF + 120) in ("up_to_date", "uploaded")
    assert not [x for x in c.calls if x[0] in ("rebuild", "installed")]


def test_catch_up_of_a_build_without_an_orca_tree_happens_once(env, monkeypatch):
    """A build made from these Orca presets that has no orca/ tree (no Orca printers yet): the catch-up installs it
    once with Orca considered, then the build counts as settled (no install on every run)."""
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    st = _state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive})
    st["orca_live_hash"] = "server-has-another"
    c = OrcaClient(st, _zip(live_hash=live, orca_live_hash=olive, orca={}))
    real = sync.zips.pack

    def pack(root, max_bytes=None, generated=frozenset()):
        if root == orca.user_filament:
            raise sync.zips.TooLarge(f"{root} is too large to upload")
        return real(root, max_bytes)

    monkeypatch.setattr(sync.zips, "pack", pack)
    assert _run(c, folders, orca, dirs) == "installed"
    monkeypatch.setattr(sync.zips, "pack", real)
    t = T0 + sync.UPLOAD_BACKOFF + 60
    assert _run(c, folders, orca, dirs, now=t) == "installed"          # the catch-up, Orca considered
    c.st["orca_live_hash"] = treehash.tree_hash(orca.user_filament)
    c.calls.clear()
    assert _run(c, folders, orca, dirs, now=t + 60) in ("up_to_date", "uploaded")
    assert not [x for x in c.calls if x[0] in ("installed", "build")]


# ---------- a Bambu Studio failure with Orca Slicer synced ends the run as it does without Orca Slicer ----------

def _hold(path):
    """Keep `path` from being opened, as another program would; returns the release."""
    if os.name != "nt":
        path.chmod(0)
        return lambda: path.chmod(0o600)
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)  # read access, shared with nobody
    assert handle not in (None, ctypes.c_void_p(-1).value)
    return lambda: kernel.CloseHandle(ctypes.c_void_p(handle))


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root opens a file of any mode")
@pytest.mark.parametrize("orca_on", [True, False])
def test_a_locked_bambu_preset_fails_the_run_the_same_with_and_without_orca(env, monkeypatch, capsys, orca_on):
    folders, orca, dirs = env
    st = _state(folders, orca)
    st.update(live_hash=None, system_hash=None, orca_live_hash=None, orca_system_hash=None)
    c = OrcaClient(st)
    told = []  # what the Hub is told
    monkeypatch.setattr(c, "heartbeat", lambda outcome, *a: told.append(outcome))
    store.save_config(dirs, {"host": "127.0.0.1", "port": 9, "fp": "ab" * 32})
    store.save_token(dirs, "test-token")
    monkeypatch.setattr(cli, "_settle_pair", lambda d, cfg, tok, echo: (cfg, tok))
    monkeypatch.setattr(cli.studio, "primary", lambda *a, **k: (folders, None))
    monkeypatch.setattr(cli, "_secondaries", lambda *a, **k: ([], False))
    monkeypatch.setattr(cli, "_locate_orca", lambda *a, **k: orca if orca_on else None)
    monkeypatch.setattr(cli, "_sync_client", lambda *a, **k: c)
    monkeypatch.setattr(cli.studio, "running", lambda: False)
    monkeypatch.setattr(cli.studio, "orca_running", lambda: False)
    preset = folders.user_filament / "base" / "Acme PLA @BBL H2D.json"

    def once():
        c.calls.clear()
        told.clear()
        capsys.readouterr()
        code = cli.cmd_run(dirs, folders.root.parent, False)
        said = capsys.readouterr().out
        cli.cmd_status(dirs, folders.root.parent)
        return code, said, capsys.readouterr().out, sync_io.load_state(dirs)

    def failed(hub_is_told):
        code, said, status, state = once()
        words = state["last_error"]["detail"]
        assert code == 1
        assert words.startswith(f"could not open {preset}: another program has it open or it is read-only.")
        assert words.endswith("Close that program; the next run tries again")
        assert f"error: {words}" in said and "Last error:      FAILED" in status and words in status
        assert told == hub_is_told
        assert _uploads(c) == sent

    sent = ["orca_live", "orca_system"] if orca_on else []
    release = _hold(preset)
    try:
        failed(["error_crash"])
        sent = []          # Orca Slicer's presets are on the Hub now
        failed([])         # told within the hour: the notice on the Hub stays
        state = sync_io.load_state(dirs)
        state["heartbeat"]["at"] -= sync.HEARTBEAT_EVERY + 1
        sync_io.save_state(dirs, state)
        failed(["error_crash"])
    finally:
        release()
    code, _, status, state = once()
    assert code == 0 and "last_error" not in state and "Last error" not in status
    assert "live" in _uploads(c) and "error_crash" not in told


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root opens a file of any mode")
@pytest.mark.parametrize("failure,words", [
    (client.Offline("no answer"), "no answer"),
    (client.ApiError(500, "x", "boom"), "boom"),
    (client.ApiError(400, "x", "bad zip"), "bad zip"),
])
def test_both_failures_of_one_run_are_named(env, monkeypatch, capsys, failure, words):
    folders, orca, dirs = env
    state = _state(folders, orca)
    state.update(live_hash=None, system_hash=None, orca_live_hash=None, orca_system_hash=None)
    c = OrcaClient(state)
    c.fail_kind["orca_live"] = failure
    told = []  # what the Hub is told
    monkeypatch.setattr(c, "heartbeat", lambda outcome, *a: told.append(outcome))
    store.save_config(dirs, {"host": "127.0.0.1", "port": 9, "fp": "ab" * 32})
    store.save_token(dirs, "test-token")
    monkeypatch.setattr(cli, "_settle_pair", lambda d, cfg, tok, echo: (cfg, tok))
    monkeypatch.setattr(cli.studio, "primary", lambda *a, **k: (folders, None))
    monkeypatch.setattr(cli, "_secondaries", lambda *a, **k: ([], False))
    monkeypatch.setattr(cli, "_locate_orca", lambda *a, **k: orca)
    monkeypatch.setattr(cli, "_sync_client", lambda *a, **k: c)
    monkeypatch.setattr(cli.studio, "running", lambda: False)
    monkeypatch.setattr(cli.studio, "orca_running", lambda: False)
    preset = folders.user_filament / "base" / "Acme PLA @BBL H2D.json"
    release = _hold(preset)
    try:
        code = cli.cmd_run(dirs, folders.root.parent, False)
    finally:
        release()
    said = sync_io.load_state(dirs)["last_error"]["detail"]
    assert code == 1 and told == ["error_crash"]
    assert f"could not open {preset}" in said and "Orca Slicer" in said and words in said
    assert f"error: {said}" in capsys.readouterr().out


@pytest.mark.parametrize("fails", [("bambu",), ("orca",), ("bambu", "orca")])
def test_an_upload_failing_after_the_install(env, monkeypatch, fails):
    folders, orca, dirs = env
    live, olive = _matching(folders, orca)
    c = OrcaClient(_state(folders, orca, build={"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}),
                   _zip(live_hash=live, orca_live_hash=olive))
    c.st["accepted_updates"] = _all(STAMP)
    bad = set()  # slicers whose preset folder cannot be walked
    roots = {"bambu": folders.user_filament, "orca": orca.user_filament}
    real_walk, real_installed = treehash._all_files, c.installed

    def walk(root):
        if any(root == roots[name] for name in bad):
            raise PermissionError(13, "Permission denied", str(root))
        return real_walk(root)

    def installed(*args, **kwargs):  # they fail between the install and its uploads
        bad.update(fails)
        return real_installed(*args, **kwargs)

    monkeypatch.setattr(treehash, "_all_files", walk)
    c.installed = installed
    sent = [kind for name, kind in (("bambu", "live"), ("orca", "orca_live")) if name not in fails]

    def run(at):
        c.calls.clear()
        return _run(c, folders, orca, dirs, now=T0 + at * 7 * 3600)

    def lives():
        return [kind for kind in _uploads(c) if kind in ("live", "orca_live")]

    if "bambu" in fails:
        with pytest.raises(PermissionError):
            run(0)
        assert lives() == sent
        c.installed = real_installed
        with pytest.raises(PermissionError):
            run(1)
    else:
        assert run(0) == "installed"
        assert lives() == sent
        c.installed = real_installed
        assert run(1) == "up_to_date"
    assert c.trees == [["base", "orca"]]
    bad.clear()
    assert run(2) == "uploaded"
    assert lives() == [kind for kind in ("live", "orca_live") if kind not in sent]
    state = sync_io.load_state(dirs)
    assert not state.get("live_owed") and not state.get("orca_live_owed")


@pytest.mark.parametrize("gone", ["bambu", "orca"])
def test_left_out_names_of_a_slicer_that_is_gone_are_cleared(env, gone):
    folders, orca, dirs = env
    state = _state(folders, orca)
    c = OrcaClient(state)
    _run(c, folders, orca, dirs)
    saved = sync_io.load_state(dirs)
    saved["left_out"] = [f'{sync.LABELS[kind]}: "dir./x.json"' for kind in ("live", "orca_live")]
    sync_io.save_state(dirs, saved)
    _run(c, None if gone == "bambu" else folders, None if gone == "orca" else orca, dirs, now=T0 + 60)
    kept = "Bambu Studio" if gone == "orca" else "Orca Slicer"
    assert not [n for n in sync_io.load_state(dirs).get("left_out") or [] if not n.startswith(kept)]


def _cli_run(env, monkeypatch, c):
    """Set `env` up for cmd_run against the fake Hub `c`, with a sync PC's pairing and no secondary folder."""
    folders, orca, dirs = env
    store.save_config(dirs, {"host": "127.0.0.1", "port": 9, "fp": "ab" * 32})
    store.save_token(dirs, "test-token")
    monkeypatch.setattr(cli, "_settle_pair", lambda d, cfg, tok, echo: (cfg, tok))
    monkeypatch.setattr(cli.studio, "primary", lambda *a, **k: (folders, None))
    monkeypatch.setattr(cli, "_secondaries", lambda *a, **k: ([], False))
    monkeypatch.setattr(cli, "_locate_orca", lambda *a, **k: orca)
    monkeypatch.setattr(cli, "_sync_client", lambda *a, **k: c)
    monkeypatch.setattr(cli.studio, "running", lambda: False)
    monkeypatch.setattr(cli.studio, "orca_running", lambda: False)
    return lambda: cli.cmd_run(dirs, folders.root.parent, False)


def _unsynced(folders, orca):
    """The Hub's state before any upload of these folders."""
    st = _state(folders, orca)
    st.update(live_hash=None, system_hash=None, orca_live_hash=None, orca_system_hash=None)
    return st


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root opens a file of any mode")
@pytest.mark.parametrize("failure,words", [
    (client.ApiError(401, "unauthorized", "no"), "no longer accepts this PC (unpaired?); run 'spoolwarden-sync pair'"),
    (client.ApiError(401, "session_expired", "no"), "your session has expired; run 'spoolwarden-sync login'"),
    (client.ApiError(401, "pc_login_required", "no"), "requires a user sign-in; run 'spoolwarden-sync login'"),
    (client.ApiError(401, "pc_repair_required", "no"), "cannot verify this PC; run 'spoolwarden-sync pair'"),
    (client.CertChanged("aa", "bb"), "certificate changed"),
])
def test_a_refused_pc_or_changed_certificate_beside_a_locked_bambu_preset(env, monkeypatch, capsys, failure, words):
    folders, orca, dirs = env
    c = OrcaClient(_unsynced(folders, orca))
    c.fail_kind["orca_live"] = failure
    told, cleared = [], []  # what the Hub is told; the sign-ins that were cleared
    monkeypatch.setattr(c, "heartbeat", lambda outcome, *a: told.append(outcome))
    monkeypatch.setattr(store, "clear_user_session", lambda d: cleared.append(d))
    run = _cli_run(env, monkeypatch, c)
    preset = folders.user_filament / "base" / "Acme PLA @BBL H2D.json"
    release = _hold(preset)
    try:
        code = run()
    finally:
        release()
    said = sync_io.load_state(dirs)["last_error"]["detail"]
    assert code == 1 and told == []
    assert words in said and f"; also, could not open {preset}: another program" in said
    assert f"error: {said}" in capsys.readouterr().out
    assert len(cleared) == (1 if getattr(failure, "code", "") == "session_expired" else 0)


@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root opens a file of any mode")
@pytest.mark.parametrize("kind", ["locked", "too large"])
def test_a_pack_failure_of_orca_is_named_with_the_locked_bambu_preset(env, monkeypatch, kind):
    folders, orca, dirs = env
    run = _cli_run(env, monkeypatch, OrcaClient(_unsynced(folders, orca)))
    releases = [_hold(folders.user_filament / "base" / "Acme PLA @BBL H2D.json")]
    if kind == "locked":
        releases.append(_hold(orca.user_filament / f"{N}.json"))
    else:
        real = sync.zips.pack

        def pack(root, max_bytes=None, generated=frozenset()):
            if root == orca.user_filament:
                raise sync.zips.TooLarge("over the limit")
            return real(root, max_bytes, generated)

        monkeypatch.setattr(sync.zips, "pack", pack)
    try:
        assert run() == 1
    finally:
        for release in releases:
            release()
    said = sync_io.load_state(dirs)["last_error"]["detail"]
    assert said.startswith("could not open ") and "; also, Orca Slicer" in said
    assert (f"{N}.json" if kind == "locked" else "over the limit") in said


def _listing(data, names):
    """Build zip `data` with BUILD.json listing the presets `names`."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            body = src.read(info)
            if info.filename == "BUILD.json":
                body = json.dumps(dict(json.loads(body), presets=[{"name": n} for n in names]))
            dst.writestr(info.filename, body)
    return out.getvalue()


@pytest.mark.parametrize("generated,mine", [("Stra\u00dfe", "Strasse"), ("Strasse", "Stra\u00dfe")])
def test_the_generated_preset_is_sent_over_the_owners_of_a_like_name(env, capsys, generated, mine):
    folders, orca, dirs = env
    st = _state(folders, orca)
    live, olive = st["live_hash"], st["orca_live_hash"]
    st["build"] = {"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}
    data = _zip(live_hash=live, orca_live_hash=olive, base={generated: PRESET}, orca={generated + " O": OPRESET})
    c = OrcaClient(st, _listing(data, [generated, generated + " O"]))
    assert _run(c, folders, orca, dirs) == "installed"
    owners = [folders.user_filament / "base" / f"{mine}.json", orca.user_filament / f"{mine} O.json"]
    for p in owners:
        p.write_text(json.dumps(PRESET), encoding="utf-8")
    _run(c, folders, orca, dirs, now=T0 + 1000)
    c.st.update(live_hash=None, orca_live_hash=None)  # the Hub asks again: what goes up now?
    c.uploaded.clear()
    _run(c, folders, orca, dirs, now=T0 + 2000)
    for kind, prefix, tail in (("live", "base/", ""), ("orca_live", "", " O")):
        assert f"{prefix}{generated}{tail}.json" in c.uploaded[kind]
        assert f"{prefix}{mine}{tail}.json" not in c.uploaded[kind]
    line = f'live presets: "base/{mine}.json" ("base/{generated}.json" was sent in its place)'
    assert line in sync_io.load_state(dirs)["left_out"]
    assert line in _log(dirs)
    capsys.readouterr()
    cli.cmd_status(dirs, folders.root.parent)
    assert f'("base/{generated}.json" was sent in its place)' in capsys.readouterr().out
