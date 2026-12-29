"""The PC sync keeps every Bambu Studio folder of this PC current (the primary, the one the server builds
from, and each secondary: stable and Beta), never replaces an existing preset in any of them, handles a change of
primary as that folder's first sync, and makes a wait for a running Bambu Studio visible (state, status, log, a
heartbeat to the server). All folders are fakes under tmp_path."""
import json
import os
import time

import pytest

import orca_fixture
import studio_fixture
from sw_sync import statexml
from sw_sync import client, installer, store, studio, sync, sync_io, treehash
from test_sync import INFO, PRESET, STAMP, T0, FakeClient, _build_zip

UID = "1234567890"
A = "Acme PLA @BBL H2D"
NEW = "Acme PLA @BBL H2D 0.8 nozzle"
BETA_KEY = f"BambuStudioBeta-{UID}"
STAMP2 = "20261103-010203"


class Client2(FakeClient):
    def __init__(self, state, build_zip=None):
        super().__init__(state, build_zip)
        self.beats = []
        self.fresh_ok = True

    def upload(self, kind, data, user_id=None, partial=None, fresh=False):
        res = super().upload(kind, data, user_id, partial)
        if fresh:
            self.calls[-1] = self.calls[-1] + ("fresh",)
            self.st["installed"] = None             # as the server: that folder's first sync
            if self.fresh_ok:
                res["fresh"] = True
        return res

    def heartbeat(self, outcome, waiting_since=None, app=None):
        self.calls.append(("heartbeat", outcome))
        self._maybe_fail("heartbeat")
        self.beats.append({"outcome": outcome, "waiting_since": waiting_since, "app": app})
        return {"ok": True}


def _p(name, **kw):
    return dict(PRESET, name=name, **kw)


def _zip(stamp=STAMP, live_hash=None, presets=None):
    return _build_zip(stamp, live_hash, presets or {A: _p(A, nozzle_temperature=["220"]), NEW: _p(NEW)})


@pytest.fixture
def two(tmp_path):
    return _two(tmp_path)


def _two(tmp_path):
    """Stable (the primary: newest conf) and Beta (a secondary), both with an older A."""
    appdata = tmp_path / "appdata"
    stable = studio_fixture.make(appdata, variant="BambuStudio", user_id=UID, base={A: (_p(A), INFO)})
    beta = studio_fixture.make(appdata, variant="BambuStudioBeta", user_id=UID,
                               base={A: (_p(A, nozzle_temperature=["230"]), INFO)})
    _older(beta.root / "BambuStudio.conf")
    dirs = store.data_dirs(tmp_path / "local")
    dirs.ensure()
    return stable, beta, dirs


def _older(path, seconds=3600):
    t = time.time() - seconds
    os.utime(path, (t, t))


def _live(f):
    return treehash.tree_hash(f.user_filament)


def _state(f, build=None, installed=None):
    return {"owner": "dev1", "you": "dev1", "user_id": f.user_id, "live_hash": _live(f),
            "system_hash": treehash.tree_hash(f.system_filament), "build": build, "last_attempt": None,
            "installed": installed, "rebuild_requested": None}


def _run(c, f, dirs, others=(), now=T0, running=lambda: False, **kw):
    return sync.run_once(c, f, dirs, running=running, now=now, others=list(others), **kw)


def _log(dirs):
    return dirs.log_file.read_text(encoding="utf-8") if dirs.log_file.exists() else ""


def _sec(dirs, key=BETA_KEY):
    return store.AppDirs(dirs.base / "folders" / key)


def _bs(f, name):
    return json.loads((f.user_filament / "base" / f"{name}.json").read_text(encoding="utf-8"))


def _build(stamp, f):
    return {"stamp": stamp, "live_hash": _live(f), "created": 1, "presets": 2, "problems": 0}


# --- primary + secondary install -------------------------------------------------------------

def test_install_goes_into_the_primary_and_each_secondary(two):
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta]) == "installed"
    # the server only hears about the primary: one build download, one report, one live upload (stable's)
    assert [x[0] for x in c.calls] == ["state", "build", "installed", "upload"]
    assert c.calls[3] == ("upload", "live", UID)
    for f in (stable, beta):
        assert _bs(f, NEW) == _p(NEW)
    sd = _sec(dirs)
    assert statexml.read(sd.installed / "BUILD.json")["stamp"] == STAMP
    assert len(list(sd.backups.iterdir())) == 1 and len(list(dirs.backups.iterdir())) == 1
    assert not statexml.exists(sync_io.marker_path(sd))
    rec = sync_io.load_state(sd)
    assert rec["installed"]["stamp"] == STAMP and rec["variant"] == "BambuStudioBeta" and rec["user_id"] == UID
    assert f"installed build {STAMP} into BambuStudioBeta user {UID}" in _log(dirs)


def test_a_later_up_to_date_run_catches_a_secondary_up(two):
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"                         # Beta not there yet (or not usable)
    assert not (beta.user_filament / "base" / f"{NEW}.json").exists()
    c.st["live_hash"] = _live(stable)
    c.calls.clear()
    assert _run(c, stable, dirs, [beta], now=T0 + 600) == "up_to_date"
    assert [x[0] for x in c.calls] == ["state", "build"]                 # no upload, no rebuild, no report
    assert _bs(beta, NEW) == _p(NEW)
    c.calls.clear()
    assert _run(c, stable, dirs, [beta], now=T0 + 1200) == "up_to_date"
    assert [x[0] for x in c.calls] == ["state"]                          # Beta has it: nothing downloaded


# --- never replace, accepted updates everywhere ----------------------------------------------

def test_secondary_never_replaces_and_lists_what_differs(two):
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta]) == "installed"
    assert _bs(beta, A)["nozzle_temperature"] == ["230"] and _bs(stable, A)["nozzle_temperature"] == ["215"]
    lines = [ln for ln in _log(dirs).splitlines() if "differ from build" in ln]
    assert len(lines) == 2                                                # one per folder
    assert any(f"BambuStudioBeta user {UID}" in ln and "1 presets" in ln and A in ln for ln in lines)
    assert sync_io.load_state(_sec(dirs))["differing"] == [A]
    assert sync_io.load_state(dirs)["differing"] == [A]


def _both_have_build1(two, install=installer.install):
    """Build STAMP installed into stable (primary) and Beta: the kit wrote NEW in both; A was already in both."""
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta], install=install) == "installed"
    return c


def _build2(c, stable, accepted):
    """Build STAMP2 (NEW and A changed), made from stable's live presets, with the owner's accepted updates."""
    c.st["live_hash"] = _live(stable)
    c.st["build"] = _build(STAMP2, stable)
    c.zip = _zip(STAMP2, _live(stable), {A: _p(A, nozzle_temperature=["240"]), NEW: _p(NEW, nozzle_temperature=["240"])})
    c.st["accepted_updates"] = {"stamp": STAMP2, "base": list(accepted)}


def test_accepted_updates_reach_the_primary_and_the_kits_own_presets_of_a_secondary(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [A, NEW])
    assert _run(c, stable, dirs, [beta], now=T0 + 600) == "installed"
    assert _bs(stable, A)["nozzle_temperature"] == ["240"] and _bs(stable, NEW)["nozzle_temperature"] == ["240"]
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]              # the kit wrote it there: Beta's snapshot says so
    assert _bs(beta, A)["nozzle_temperature"] == ["230"]                # Beta's own A: never replaced, listed
    assert sync_io.load_state(_sec(dirs))["differing"] == [A]


def test_updates_accepted_after_the_install_reach_the_secondary_too(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    c.st["live_hash"] = _live(stable)
    c.zip = _zip(presets={A: _p(A, nozzle_temperature=["220"]), NEW: _p(NEW, nozzle_temperature=["240"])})
    c.st["accepted_updates"] = {"stamp": STAMP, "base": [NEW]}          # sudo spoolwarden profiles apply-updates
    assert _run(c, stable, dirs, [beta], now=T0 + 600) == "installed"
    assert _bs(stable, NEW)["nozzle_temperature"] == ["240"] and _bs(beta, NEW)["nozzle_temperature"] == ["240"]


def test_accepted_updates_are_owed_to_a_secondary_that_failed(two):
    stable, beta, dirs = two
    boom = {"n": 0}

    def flaky(build_dir, folders, d, **kw):
        if folders.variant == "BambuStudioBeta" and boom["n"]:
            boom["n"] -= 1
            raise OSError("disk full")
        return installer.install(build_dir, folders, d, **kw)

    c = _both_have_build1(two, flaky)
    _build2(c, stable, [NEW])
    boom["n"] = 1
    assert _run(c, stable, dirs, [beta], now=T0 + 600, install=flaky) == "installed"
    assert _bs(beta, NEW)["nozzle_temperature"] == ["215"]
    assert c.st["accepted_updates"]["base"] == []                       # the server took the primary's report
    c.st["live_hash"] = _live(stable)
    assert _run(c, stable, dirs, [beta], now=T0 + 600 + sync.UPLOAD_BACKOFF, install=flaky) == "up_to_date"
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]               # still written: it was owed
    assert "owed_accept" not in sync_io.load_state(_sec(dirs))


# --- a secondary never blocks the primary ----------------------------------------------------

@pytest.mark.parametrize("fails", ["installed", "upload"])
def test_accepted_updates_are_owed_to_a_secondary_when_the_run_fails_after_the_install(two, fails):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [NEW])
    real = c.installed

    def installed(*a, **k):  # the connection breaks during the report, or during the upload that follows it
        c.fail[fails] = client.Offline("gone")
        return real(*a, **k)

    c.installed = installed
    with pytest.raises(client.Offline):
        _run(c, stable, dirs, [beta], now=T0 + 600)
    assert _bs(beta, NEW)["nozzle_temperature"] != ["240"]
    c.fail.clear()
    c.installed = real
    _run(c, stable, dirs, [beta], now=T0 + 1200)
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
    assert not sync_io.load_state(_sec(dirs)).get("owed_accept")
    backups = sorted(p.name for p in _sec(dirs).backups.iterdir())
    _run(c, stable, dirs, [beta], now=T0 + 1800)  # nothing is done twice
    assert sorted(p.name for p in _sec(dirs).backups.iterdir()) == backups


def test_a_failed_secondary_does_not_block_the_primary(two):
    stable, beta, dirs = two

    def broken(build_dir, folders, d, **kw):
        if folders.variant == "BambuStudioBeta":
            raise installer.Refused("could not back up the Beta folder", "refused")
        return installer.install(build_dir, folders, d, **kw)

    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta], install=broken) == "installed"
    assert [x[0] for x in c.calls] == ["state", "build", "installed", "upload"]
    assert _bs(stable, NEW) == _p(NEW)
    rec = sync_io.load_state(_sec(dirs))
    assert "could not back up" in rec["error"] and "installed" not in rec
    assert "BambuStudioBeta" in _log(dirs) and "could not back up" in _log(dirs)
    # retried later (after the back-off)
    c.st["live_hash"] = _live(stable)
    assert _run(c, stable, dirs, [beta], now=T0 + sync.UPLOAD_BACKOFF) == "up_to_date"
    rec = sync_io.load_state(_sec(dirs))
    assert rec["installed"]["stamp"] == STAMP and "error" not in rec


def test_a_secondary_refused_for_a_running_slicer_is_tried_again_next_run(two):
    stable, beta, dirs = two
    state = {"open": True}

    def busy(build_dir, folders, d, **kw):
        if folders.variant == "BambuStudioBeta" and state["open"]:
            raise installer.Refused(installer.ORCA_RUNNING, "studio_running")
        return installer.install(build_dir, folders, d, **kw)

    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta], install=busy) == "installed"
    rec = sync_io.load_state(_sec(dirs))
    assert "error_stamp" not in rec and "installed" not in rec
    state["open"] = False
    c.st["live_hash"] = _live(stable)
    assert _run(c, stable, dirs, [beta], now=T0 + 600, install=busy) == "up_to_date"     # not 6 h later
    assert sync_io.load_state(_sec(dirs))["installed"]["stamp"] == STAMP


def test_a_failing_secondary_backs_off_and_a_new_build_retries_at_once(two):
    stable, beta, dirs = two
    tries = []

    def broken(build_dir, folders, d, **kw):
        if folders.variant == "BambuStudioBeta":
            tries.append(1)
            raise OSError("disk full")
        return installer.install(build_dir, folders, d, **kw)

    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    _run(c, stable, dirs, [beta], install=broken)
    c.st["live_hash"] = _live(stable)
    for k in range(1, 6):                                                 # every 10 minutes for almost an hour
        c.calls.clear()
        assert _run(c, stable, dirs, [beta], now=T0 + 600 * k, install=broken) == "up_to_date"
        assert [x[0] for x in c.calls] == ["state"]                      # no download again
    assert len(tries) == 1
    _build2(c, stable, [])                                               # a new build: tried at once
    _run(c, stable, dirs, [beta], now=T0 + 3600, install=broken)
    assert len(tries) == 2


def test_a_failing_secondary_is_tried_again_after_six_hours(two):
    stable, beta, dirs = two
    tries = []

    def broken(build_dir, folders, d, **kw):
        if folders.variant == "BambuStudioBeta":
            tries.append(1)
            raise OSError("disk full")
        return installer.install(build_dir, folders, d, **kw)

    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    _run(c, stable, dirs, [beta], install=broken)
    c.st["live_hash"] = _live(stable)
    _run(c, stable, dirs, [beta], now=T0 + sync.UPLOAD_BACKOFF - 60, install=broken)
    assert len(tries) == 1                                                # still inside the back-off
    _run(c, stable, dirs, [beta], now=T0 + sync.UPLOAD_BACKOFF + 60, install=broken)
    assert len(tries) == 2                                                # six hours on: the same build again


def test_an_interrupted_secondary_install_is_resumed(two):
    stable, beta, dirs = two
    calls = []

    def crash(build_dir, folders, d, **kw):
        if folders.variant == "BambuStudioBeta" and calls == [0]:
            calls.append(1)
            kw["before_write"](d.backups / "x")       # the marker is written, then the PC loses power
            raise OSError("power cut")
        return installer.install(build_dir, folders, d, **kw)

    c = _both_have_build1(two, crash)
    _build2(c, stable, [NEW])
    calls.append(0)
    assert _run(c, stable, dirs, [beta], now=T0 + 600, install=crash) == "installed"
    m = statexml.read(sync_io.marker_path(_sec(dirs)))
    assert m["stamp"] == STAMP2 and m["accept"] == {"base": [NEW]}
    c.st["live_hash"] = _live(stable)
    assert _run(c, stable, dirs, [beta], now=T0 + 600 + sync.UPLOAD_BACKOFF, install=crash) == "up_to_date"
    assert not statexml.exists(sync_io.marker_path(_sec(dirs)))
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"] and _bs(beta, A)["nozzle_temperature"] == ["230"]
    assert "interrupted install" in _log(dirs)


def test_after_a_primary_change_beta_keeps_its_baseline(two):
    """Beta was the primary (the kit wrote NEW there); stable becomes the primary. Beta's snapshot moves with its
    record, so an update accepted later still reaches the presets the kit wrote in Beta, and only those."""
    stable, beta, dirs = two
    c = _installed_into_beta(two)
    c.st["live_hash"] = _live(beta)
    _run(c, stable, dirs, [beta], now=T0 + 600)                           # stable's first sync
    assert json.loads((_sec(dirs).installed / "base" / f"{NEW}.json").read_text()) == _p(NEW)
    _build2(c, stable, [A, NEW])
    assert _run(c, stable, dirs, [beta], now=T0 + 1200) == "installed"
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
    assert _bs(beta, A)["nozzle_temperature"] == ["230"]


# --- secondaries: false -----------------------------------------------------------------------

def test_without_secondaries_only_the_primary_is_written(two):
    stable, beta, dirs = two
    before = {p.name: p.read_bytes() for p in (beta.user_filament / "base").iterdir()}
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta], secondaries=False) == "installed"
    assert [x[0] for x in c.calls] == ["state", "build", "installed", "upload"]
    assert {p.name: p.read_bytes() for p in (beta.user_filament / "base").iterdir()} == before
    assert not (dirs.base / "folders").exists()
    c.st["live_hash"] = _live(stable)
    c.calls.clear()
    assert _run(c, stable, dirs, [beta], now=T0 + 600, secondaries=False) == "up_to_date"
    assert [x[0] for x in c.calls] == ["state"]


def test_main_passes_no_secondaries_when_switched_off(tmp_path):
    from sw_sync import __main__ as cli
    appdata = tmp_path / "appdata"
    stable = studio_fixture.make(appdata, variant="BambuStudio", user_id=UID)
    beta = studio_fixture.make(appdata, variant="BambuStudioBeta", user_id=UID)
    assert cli._secondaries(appdata, {}, stable) == ([beta], True)
    assert cli._secondaries(appdata, {"secondaries": True}, stable) == ([beta], True)
    assert cli._secondaries(appdata, {"secondaries": False}, stable) == ([beta], False)


def test_a_run_with_secondaries_off_hands_the_sync_no_installs(two, monkeypatch):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    seen = {}
    monkeypatch.setattr(store, "load_config", lambda d: {"host": "h", "fp": "f", "secondaries": False})
    monkeypatch.setattr(store, "load_token", lambda d: "tok")
    monkeypatch.setattr(cli, "_locate_orca", lambda *a, **kw: None)
    monkeypatch.setattr(sync, "run_once", lambda c, f, d, **kw: seen.update(kw) or "up_to_date")
    assert cli.cmd_run(dirs, stable.root.parent, quiet=True) == 0
    assert seen["secondaries"] is False and seen["others"] == [beta]     # found, but not installed into


# --- a change of primary ----------------------------------------------------------------------

def _installed_into_beta(two):
    """Beta was the primary and has build STAMP (made from its live presets); stable now has the newest conf."""
    stable, beta, dirs = two
    c = Client2(_state(beta, build=_build(STAMP, beta)), _zip(live_hash=_live(beta)))
    assert _run(c, beta, dirs) == "installed"                         # the single-folder PC sync of before
    assert sync_io.load_state(dirs)["folder"]["key"] == BETA_KEY
    return c


def test_a_primary_change_is_that_folders_first_sync(two):
    stable, beta, dirs = two
    c = _installed_into_beta(two)
    c.st["live_hash"] = _live(beta)
    c.calls.clear()
    # stable becomes the primary (newest conf); the server still has the Beta install
    out = _run(c, stable, dirs, [beta], now=T0 + 600)
    assert out == "rebuild_requested"
    ups = [x for x in c.calls if x[0] == "upload" and x[1] == "live"]
    assert ups == [("upload", "live", UID, "fresh")]                     # that folder's first sync, said so
    i = [x[0] for x in c.calls]
    assert i.index("upload") < i.index("state", 1)                       # the state is read again after it
    st = sync_io.load_state(dirs)
    assert st["folder"]["key"] == f"BambuStudio-{UID}" and "fresh_owed" not in st
    assert "installed" not in st and not dirs.installed.exists()         # Beta's snapshot is not stable's
    # Beta's record moved into its own secondary record, with its snapshot and backup
    sd = _sec(dirs)
    assert statexml.read(sd.installed / "BUILD.json")["stamp"] == STAMP
    assert sync_io.load_state(sd)["installed"]["stamp"] == STAMP and list(sd.backups.iterdir())
    assert "Bambu Studio folder changed from BambuStudioBeta" in _log(dirs)
    # stable is never written by a build made from Beta's live presets
    assert not (stable.user_filament / "base" / f"{NEW}.json").exists()


def test_primary_change_back_and_forth_never_pairs_folders(two):
    stable, beta, dirs = two
    c = _installed_into_beta(two)
    c.st["live_hash"] = _live(beta)
    _run(c, stable, dirs, [beta], now=T0 + 600)
    # back to Beta: its own record comes back as its first sync again, stable's (none) goes to a record
    c.calls.clear()
    assert not (dirs.base / "folders" / f"BambuStudio-{UID}").exists()
    _run(c, beta, dirs, [stable], now=T0 + 1200)
    ups = [x for x in c.calls if x[0] == "upload" and x[1] == "live"]
    assert ups[0] == ("upload", "live", UID, "fresh") and all("fresh" not in x for x in ups[1:])
    assert sync_io.load_state(dirs)["folder"]["key"] == BETA_KEY
    assert (dirs.base / "folders" / f"BambuStudio-{UID}").is_dir()     # stable's (empty) record, kept apart
    # the server forgot the pairing and asks for a rebuild from Beta's live presets: until it is installed, the primary
    # has no snapshot at all (neither stable's nor a stale Beta one)
    assert "installed" not in sync_io.load_state(dirs) and not dirs.installed.exists()


def test_an_older_server_that_ignores_fresh_is_logged(two):
    stable, beta, dirs = two
    c = _installed_into_beta(two)
    c.fresh_ok = False
    c.st["live_hash"] = _live(beta)
    _run(c, stable, dirs, [beta], now=T0 + 600)
    assert "did not confirm" in _log(dirs)


def test_upgrade_from_a_single_folder_pc_sync_finds_where_it_installed(two):
    """An older state.json has no `folder`: the install snapshot tells which folder it belongs to."""
    stable, beta, dirs = two
    c = _installed_into_beta(two)
    st = sync_io.load_state(dirs)
    st.pop("folder")
    sync_io.save_state(dirs, st)
    c.st["live_hash"] = _live(beta)
    c.calls.clear()
    _run(c, stable, dirs, [beta], now=T0 + 600)
    assert [x for x in c.calls if x[0] == "upload" and x[1] == "live"] == [("upload", "live", UID, "fresh")]
    assert sync_io.load_state(_sec(dirs))["installed"]["stamp"] == STAMP


def test_upgrade_where_the_snapshot_is_the_primarys_is_adopted(two):
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    st = sync_io.load_state(dirs)
    st.pop("folder")
    sync_io.save_state(dirs, st)
    c.st["live_hash"] = _live(stable)
    c.calls.clear()
    assert _run(c, stable, dirs, [beta], now=T0 + 600) == "up_to_date"
    assert not [x for x in c.calls if x[0] == "upload"]
    assert sync_io.load_state(dirs)["folder"]["key"] == f"BambuStudio-{UID}"


# --- a visible wait for a running Bambu Studio ------------------------------------------------

def test_waiting_is_recorded_and_one_heartbeat_an_hour(two):
    stable, beta, dirs = two
    c = Client2(_state(stable))
    for i, now in enumerate((T0, T0 + 600, T0 + 1200)):
        assert _run(c, stable, dirs, now=now, running=lambda: True) == "studio_running"
    assert c.calls == [("heartbeat", "studio_running")]                  # nothing else, and only once
    assert c.beats == [{"outcome": "studio_running", "waiting_since": T0, "app": "Bambu Studio"}]
    w = sync_io.load_state(dirs)["waiting"]
    assert w == {"since": T0, "skipped_runs": 3, "app": "Bambu Studio"}
    assert _run(c, stable, dirs, now=T0 + 3600, running=lambda: True) == "studio_running"
    assert c.calls.count(("heartbeat", "studio_running")) == 2
    assert len([ln for ln in _log(dirs).splitlines() if "studio_running" in ln]) == 4    # one line per run


def test_after_a_day_the_line_is_louder(two, capsys):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    c = Client2(_state(stable))
    _run(c, stable, dirs, now=T0, running=lambda: True)
    _run(c, stable, dirs, now=T0 + 4 * 86400 + 60, running=lambda: True)
    last = _log(dirs).splitlines()[-1]
    assert "waiting 4 days for Bambu Studio to close; presets not installed since never" in last
    assert "WARNING" in last
    cli.cmd_status(dirs, stable.root.parent)
    out = capsys.readouterr().out
    assert "Last run:        Installation deferred" in out
    assert "waiting 4 days for Bambu Studio to close" in out
    assert "Last succeeded" not in out


def test_the_wait_ends_with_one_clearing_heartbeat(two):
    stable, beta, dirs = two
    c = Client2(_state(stable))
    _run(c, stable, dirs, now=T0, running=lambda: True)
    assert _run(c, stable, dirs, now=T0 + 600) == "no_build"
    assert c.beats[-1] == {"outcome": "no_build", "waiting_since": None, "app": None}
    assert "waiting" not in sync_io.load_state(dirs)
    n = len(c.beats)
    _run(c, stable, dirs, now=T0 + 1200)
    assert len(c.beats) == n                                             # only once


def test_a_failed_heartbeat_never_changes_the_outcome(two):
    stable, beta, dirs = two
    c = Client2(_state(stable))
    c.fail["heartbeat"] = client.ApiError(404, "not_found", "no")
    assert _run(c, stable, dirs, now=T0, running=lambda: True) == "studio_running"
    assert "heartbeat" in _log(dirs)
    c.fail["heartbeat"] = client.Offline("away")
    assert _run(c, stable, dirs, now=T0 + 7200, running=lambda: True) == "studio_running"


def test_orca_open_is_named_in_the_wait(two, capsys):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))

    def refuse(build_dir, folders, d, **kw):
        raise installer.Refused(installer.ORCA_RUNNING, "studio_running")
    assert _run(c, stable, dirs, install=refuse) == "studio_running"
    assert sync_io.load_state(dirs)["waiting"]["app"] == "Orca Slicer"
    assert c.beats[-1]["app"] == "Orca Slicer"
    cli.cmd_status(dirs, stable.root.parent)
    out = capsys.readouterr().out
    assert "Last run:        Installation deferred" in out
    assert f"Orca Slicer started; build {STAMP} not installed yet" in out
    assert "Close Orca Slicer to resume sync" in out
    assert "Last succeeded" not in out


# --- status ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("app", ["Bambu Studio", "Orca Slicer"])
@pytest.mark.parametrize("prior_install", [False, True], ids=["first-wait", "after-install"])
def test_status_skipped_run_is_not_a_success(two, capsys, app, prior_install):
    from sw_sync import __main__ as cli
    stable, _, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    if prior_install:
        assert _run(c, stable, dirs) == "installed"
        cli.cmd_status(dirs, stable.root.parent)
        assert "Last succeeded:  installed" in capsys.readouterr().out
    installed = sync_io.load_state(dirs).get("installed")
    orca = None
    if app == "Orca Slicer":
        orca = orca_fixture.make(stable.root.parent)
        c.st.update(orca_target=True, orca_live_hash=None)
    assert _run(c, stable, dirs, now=T0 + 600, running=lambda: app == "Bambu Studio",
                orca=orca, orca_running=lambda: app == "Orca Slicer") == "studio_running"
    st = sync_io.load_state(dirs)
    assert st.get("installed") == installed
    assert st["last"]["at"] == T0 + 600
    assert cli._exit_code(dirs, "studio_running") == 0
    cli.cmd_status(dirs, stable.root.parent)
    out = capsys.readouterr().out
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(T0 + 600))
    assert f"Last run:        Installation deferred at {when}" in out
    assert f"Close {app} to resume sync on the next run" in out
    assert f"for {app} to close" in out
    assert f"{app} is open" in out
    assert f"Installed build: {STAMP if prior_install else 'none yet'}" in out
    assert "Last succeeded" not in out


def test_status_shows_the_wait_and_every_folder(two, capsys):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, [beta]) == "installed"
    since = time.mktime((2026, 11, 3, 10, 0, 0, 0, 0, -1))
    st = sync_io.load_state(dirs)
    st["waiting"] = {"since": since, "skipped_runs": 612, "app": "Bambu Studio"}
    sync_io.save_state(dirs, st)
    cli.cmd_status(dirs, stable.root.parent)
    out = capsys.readouterr().out
    assert "Waiting:         for Bambu Studio to close since 2026-11-03 10:00 (612 runs skipped)" in out
    assert f"Bambu Studio:    BambuStudio, user {UID}" in out
    assert f"Also installs:   BambuStudioBeta, user {UID}: build {STAMP}" in out
    assert f"Kept, differ:    BambuStudioBeta: 1 ({A})" in out
    assert f"Kept, differ:    BambuStudio: 1 ({A})" in out


def test_status_with_secondaries_off(two, capsys):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    store.save_config(dirs, {"secondaries": False})
    cli.cmd_status(dirs, stable.root.parent)
    out = capsys.readouterr().out
    assert f"Also installs:   none (secondaries is off in the config; BambuStudioBeta, user {UID} is not synced)" in out


def test_linux_status_lists_the_other_roots(tmp_path, capsys):
    from sw_sync import __main__ as cli
    home = tmp_path / "home"
    lay = studio.LinuxLayout.from_env({"HOME": str(home)})
    studio_fixture.make(home / ".config", variant="BambuStudio", user_id=UID)
    fp = studio_fixture.make(home / ".var/app/com.bambulab.BambuStudio/config", variant="BambuStudioBeta",
                             user_id=UID)
    _older(fp.root / "BambuStudio.conf")
    dirs = store.AppDirs(tmp_path / "data")
    cli.cmd_status(dirs, None, lay)
    out = capsys.readouterr().out
    assert f"Also installs:   Flatpak BambuStudioBeta, user {UID}: nothing installed yet" in out


# --- the primary is sticky -------------------------------------------------------------------------

def test_switching_apps_never_flips_the_primary(two):
    """The owner slices in both apps: whichever conf is newer, the recorded primary stays; no first sync again."""
    stable, beta, dirs = two
    appdata = stable.root.parent
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    for day in range(6):
        newer, older = (beta, stable) if day % 2 == 0 else (stable, beta)
        os.utime(newer.root / "BambuStudio.conf", (T0 + day * 86400 + 10,) * 2)
        os.utime(older.root / "BambuStudio.conf", (T0 + day * 86400,) * 2)
        f, why = studio.primary(appdata, {}, sync_io.load_state(dirs).get("folder"))
        if day == 0:
            assert f.variant == "BambuStudioBeta"              # nothing recorded yet: the newest conf
            first = f
        assert f == first and why is None
        c.st["live_hash"] = _live(f)
        c.st["build"] = _build(STAMP, f)
        _run(c, f, dirs, studio.secondaries(appdata, f), now=T0 + day * 86400)
        assert sync_io.load_state(dirs)["folder"]["key"] == studio.folder_key(first)
    assert not [x for x in c.calls if "fresh" in x]
    assert "folder changed" not in _log(dirs)


def test_a_pinned_change_is_logged_with_its_reason(two):
    stable, beta, dirs = two
    c = _installed_into_beta(two)
    c.st["live_hash"] = _live(beta)
    f, why = studio.primary(stable.root.parent, {"variant": "BambuStudio"}, sync_io.load_state(dirs)["folder"])
    assert f == stable
    _run(c, f, dirs, [beta], now=T0 + 600, change_reason=why)
    line = next(ln for ln in _log(dirs).splitlines() if "folder changed" in ln)
    assert why in line and "pin" in line


def test_status_names_the_primary_and_how_to_change_it(two, capsys):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    _installed_into_beta(two)                                  # Beta recorded; stable's conf is newer
    cli.cmd_status(dirs, stable.root.parent)
    out = capsys.readouterr().out
    assert f"Bambu Studio:    BambuStudioBeta, user {UID}" in out
    assert "Primary:         BambuStudioBeta" in out and '"variant"' in out and str(dirs.config) in out


# --- an older single-folder state: whose snapshot is it ---------------------------------------------

def _legacy(two, edit=None):
    """Stable installed by the single-folder sync, then `folder` removed (an older state.json)."""
    stable, beta, dirs = two
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs) == "installed"
    st = sync_io.load_state(dirs)
    st.pop("folder")
    sync_io.save_state(dirs, st)
    c.st["live_hash"] = _live(stable)
    return c


def test_legacy_snapshot_edited_everywhere_still_belongs_to_the_primary(two):
    stable, beta, dirs = two
    c = _legacy(two)
    for name in (A, NEW):                                         # every installed preset edited in the app since
        p = stable.user_filament / "base" / f"{name}.json"
        p.write_text(json.dumps(_p(name, nozzle_temperature=["205"])), encoding="utf-8")
    c.calls.clear()
    _run(c, stable, dirs, [beta], now=T0 + 600)
    assert not [x for x in c.calls if "fresh" in x]
    assert (dirs.installed / "base" / f"{NEW}.json").is_file()      # the snapshot is kept: edits stay edits
    assert sync_io.load_state(dirs)["folder"]["key"] == f"BambuStudio-{UID}"


def test_legacy_snapshot_matching_no_folder_is_kept_apart(two):
    stable, beta, dirs = two
    c = _legacy(two)
    for name in (A, NEW):
        (stable.user_filament / "base" / f"{name}.json").unlink()
        (stable.user_filament / "base" / f"{name}.info").unlink(missing_ok=True)
    (beta.user_filament / "base" / f"{A}.json").unlink()
    c.calls.clear()
    _run(c, stable, dirs, [beta], now=T0 + 600)
    kept = [d for d in (dirs.base / "folders").iterdir() if d.name.startswith("unknown-")]
    assert len(kept) == 1 and (kept[0] / "installed" / "base" / f"{NEW}.json").is_file()
    assert [x for x in c.calls if "fresh" in x]                     # the primary starts as a first sync


# --- apply-updates --folder: take the build's copy of a listed preset in one folder ----------------

def _cli(two, *args):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    return cli.main(["--appdata", str(stable.root.parent), "--localappdata", str(dirs.base.parent), *args])


@pytest.fixture
def closed(monkeypatch):
    monkeypatch.setattr(studio, "running", lambda tasklist=None: False)


def test_apply_updates_for_one_folder(two, closed, capsys):
    stable, beta, dirs = two
    _both_have_build1(two)
    assert sync_io.load_state(_sec(dirs))["differing"] == [A]
    before = (beta.user_filament / "base" / f"{A}.json").read_bytes()
    assert _cli(two, "apply-updates", "--folder", BETA_KEY, "--all", "--dry-run") == 0
    assert A in capsys.readouterr().out
    assert (beta.user_filament / "base" / f"{A}.json").read_bytes() == before
    n = len(list(_sec(dirs).backups.iterdir()))
    assert _cli(two, "apply-updates", "--folder", BETA_KEY, "--name", A) == 0
    assert _bs(beta, A)["nozzle_temperature"] == ["220"]                     # the build's copy
    assert installer.read_info(beta.user_filament / "base" / f"{A}.info")["user_id"] == UID
    assert len(list(_sec(dirs).backups.iterdir())) == n + 1                  # backed up first
    rec = sync_io.load_state(_sec(dirs))
    assert rec["differing"] == []
    assert json.loads((_sec(dirs).installed / "base" / f"{A}.json").read_text())["nozzle_temperature"] == ["220"]
    assert A not in statexml.read(_sec(dirs).installed / installer.KEPT)["base"]   # the kit's now
    assert f"wrote the build's copy of 1 presets in {BETA_KEY}" in _log(dirs)     # the earlier "apply-updates" hint is not it


def test_a_kept_json_an_older_sync_rewrites_after_apply_updates_wins_once(two, closed):
    stable, beta, dirs = two
    _both_have_build1(two)
    assert _cli(two, "apply-updates", "--folder", BETA_KEY, "--name", A) == 0
    kp = _sec(dirs).installed / installer.KEPT
    assert kp.read_bytes() == json.dumps(statexml.read(kp)).encode("utf-8")        # v0.6.2's compact shape
    kp.write_text(json.dumps({"base": ["Zed"]}), encoding="utf-8")                 # v0.6.2 sync.py:1113 rewrites it
    assert installer._read_kept(_sec(dirs).installed) == {"Zed"}


def test_apply_updates_refuses_what_is_not_listed(two, closed, capsys):
    stable, beta, dirs = two
    _both_have_build1(two)
    assert _cli(two, "apply-updates", "--folder", BETA_KEY, "--name", NEW) == 1
    assert "not listed" in capsys.readouterr().out.lower()
    assert _cli(two, "apply-updates", "--folder", "Nope-1", "--all") == 1
    assert BETA_KEY in capsys.readouterr().out                               # it names the folders it knows
    assert _bs(beta, A)["nozzle_temperature"] == ["230"]


def test_apply_updates_waits_while_studio_runs(two, monkeypatch, capsys):
    stable, beta, dirs = two
    _both_have_build1(two)
    monkeypatch.setattr(studio, "running", lambda tasklist=None: True)
    assert _cli(two, "apply-updates", "--folder", BETA_KEY, "--all") == 1
    assert "close Bambu Studio" in capsys.readouterr().out
    assert _bs(beta, A)["nozzle_temperature"] == ["230"]


class Stop(BaseException):
    """The process ends here."""


FAULTS = ("none", "state locked once", "state locked in 7 runs", "killed at the report", "report refused",  # where the run fails
          "offline after the report", "killed in the second folder", "killed after the second folder")


@pytest.mark.parametrize("more", [1, 2])
@pytest.mark.parametrize("accepted", ["after the install", "before the build"])
@pytest.mark.parametrize("fault", FAULTS)
def test_accepted_updates_survive_a_fault_at_each_step(two, tmp_path, monkeypatch, fault, accepted, more):
    """One install, one backup and one report in the primary, and every other folder gets the update."""
    stable, beta, dirs = two
    others = [beta]
    if more == 2:
        others.append(studio_fixture.make(tmp_path / "appdata", variant="BambuStudioBeta", user_id="2222222222",
                                          base={A: (_p(A), INFO)}))
    folders = [stable, *others]
    secs = [_sec(dirs, studio.folder_key(f)) for f in others]
    installs, armed = [], set()  # folders installed into, by position; the fault still to happen

    def install(build_dir, f, d, **kw):
        i = folders.index(f)
        installs.append(i)
        if i == 1 and "killed in the second folder" in armed:
            armed.clear()
            before = kw["before_write"]

            def stop(backup):
                before(backup)
                raise Stop()
            kw["before_write"] = stop
        result = installer.install(build_dir, f, d, **kw)
        if i == 1 and "killed after the second folder" in armed:
            armed.clear()
            raise Stop()
        return result

    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, others, install=install) == "installed"
    if accepted == "before the build":
        _build2(c, stable, [NEW])
    else:
        c.st["live_hash"] = _live(stable)
        c.zip = _zip(presets={A: _p(A, nozzle_temperature=["220"]), NEW: _p(NEW, nozzle_temperature=["240"])})
        c.st["accepted_updates"] = {"stamp": STAMP, "base": [NEW]}
    installs.clear()
    c.calls.clear()
    backups = len(list(dirs.backups.iterdir()))
    armed.add(fault)
    locked = {"runs": 7 if fault == "state locked in 7 runs" else 0}  # runs the second folder's state stays locked
    once = {"left": 1 if fault == "state locked once" else 0}
    real_save, real_installed = sync_io.save_state, c.installed

    def save_state(d, st):
        if d.base == secs[0].base and (locked["runs"] or once["left"]):
            once["left"] = 0
            raise PermissionError(13, "Permission denied", str(d.state))
        return real_save(d, st)

    def installed(*args, **kwargs):
        if "killed at the report" in armed:
            armed.clear()
            raise Stop()
        if "report refused" in armed:
            armed.clear()
            raise client.ApiError(400, "x", "bad")
        result = real_installed(*args, **kwargs)
        if "offline after the report" in armed:
            armed.clear()
            c.fail["upload"] = client.Offline("gone")
        return result

    monkeypatch.setattr(sync_io, "save_state", save_state)
    c.installed = installed
    for i in range(10):
        try:
            _run(c, stable, dirs, others, now=T0 + (i + 1) * 7 * 3600, install=install)
        except (Stop, PermissionError, client.Offline):
            pass
        c.fail.clear()
        if locked["runs"]:
            locked["runs"] -= 1
            assert installs.count(0) == 1 and sync_io.load_state(dirs)["owed_secondaries"][BETA_KEY] == [NEW]
    assert installs.count(0) == 1
    assert len(list(dirs.backups.iterdir())) == backups + 1
    reports = [x for x in c.calls if x[0] == "installed"]
    assert len(reports) == 1  # the refused or killed try never reached the Hub
    for f, d in zip(folders, [dirs, *secs]):
        assert _bs(f, NEW)["nozzle_temperature"] == ["240"]
        assert not sync_io.load_state(d).get("owed_accept")
    assert not sync_io.load_state(dirs).get("owed_secondaries")


def test_a_locked_folder_does_not_hold_up_the_ones_after_it(two, tmp_path, monkeypatch):
    from sw_sync import __main__ as cli
    stable, beta, dirs = two
    third = studio_fixture.make(tmp_path / "appdata", variant="BambuStudioBeta", user_id="2222222222",
                                base={A: (_p(A), INFO)})
    others, folders = [beta, third], [stable, beta, third]  # beta's state is the locked one
    secs = [_sec(dirs, studio.folder_key(f)) for f in others]
    c = Client2(_state(stable, build=_build(STAMP, stable)), _zip(live_hash=_live(stable)))
    assert _run(c, stable, dirs, others) == "installed"
    _build2(c, stable, [NEW])
    c.calls.clear()
    before = [len(list(d.backups.iterdir())) for d in [dirs, *secs]]
    store.save_config(dirs, {"host": "127.0.0.1", "port": 9, "fp": "ab" * 32})
    store.save_token(dirs, "dummy")
    monkeypatch.setattr(cli, "_settle_pair", lambda d, cfg, tok, echo: (cfg, tok))
    monkeypatch.setattr(cli.studio, "primary", lambda *a, **kw: (stable, None))
    monkeypatch.setattr(cli, "_secondaries", lambda *a, **kw: (others, True))
    monkeypatch.setattr(cli, "_locate_orca", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_sync_client", lambda *a, **kw: c)
    monkeypatch.setattr(cli.studio, "running", lambda: False)
    monkeypatch.setattr(cli.studio, "orca_running", lambda: False)
    real_save, locked = sync_io.save_state, [True]

    def save_state(d, st):
        if locked and d.base == secs[0].base:
            raise PermissionError(13, "Permission denied", str(d.state))
        return real_save(d, st)
    monkeypatch.setattr(sync_io, "save_state", save_state)
    assert cli.cmd_run(dirs, stable.root.parent, quiet=True) == 1
    assert str(secs[0].base) in sync_io.load_state(dirs)["last_error"]["detail"]
    assert [_bs(f, NEW)["nozzle_temperature"] for f in folders] == [["240"], _p(NEW)["nozzle_temperature"], ["240"]]
    locked.clear()
    assert cli.cmd_run(dirs, stable.root.parent, quiet=True) == 0
    assert cli.cmd_run(dirs, stable.root.parent, quiet=True) == 0
    assert [_bs(f, NEW)["nozzle_temperature"] for f in folders] == [["240"]] * 3
    assert [len(list(d.backups.iterdir())) - n for d, n in zip([dirs, *secs], before)] == [1, 1, 1]
    assert len([x for x in c.calls if x[0] == "installed"]) == 1
    assert not sync_io.load_state(dirs).get("owed_secondaries")


def test_an_owed_update_of_an_older_state_file_is_written(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    _build2(c, stable, [])
    rec = sync_io.load_state(_sec(dirs))
    sync_io.save_state(_sec(dirs), dict(rec, owed_accept=[NEW]))  # written by a Sync without owed_secondaries
    assert "owed_secondaries" not in sync_io.load_state(dirs)
    assert _run(c, stable, dirs, [beta], now=T0 + 600) == "installed"
    assert _bs(beta, NEW)["nozzle_temperature"] == ["240"]
    assert not sync_io.load_state(_sec(dirs)).get("owed_accept")


def test_a_folder_that_becomes_the_primary_is_owed_nothing(two):
    stable, beta, dirs = two
    c = _both_have_build1(two)
    st = sync_io.load_state(dirs)
    st["owed_secondaries"] = {BETA_KEY: [NEW], "other": [A]}
    sync_io.save_state(dirs, st)
    c.st["live_hash"] = None
    _run(c, beta, dirs, [stable], now=T0 + 600)
    assert sync_io.load_state(dirs).get("owed_secondaries") == {"other": [A]}
