"""The install reports of the PC sync: one ID per installation, kept for its retries; a report the Hub refuses is held
and stops nothing; an interrupted install ends only in the slicers a later one wrote."""
import json

import orca_fixture
import pytest
import studio_fixture
from test_orca_sync import N, OINFO, OPRESET, _hashes, _run, _state, _zip
from test_orca_sync import OrcaClient, env  # noqa: F401  (env is a fixture)
from test_sync import PRESET, STAMP, T0

from sw_sync import __main__ as cli
from sw_sync import client, installer, statexml, store, studio, sync, sync_diff, sync_io, treehash

NEXT = "20261102-020000"        # a build after STAMP
REFUSED = client.ApiError(400, "bad_request", "trees must be [\"base\"]")       # an older Hub's answer
NEW = "Acme PETG @SV08 MAX 0.4"     # an Orca Slicer preset this PC does not have yet


class Hub(OrcaClient):
    """The Hub with an install record per slicer; `refuse` = the trees of a report it refuses."""

    def __init__(self, state, build_zip=None, refuse=()):
        super().__init__({**state, "installed_trees": {"base": None, "orca": None}}, build_zip)
        self.refuse = refuse

    def installed(self, stamp, trees=None, written=None, install_id=None):
        if set(trees) & set(self.refuse):
            self.calls.append(("refused", stamp, install_id))
            raise REFUSED
        for tree in trees:
            self.st["installed_trees"][tree] = {"stamp": stamp, "at": 1}
        return super().installed(stamp, trees, written, install_id)


def _offer(folders, orca, **presets):
    """The Hub's state and zip of build STAMP made from this PC's presets; `presets` = its `base` and `orca_tree`."""
    live, _, olive, _ = _hashes(folders, orca)
    build = {"stamp": STAMP, "live_hash": live, "orca_live_hash": olive}
    return _state(folders, orca, build=build), _zip(live_hash=live, orca_live_hash=olive, base=presets.get("base"),
                                                     orca=presets.get("orca_tree"))


def _new_presets():
    return {N: OPRESET, NEW: dict(OPRESET, name=NEW)}


def _names(c, kind):
    return [x for x in c.calls if x[0] == kind]


# ---------- the installation ID ----------

def test_a_retry_sends_the_same_id_and_a_new_install_another(env):  # noqa: F811
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca))
    c.fail["installed"] = client.Offline("no answer")
    with pytest.raises(client.Offline):
        _run(c, folders, orca, dirs)
    saved = sync_io.load_state(dirs)["report_id"]
    c.fail.clear()
    _run(c, folders, orca, dirs, now=T0 + 60)
    assert c.install_ids == [saved, saved] and len(saved) == 32
    assert c.trees[0] == c.trees[1] and c.written[0] == c.written[1]
    assert not set(sync.REPORT_KEYS) & set(sync_io.load_state(dirs))
    # the same build again (an accepted update): another installation
    c.st["accepted_updates"] = {"stamp": STAMP, "base": [], "orca": [N]}
    assert _run(c, folders, orca, dirs, now=T0 + 120) == "installed"
    assert len(c.install_ids) == 3 and c.install_ids[2] not in (None, saved)


def test_a_report_saved_by_an_older_sync_has_no_id(env):  # noqa: F811
    folders, orca, dirs = env
    sync_io.save_state(dirs, {"report": STAMP, "report_trees": ["base"]})
    c = Hub(_state(folders, orca))
    _run(c, folders, orca, dirs)
    assert c.install_ids == [None] and c.trees == [["base"]]


def test_the_client_sends_an_id_only_when_there_is_one(monkeypatch):
    sent = []
    c = client.Client.__new__(client.Client)
    monkeypatch.setattr(c, "_request", lambda method, path, data, kind: sent.append(json.loads(data)), raising=False)
    c.installed(STAMP, ["orca"], {"orca": [N]}, install_id="i" * 32)
    c.installed(STAMP)
    assert sent == [{"stamp": STAMP, "trees": ["orca"], "written": {"orca": [N]}, "install_id": "i" * 32}, {"stamp": STAMP}]


# ---------- a report the Hub refuses ----------

def test_a_refused_report_stops_neither_uploads_nor_the_next_build(env):  # noqa: F811
    folders, orca, dirs = env
    state, data = _offer(folders, orca, base={}, orca_tree=_new_presets())
    c = Hub(state, data, refuse=("orca",))
    assert _run(c, None, orca, dirs) == "installed"
    held = sync_io.held_reports(sync_io.load_state(dirs))
    assert [(r["stamp"], r["trees"], r["written"]) for r in held] == [(STAMP, ["orca"], {"orca": [NEW]})]
    assert ("upload", "orca_live", None, STAMP) in c.calls      # the Hub must not read that build's values as edits
    assert ("heartbeat", "error_server") in c.calls and cli._exit_code(dirs, "installed") == 1
    assert cli._exit_code(dirs, "installed", "secondary") == 0
    # still refused: the same build is not installed again, the report keeps its ID, the Hub hears it once an hour
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 60) == "up_to_date"
    assert _names(c, "refused") == [("refused", STAMP, held[0]["install_id"])]
    assert not _names(c, "build") and not _names(c, "heartbeat")
    c.calls.clear()
    _run(c, None, orca, dirs, now=T0 + sync.HEARTBEAT_EVERY + 60)
    assert _names(c, "heartbeat") == [("heartbeat", "error_server")]
    # a newer build goes in all the same
    olive = treehash.tree_hash(orca.user_filament)
    c.st["build"] = {"stamp": NEXT, "orca_live_hash": olive}
    c.zip = _zip(stamp=NEXT, orca_live_hash=olive, base={}, orca=_new_presets())
    assert _run(c, None, orca, dirs, now=T0 + 120) == "installed"
    assert [r["stamp"] for r in sync_io.held_reports(sync_io.load_state(dirs))] == [STAMP, NEXT]


def test_the_updated_hub_takes_the_held_report(env):  # noqa: F811
    folders, orca, dirs = env
    state, data = _offer(folders, orca, base={}, orca_tree=_new_presets())
    c = Hub(state, data, refuse=("orca",))
    _run(c, None, orca, dirs)
    held = sync_io.held_reports(sync_io.load_state(dirs))[0]
    c.refuse = ()
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 60) == "uploaded"
    assert c.install_ids == [held["install_id"]] and c.trees == [["orca"]] and c.written == [held["written"]]
    names = [x[0] for x in c.calls]
    assert names.index("installed") < names.index("upload")     # the Hub waits for a folder newer than the report
    assert ("upload", "orca_live", None) in c.calls
    assert ("heartbeat", "uploaded") in c.calls                 # the failure is over
    assert not sync_io.held_reports(sync_io.load_state(dirs)) and cli._exit_code(dirs, "uploaded") == 0


def test_a_newer_accepted_install_replaces_a_held_report(env):  # noqa: F811
    folders, orca, dirs = env
    rows = [{"stamp": s, "trees": t, "written": None, "install_id": None, "error": "x"}
            for s, t in ((STAMP, ["orca"]), (STAMP, ["base", "orca"]), ("20261102-030000", ["base"]))]
    st = {"held_reports": rows}
    sync_io.save_state(dirs, st)
    r = sync.Run(Hub(_state(folders, orca)), folders, dirs, lambda: False, None, T0, None, orca)
    r.report(NEXT, ["orca"], {"orca": []}, "i" * 32)
    assert sync_io.held_reports(sync_io.load_state(dirs)) == rows[1:]
    r.report(NEXT, ["base", "orca"], {}, "j" * 32)
    assert sync_io.held_reports(sync_io.load_state(dirs)) == rows[2:]


def test_a_held_report_of_a_removed_build_is_dropped(env):  # noqa: F811
    folders, orca, dirs = env
    sync_io.save_state(dirs, {"held_reports": [{"stamp": STAMP, "trees": ["base"], "written": None, "install_id": None,
                                                "error": "x"}]})
    c = Hub(_state(folders, orca))
    c.fail["installed"] = client.ApiError(404, "not_found", "no build")
    _run(c, folders, orca, dirs)
    assert not sync_io.held_reports(sync_io.load_state(dirs))


@pytest.mark.parametrize("exc", [client.Offline("down"), client.ApiError(503, "unavailable", "busy"),
                                 client.ApiError(401, "unauthorized", "no"), client.ApiError(429, "slow_down", "wait")])
def test_a_report_without_an_answer_still_stops_the_run(env, exc):  # noqa: F811
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca))
    c.fail["installed"] = exc
    with pytest.raises(type(exc)):
        _run(c, folders, orca, dirs)
    st = sync_io.load_state(dirs)
    assert st["report"] == STAMP and not sync_io.held_reports(st) and not _names(c, "upload")


def test_updates_of_a_held_report_are_written_once(env):  # noqa: F811
    folders, orca, dirs = env
    state, data = _offer(folders, orca, base={})
    state["accepted_updates"] = {"stamp": STAMP, "base": [], "orca": [N]}
    c = Hub(state, data, refuse=("orca",))
    assert _run(c, None, orca, dirs) == "installed"
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 60) in ("up_to_date", "uploaded")
    assert not _names(c, "build") and len(sync_io.held_reports(sync_io.load_state(dirs))) == 1


def test_only_the_newest_held_reports_are_kept(env):  # noqa: F811
    folders, orca, dirs = env
    r = sync.Run(Hub(_state(folders, orca), refuse=("base",)), folders, dirs, lambda: False, None, T0, None, orca)
    stamps = [f"20261102-0100{n:02d}" for n in range(sync.MAX_HELD_REPORTS + 2)]
    for stamp in stamps:
        r.report(stamp, ["base"], {"base": []}, stamp)
    assert [row["stamp"] for row in sync_io.held_reports(sync_io.load_state(dirs))] == stamps[2:]


def test_status_names_a_held_report(env, tmp_path, capsys):  # noqa: F811
    _, _, dirs = env
    store.save_config(dirs, {"host": "hub.local", "port": 8710, "fp": "0" * 64, "device": "dev1"})
    sync_io.save_state(dirs, {"held_reports": [{"stamp": STAMP, "trees": ["orca"], "written": None, "install_id": None,
                                                "error": "server said 400"}]})
    cli.cmd_status(dirs, tmp_path / "appdata")
    out = capsys.readouterr().out
    assert "Report refused:" in out and STAMP in out and "server said 400" in out


def test_another_bambu_folder_forgets_the_held_bambu_part(env):  # noqa: F811
    folders, _, dirs = env
    held = [{"stamp": STAMP, "trees": ["base"], "written": {"base": ["x"]}, "install_id": "1" * 32, "error": "e"},
            {"stamp": NEXT, "trees": ["base", "orca"], "written": {"base": ["x"], "orca": [N]}, "install_id": "2" * 32,
             "error": "e"}]
    st = {"held_reports": held}
    sync_io.migrate_primary_records(dirs, st, None, None, folders, {"key": studio.folder_key(folders)}, T0)
    assert sync_io.held_reports(st) == [{**held[1], "trees": ["orca"], "written": {"orca": [N]}}]
    st = {"unknown_installs": [{"stamp": STAMP, "trees": [t], "written": {}} for t in ("base", "orca")]}
    edits = {"edited": {"x": {"y": "1"}}, "deleted": []}
    installer.save_record(dirs, {"stamps": {"base": STAMP, "orca": STAMP}, "edits": {"base": edits, "orca": edits}})
    sync_io.migrate_primary_records(dirs, st, None, None, folders, {"key": studio.folder_key(folders)}, T0)
    assert [row["trees"] for row in st["unknown_installs"]] == [["orca"]]
    assert installer.read_record(dirs) == {"stamps": {"orca": STAMP}, "edits": {"orca": edits}}


# ---------- the owner's edits while the Hub does not know the install ----------

def _refused_install(env, presets=None):  # noqa: F811
    """Build STAMP is in Orca Slicer and the Hub refused its report; (hub, orca, dirs)."""
    folders, orca, dirs = env
    (orca.user_filament / f"{N}.json").unlink()
    state, data = _offer(folders, orca, base={}, orca_tree=presets or _new_presets())
    c = Hub(state, data, refuse=("orca",))
    assert _run(c, None, orca, dirs) == "installed"
    return c, orca, dirs


def _change(orca, name, **values):
    path = orca.user_filament / f"{name}.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **values}), encoding="utf-8")


def _read(orca, name):
    return json.loads((orca.user_filament / f"{name}.json").read_text(encoding="utf-8"))


def _next(c, orca, dirs, presets, stamp=NEXT, now=T0 + 600, accepted=None):
    """The Hub offers build `stamp` (without the owner's edits); the outcome of the PC's run."""
    olive = treehash.tree_hash(orca.user_filament)
    c.st["build"] = {"stamp": stamp, "orca_live_hash": olive}
    c.st["accepted_updates"] = {"stamp": stamp, "base": [], "orca": accepted or []}
    c.zip = _zip(stamp=stamp, orca_live_hash=olive, base={}, orca=presets)
    return _run(c, None, orca, dirs, now=now)


def test_an_accepted_update_is_written_with_the_edit_in_it(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    _change(orca, NEW, nozzle_temperature=["233"])
    changed = {N: OPRESET, NEW: dict(OPRESET, name=NEW, filament_flow_ratio=["0.91"])}
    assert _next(c, orca, dirs, changed) == "installed"
    assert _read(orca, NEW)["nozzle_temperature"] == ["233"] and _read(orca, NEW)["filament_flow_ratio"] == ["0.98"]
    was = _new_presets()[NEW].get("nozzle_temperature")
    assert installer.read_record(dirs)["edits"] == {"orca": {"edited": {NEW: {"nozzle_temperature": was}}, "deleted": []}}
    assert sync_io.held_reports(sync_io.load_state(dirs))[-1]["written"] == {"orca": []}      # it differs in more than the edit
    # the snapshot holds the edit by now; the record still protects it
    later = "20261102-030000"
    assert _next(c, orca, dirs, changed, later, T0 + 1200, [NEW]) == "installed"
    assert _read(orca, NEW)["nozzle_temperature"] == ["233"] and _read(orca, NEW)["filament_flow_ratio"] == ["0.91"]
    assert sync_io.held_reports(sync_io.load_state(dirs))[-1]["written"] == {"orca": [NEW]}
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 1800) in ("up_to_date", "uploaded")
    assert not _names(c, "build") and not _names(c, "rebuild")
    # a build with the edit ends the record
    carried = {N: OPRESET, NEW: dict(changed[NEW], nozzle_temperature=["233"])}
    assert _next(c, orca, dirs, carried, "20261102-040000", T0 + 2400) == "installed"
    assert not installer.read_record(dirs)["edits"]


def test_a_report_names_an_edited_preset_that_is_the_builds_copy_otherwise(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    _change(orca, NEW, nozzle_temperature=["233"])
    assert _next(c, orca, dirs, _new_presets()) == "installed"
    assert sync_io.held_reports(sync_io.load_state(dirs))[-1]["written"] == {"orca": [NEW]}
    assert _read(orca, NEW)["nozzle_temperature"] == ["233"]


def test_a_deleted_preset_stays_deleted(env):  # noqa: F811
    presets = {**_new_presets(), **{f"P{n}": dict(OPRESET, name=f"P{n}") for n in range(6)}}
    c, orca, dirs = _refused_install(env, presets)
    (orca.user_filament / f"{NEW}.json").unlink()
    for number, stamp in enumerate((NEXT, "20261102-030000")):
        assert _next(c, orca, dirs, presets, stamp, T0 + 600 * (number + 1)) == "installed"
        assert not (orca.user_filament / f"{NEW}.json").exists()
        assert _run(c, None, orca, dirs, now=T0 + 600 * (number + 1) + 60) in ("up_to_date", "uploaded")
    assert not _names(c, "rebuild")


def test_an_edit_in_a_slicer_the_hub_knows_still_asks_for_a_build(env):  # noqa: F811
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca))
    assert _run(c, folders, orca, dirs) == "installed"
    st = sync_io.load_state(dirs)
    sync_io.forget_report(st, {"stamp": STAMP, "trees": ["orca"], "written": None})
    sync_io.save_state(dirs, st)
    preset = folders.user_filament / "base" / f"{PRESET['name']}.json"
    preset.write_text(json.dumps(dict(json.loads(preset.read_text(encoding="utf-8")), nozzle_temperature=["233"])),
                      encoding="utf-8")
    live, _, olive, _ = _hashes(folders, orca)
    c.st["build"] = {"stamp": NEXT, "live_hash": live, "orca_live_hash": olive}
    c.zip = _zip(stamp=NEXT, live_hash=live, orca_live_hash=olive)
    assert _run(c, folders, orca, dirs, now=T0 + 600) == "refused" and _names(c, "rebuild")
    assert json.loads(preset.read_text(encoding="utf-8"))["nozzle_temperature"] == ["233"]


def test_a_report_refused_for_long_is_dropped_and_nothing_depends_on_it(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    c.st["accepted_updates"] = {"stamp": STAMP, "base": [], "orca": [NEW]}      # written by that install
    c.calls.clear()
    hour = 0
    while sync_io.held_reports(sync_io.load_state(dirs)):
        hour += 6
        assert hour <= 24 * (sync.HELD_REPORT_DAYS + 2)
        assert _run(c, None, orca, dirs, now=T0 + 3600 * hour) in ("up_to_date", "uploaded")
    assert hour >= 24 * sync.HELD_REPORT_DAYS and len(_names(c, "refused")) < 2 * sync.HELD_REPORT_DAYS
    assert "is not sent any more" in (dirs.base / "sync.log").read_text(encoding="utf-8")
    assert cli._exit_code(dirs, "up_to_date") == 0
    # the same build is not installed again, its updates are not written again, an edit does not stop the next build
    _change(orca, NEW, nozzle_temperature=["233"])
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 3600 * (hour + 1)) == "rebuild_requested"
    assert not _names(c, "build") and not _names(c, "refused")
    c.refuse = ()
    assert _next(c, orca, dirs, _new_presets(), now=T0 + 3600 * (hour + 2)) == "installed"
    assert _read(orca, NEW)["nozzle_temperature"] == ["233"] and c.written[-1] == {"orca": [NEW]}
    assert "unknown_installs" not in sync_io.load_state(dirs)


def test_an_updated_hub_gets_the_reports_at_once(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    for old_hub, sent in ((True, 1), (False, 0)):
        st = sync_io.load_state(dirs)
        row = {**sync_io.held_reports(st)[0], "since": T0 - 7200, "tried": T0, "old_hub": old_hub}
        sync_io.set_held_reports(st, [row])
        sync_io.save_state(dirs, st)
        c.calls.clear()
        _run(c, None, orca, dirs, now=T0 + 60)
        assert len(_names(c, "refused")) == sent


# ---------- the edit is safe wherever an install stops ----------

LATER = "20261102-030000"           # a build after NEXT
UPDATED = {N: OPRESET, NEW: dict(OPRESET, name=NEW, filament_flow_ratio=["0.91"])}      # the generator moved NEW


class Stop(BaseException):
    """The power goes."""


def _edited(env):  # noqa: F811
    """Build STAMP is in, the Hub does not know it, and the owner set NEW to 233."""
    c, orca, dirs = _refused_install(env)
    _change(orca, NEW, nozzle_temperature=["233"])
    return c, orca, dirs


def _accept_later(c, orca, dirs):
    """The owner accepts NEW's update in a later build: it may go in only around the edit."""
    for run in range(4):
        _next(c, orca, dirs, UPDATED, LATER, T0 + 6000 + 600 * run, [NEW])
        assert _read(orca, NEW)["nozzle_temperature"] == ["233"], run
    assert _read(orca, NEW)["filament_flow_ratio"] == ["0.91"]


@pytest.mark.parametrize("accepted", [[], [NEW]], ids=["kept", "accepted"])
@pytest.mark.parametrize("module, name, done", [
    (installer, "_write_live", False), (installer, "_write_live", True), (installer, "_replace_installed", False),
    (installer, "_replace_installed", True), (sync_io, "clear_marker", False), (sync_io, "clear_partial", False),
    (sync_io, "save_state", False), (sync_io, "save_state", True)])
def test_a_stop_during_the_install_costs_no_edit(env, monkeypatch, module, name, done, accepted):  # noqa: F811
    """`done`: the power goes right after that step, else right before it."""
    c, orca, dirs = _edited(env)
    step, replace = getattr(module, name), installer._replace_installed
    snapshot = []                   # filled once the snapshot is replaced

    def stopping(*args, **kw):
        if name == "save_state" and not snapshot:
            return step(*args, **kw)
        if done:
            step(*args, **kw)
        raise Stop

    def replaced(*args, **kw):
        snapshot.append(1)
        return replace(*args, **kw)
    with monkeypatch.context() as patch:
        if name == "save_state":
            patch.setattr(installer, "_replace_installed", replaced)
        patch.setattr(module, name, stopping)
        try:
            _next(c, orca, dirs, UPDATED, accepted=accepted)
        except Stop:
            pass
        else:
            assert name == "_write_live" and not accepted       # this build writes nothing then
    assert _read(orca, NEW)["nozzle_temperature"] == ["233"]
    _accept_later(c, orca, dirs)


def test_a_full_disk_at_the_state_file_costs_no_edit(env, monkeypatch):  # noqa: F811
    c, orca, dirs = _edited(env)
    write = statexml.atomic_write

    def full(path, *args, **kw):
        if path.stem == "state" and _snapshot_has_the_edit(dirs):
            raise OSError(28, "No space left on device")
        return write(path, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(statexml, "atomic_write", full)
        with pytest.raises(OSError):
            _next(c, orca, dirs, UPDATED)
    _accept_later(c, orca, dirs)


def _snapshot_has_the_edit(dirs):
    path = dirs.installed / "orca" / f"{NEW}.json"
    return json.loads(path.read_text(encoding="utf-8")).get("nozzle_temperature") == ["233"]


def test_nothing_is_installed_when_the_edits_cannot_be_recorded(env, monkeypatch):  # noqa: F811
    c, orca, dirs = _edited(env)
    write, before = statexml.atomic_write, treehash.tree_hash(orca.user_filament)

    def full(path, *args, **kw):
        if path.stem == "edits":
            raise OSError(28, "No space left on device")
        return write(path, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(statexml, "atomic_write", full)
        assert _next(c, orca, dirs, UPDATED, accepted=[NEW]) == "refused"
    assert treehash.tree_hash(orca.user_filament) == before and not _snapshot_has_the_edit(dirs)
    assert "nothing was installed" in (dirs.base / "sync.log").read_text(encoding="utf-8")
    _accept_later(c, orca, dirs)


@pytest.mark.parametrize("accepted", [[], [NEW]], ids=["kept", "accepted"])
def test_an_edit_during_the_install_stays(env, monkeypatch, accepted):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    backup = installer._backup

    def slow(*args, **kw):
        out = backup(*args, **kw)
        _change(orca, NEW, nozzle_temperature=["233"])
        return out
    with monkeypatch.context() as patch:
        patch.setattr(installer, "_backup", slow)
        assert _next(c, orca, dirs, UPDATED, accepted=accepted) == "installed"
    assert _read(orca, NEW)["nozzle_temperature"] == ["233"] and not _snapshot_has_the_edit(dirs)
    assert sync_io.held_reports(sync_io.load_state(dirs))[-1]["written"] == {"orca": []}
    _accept_later(c, orca, dirs)


def test_a_preset_deleted_or_made_during_the_install_stays_so(env, monkeypatch):  # noqa: F811
    c, orca, dirs = _refused_install(env, {**_new_presets(), **{f"P{n}": dict(OPRESET, name=f"P{n}") for n in range(6)}})
    backup, made = installer._backup, "Made"
    presets = {**UPDATED, **{f"P{n}": dict(OPRESET, name=f"P{n}") for n in range(6)}, made: dict(OPRESET, name=made)}

    def slow(*args, **kw):
        out = backup(*args, **kw)
        (orca.user_filament / f"{NEW}.json").unlink()
        (orca.user_filament / f"{made}.json").write_text(json.dumps({"name": made, "own": "1"}), encoding="utf-8")
        return out
    with monkeypatch.context() as patch:
        patch.setattr(installer, "_backup", slow)
        assert _next(c, orca, dirs, presets, accepted=[NEW]) == "installed"
    assert _next(c, orca, dirs, presets, LATER, T0 + 1200) == "installed"
    assert not (orca.user_filament / f"{NEW}.json").exists() and _read(orca, made) == {"name": made, "own": "1"}


@pytest.mark.parametrize("also", ["nothing", "record", "record and snapshot"])
def test_an_edit_outlives_the_lost_state_files(env, also):  # noqa: F811
    """With the snapshot gone as well (the state is there) each value that is not the build's counts as the owner's."""
    c, orca, dirs = _edited(env)
    assert _next(c, orca, dirs, UPDATED) == "installed" and _snapshot_has_the_edit(dirs)
    if also != "nothing":
        (dirs.base / "edits.xml").write_text("<not", encoding="utf-8")
    if also == "record and snapshot":
        sync_io.shutil.rmtree(dirs.installed)
        _next(c, orca, dirs, UPDATED, LATER, T0 + 6000, [NEW])
        assert _read(orca, NEW)["nozzle_temperature"] == ["233"]
        return
    statexml.unlink(dirs.state)
    _accept_later(c, orca, dirs)


def test_an_edit_that_was_taken_back_is_none(env):  # noqa: F811
    first = {N: OPRESET, NEW: dict(OPRESET, name=NEW, filament_density=["1.24"])}
    moved = {N: OPRESET, NEW: dict(first[NEW], filament_density=["1.35"])}
    c, orca, dirs = _refused_install(env, first)
    _change(orca, NEW, filament_density=["1.5"])
    assert _next(c, orca, dirs, first) == "installed"
    _change(orca, NEW, filament_density=["1.24"])
    assert _next(c, orca, dirs, moved, LATER, T0 + 1200, [NEW]) == "installed"
    assert _read(orca, NEW)["filament_density"] == ["1.35"] and not installer.read_record(dirs)["edits"]


def test_damaged_records_stop_no_install(env):  # noqa: F811
    c, orca, dirs = _edited(env)
    st = sync_io.load_state(dirs)
    st.update(unknown_installs=["x", {"stamp": 1}], kept_edits="x")
    sync_io.save_state(dirs, st)
    statexml.write(dirs.base / "edits.json", {"stamps": ["x"], "edits": {"orca": "x", "base": {"edited": "x"}}},
                   keep_old_form=False)
    assert _next(c, orca, dirs, UPDATED) == "installed"
    _accept_later(c, orca, dirs)


def test_a_refusal_while_the_clock_was_ahead_is_sent_again(env):  # noqa: F811
    c, orca, dirs = _refused_install(env)
    st = sync_io.load_state(dirs)
    ahead = T0 + 365 * 24 * 3600
    sync_io.set_held_reports(st, [{**sync_io.held_reports(st)[0], "since": ahead - 7200, "tried": ahead, "old_hub": False}])
    sync_io.save_state(dirs, st)
    c.calls.clear()
    _run(c, None, orca, dirs, now=T0 + 60)
    assert len(_names(c, "refused")) == 1


# ---------- which slicer has the build ----------

def test_the_same_build_goes_into_orca_after_bambu(env):  # noqa: F811
    folders, orca, dirs = env
    c = Hub(*_offer(folders, orca, orca_tree=_new_presets()))
    assert _run(c, folders, None, dirs) == "installed"
    assert not (orca.user_filament / f"{NEW}.json").exists()
    c.st["build"]["orca_live_hash"] = treehash.tree_hash(orca.user_filament)
    assert _run(c, None, orca, dirs, now=T0 + 60) == "installed"
    assert (orca.user_filament / f"{NEW}.json").is_file() and c.trees == [["base"], ["orca"]]
    assert sync_io.load_state(dirs)["installed"]["trees"] == ["base", "orca"]


@pytest.mark.parametrize("server, tree, here", [
    ({"installed_trees": {"base": {"stamp": STAMP}, "orca": None}}, "base", True),
    ({"installed_trees": {"base": {"stamp": STAMP}, "orca": None}, "installed": {"stamp": STAMP}}, "orca", False),
    ({"installed": {"stamp": STAMP}}, "base", True),            # an older Hub: one stamp for both
    ({"installed": {"stamp": STAMP}}, "orca", False),           # this PC knows that it went into Bambu Studio only
    ({"installed": {"stamp": NEXT}}, "base", False),
])
def test_installed_here(env, server, tree, here):  # noqa: F811
    _, _, dirs = env
    state = {"installed": {"stamp": STAMP, "trees": ["base"], "orca_synced": False}}
    assert sync_diff.installed_here(state, server, dirs, STAMP, tree) is here
    held = {**state, "held_reports": [{"stamp": STAMP, "trees": [tree]}]}
    assert sync_diff.installed_here(held, server, dirs, STAMP, tree) is True


# ---------- an interrupted install ----------

def _build_dir(tmp_path, name):
    root = tmp_path / name
    for tree in ("base", "orca"):
        (root / tree).mkdir(parents=True)
        (root / tree / "p.json").write_text(json.dumps(dict(PRESET, name=name)), encoding="utf-8")
    (root / "BUILD.json").write_text("{}", encoding="utf-8")
    return root


def test_a_bambu_install_keeps_the_interrupted_orca_one(env, tmp_path):  # noqa: F811
    folders, orca, dirs = env
    st = {}
    sync_io.keep_partial(dirs, st, STAMP, _build_dir(tmp_path, "one"), T0)
    assert sync_io.partial_stamps(st) == {"base": STAMP, "orca": STAMP}
    sync_io.clear_partial(dirs, st, ["base"])
    sync_io.save_state(dirs, st)
    assert not (dirs.partial / "base").exists() and (dirs.partial / "orca" / "p.json").is_file()
    server = _state(folders, orca)
    server.update(live_hash=None, orca_live_hash=None)
    c = Hub(server)
    _run(c, folders, orca, dirs)
    assert ("upload", "orca_live", None, STAMP) in c.calls and ("upload", "live", folders.user_id) in c.calls
    st = sync_io.load_state(dirs)
    sync_io.clear_partial(dirs, st, ["orca"])
    assert "partial" not in st and not dirs.partial.exists()


def test_a_later_interrupted_bambu_install_keeps_the_orca_one(env, tmp_path):  # noqa: F811
    _, _, dirs = env
    st = {}
    sync_io.keep_partial(dirs, st, STAMP, _build_dir(tmp_path, "one"), T0)
    sync_io.keep_partial(dirs, st, NEXT, _build_dir(tmp_path, "two"), T0, ("base",))
    assert sync_io.partial_stamps(st) == {"base": NEXT, "orca": STAMP} and st["partial"]["stamp"] == NEXT
    kept = {t: json.loads((dirs.partial / t / "p.json").read_text(encoding="utf-8"))["name"] for t in ("base", "orca")}
    assert kept == {"base": "two", "orca": "one"}


def test_an_older_syncs_partial_record_means_both():
    assert sync_io.partial_stamps({"partial": {"stamp": STAMP, "at": T0}}) == {"base": STAMP, "orca": STAMP}
    assert sync_io.partial_stamps({}) == {}


def test_stamp_order():
    stamps = ["20261102-020000", "20261102-020000-2", "20261102-020000-10", "20261102-020001"]
    assert sorted(reversed(stamps), key=sync_diff.stamp_key) == stamps


# ---------- a changed slicer folder: what this PC wrote is no edit of the owner ----------

KIT = "Kit PLA @BBL H2D"            # a Bambu Studio preset that every build has
FOURTH = "20261102-040000"          # a build after LATER
FIFTH = "20261102-050000"           # a build after FOURTH


class FolderHub(Hub):
    """Forgets the installations in both slicers when the PC's Bambu Studio folder changed; `older` = no record per
    slicer, and it refuses each report."""
    older = False                   # set by _two_slicers

    def upload(self, kind, data, user_id=None, partial=None, fresh=False):
        out = super().upload(kind, data, user_id, partial)
        if fresh:
            self.st["installed"], out["fresh"] = None, True
            self.st["installed_trees"] = {"base": None, "orca": None}
        return out

    def state(self):
        return {k: v for k, v in super().state().items() if not (self.older and k == "installed_trees")}


class TwoSlicers:
    """A PC with Orca Slicer and the Bambu Studio folder `bambu`; every build has NEW and KIT with one density."""

    def __init__(self, env, older):  # noqa: F811
        self.bambu, self.orca, self.dirs = env
        self.now, self.stable = T0, studio_fixture.make(self.bambu.root.parent, variant="BambuStudio")
        self.beta = self.bambu
        self.hub = FolderHub(_state(self.bambu, self.orca), refuse=("base", "orca") if older else ())
        self.hub.older = older

    def run(self):
        self.now += 600
        others = [f for f in (self.stable, self.beta) if f is not self.bambu]
        return _run(self.hub, self.bambu, self.orca, self.dirs, now=self.now, others=others, secondaries=False)

    def offer(self, stamp, density, accepted=()):
        """The Hub has build `stamp`, made from the presets as they are; the owner accepted the updates of `accepted`."""
        live, _, olive, _ = _hashes(self.bambu, self.orca)
        self.hub.st["build"] = {"stamp": stamp, "live_hash": live, "orca_live_hash": olive}
        self.hub.st["accepted_updates"] = {"stamp": stamp, "base": [n for n in accepted if n == KIT],
                                           "orca": [n for n in accepted if n == NEW]}
        self.hub.zip = _zip(stamp=stamp, live_hash=live, orca_live_hash=olive,
                            base={KIT: dict(PRESET, name=KIT, filament_density=[density])},
                            orca={N: OPRESET, NEW: dict(OPRESET, name=NEW, filament_density=[density])})
        return self.run()

    def density(self, name=NEW):
        if name == NEW:
            return _read(self.orca, NEW)["filament_density"]
        path = self.bambu.user_filament / "base" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8"))["filament_density"]

    def edits(self):
        return installer.read_record(self.dirs)["edits"].get("orca") or {"edited": {}, "deleted": []}


HUBS = pytest.mark.parametrize("older", [False, True], ids=["hub", "older hub"])       # which Hub a case runs with
REAL_EDIT = {"edited": {NEW: {"nozzle_temperature": OPRESET["nozzle_temperature"]}}, "deleted": []}   # the record of 233


@HUBS
@pytest.mark.parametrize("edit", [False, True], ids=["no edit", "edit"])
@pytest.mark.parametrize("waiting", [False, True], ids=["none", "orca"])
@pytest.mark.parametrize("lost", [False, True], ids=["kept", "state files lost"])
@pytest.mark.parametrize("path", [["stable"], ["stable", "beta"]], ids=["changed", "changed back"])
def test_another_bambu_folder_makes_no_edits_in_orca(env, path, lost, waiting, edit, older):  # noqa: F811
    pc = TwoSlicers(env, older)
    assert pc.offer(STAMP, "1.24") == "installed"
    if waiting:
        assert pc.offer(NEXT, "1.30") == "installed" and pc.density() == ["1.24"]
    if edit:
        _change(pc.orca, NEW, nozzle_temperature=["233"])
    if lost:
        statexml.unlink(pc.dirs.state)
        statexml.unlink(pc.dirs.edits)
    for folder in path:
        pc.bambu = getattr(pc, folder)
        pc.run()
    assert pc.offer(LATER, "1.35") == "installed"
    assert pc.density() == ["1.24"] and pc.edits() == (REAL_EDIT if edit else {"edited": {}, "deleted": []})
    assert older or NEW not in pc.hub.written[-1]["orca"]           # named there, the Hub would take 1.24 for an edit
    assert pc.offer(FOURTH, "1.40", [NEW, KIT]) == "installed"
    assert pc.density() == ["1.40"] and pc.density(KIT) == ["1.40"]
    assert _read(pc.orca, NEW)["nozzle_temperature"] == (["233"] if edit else OPRESET["nozzle_temperature"])


@HUBS
def test_an_update_waiting_in_both_slicers(env, older):  # noqa: F811
    """The other Bambu Studio folder has the preset from before."""
    pc = TwoSlicers(env, older)
    assert pc.offer(STAMP, "1.24") == "installed"
    pc.bambu = pc.stable
    pc.run()
    assert pc.offer(NEXT, "1.24") == "installed"
    assert pc.offer(LATER, "1.30") == "installed" and (pc.density(), pc.density(KIT)) == (["1.24"], ["1.24"])
    pc.bambu = pc.beta
    pc.run()
    assert pc.offer(FOURTH, "1.35") == "installed" and (pc.density(), pc.density(KIT)) == (["1.24"], ["1.24"])
    assert not installer.read_record(pc.dirs)["edits"]
    assert pc.offer(FIFTH, "1.40", [NEW, KIT]) == "installed"
    assert (pc.density(), pc.density(KIT)) == (["1.40"], ["1.40"])


@HUBS
def test_both_slicer_folders_changed(env, older):  # noqa: F811
    """Nothing proves what the other Orca Slicer folder holds: its values stay until the owner accepts the update."""
    pc = TwoSlicers(env, older)
    assert pc.offer(STAMP, "1.24") == "installed"
    old = dict(OPRESET, name=NEW, filament_density=["1.10"], nozzle_temperature=["233"])
    pc.orca = orca_fixture.make(pc.beta.root.parent, presets={N: (OPRESET, OINFO), NEW: (old, OINFO)}, user_id="222")
    pc.bambu = pc.stable
    pc.run()
    assert pc.offer(LATER, "1.35") == "installed" and pc.density() == ["1.10"]
    assert pc.edits()["unproven"] == {NEW: {"keys": ["filament_density", "nozzle_temperature"], "accepted": None}}
    assert pc.offer(FOURTH, "1.40", [NEW]) == "installed"
    assert pc.density() == ["1.40"] and not installer.read_record(pc.dirs)["edits"]


def test_an_interrupted_install_before_the_folder_changed(env, monkeypatch):  # noqa: F811
    pc = TwoSlicers(env, False)
    assert pc.offer(STAMP, "1.24") == "installed"

    def stopping(*args, **kw):
        raise Stop
    with monkeypatch.context() as patch:
        patch.setattr(installer, "_replace_installed", stopping)
        with pytest.raises(Stop):
            pc.offer(NEXT, "1.30", [NEW])
    assert pc.density() == ["1.30"]
    pc.bambu = pc.stable
    pc.run()
    assert pc.offer(LATER, "1.35") == "installed" and pc.density() == ["1.30"] and not pc.edits()["edited"]
    assert pc.offer(FOURTH, "1.40", [NEW]) == "installed" and pc.density() == ["1.40"]


# ---------- values without a proof: they stay until the owner accepts the update that was shown ----------

def _moved(density):
    return {N: OPRESET, NEW: dict(OPRESET, name=NEW, filament_density=[density])}


def _no_proof(env):  # noqa: F811
    """Build STAMP is in, the owner set NEW to 233, and the snapshot is lost."""
    c, orca, dirs = _refused_install(env, _moved("1.24"))
    _change(orca, NEW, nozzle_temperature=["233"])
    sync_io.shutil.rmtree(dirs.installed)
    return c, orca, dirs


def test_the_next_acceptance_replaces_values_without_a_proof(env, tmp_path, capsys):  # noqa: F811
    c, orca, dirs = _no_proof(env)
    assert _next(c, orca, dirs, _moved("1.35")) == "installed"
    assert _read(orca, NEW)["filament_density"] == ["1.24"] and _read(orca, NEW)["nozzle_temperature"] == ["233"]
    assert sync_io.held_reports(sync_io.load_state(dirs))[-1]["written"] == {"orca": []}      # else the Hub offers none
    assert "accept the updates on the Hub" in (dirs.base / "sync.log").read_text(encoding="utf-8")
    store.save_config(dirs, {"host": "hub.local", "port": 8710, "fp": "0" * 64, "device": "dev1"})
    cli.cmd_status(dirs, tmp_path / "appdata")
    out = capsys.readouterr().out
    assert "Not sure:" in out and NEW in out and "Your changes:" not in out
    c.st["accepted_updates"] = {"stamp": NEXT, "base": [], "orca": [NEW]}           # shown, then accepted: the same build
    assert _run(c, None, orca, dirs, now=T0 + 1200) == "installed"
    assert _read(orca, NEW)["filament_density"] == ["1.35"]
    assert _read(orca, NEW)["nozzle_temperature"] == OPRESET["nozzle_temperature"]
    assert not installer.read_record(dirs)["edits"]


def test_an_older_acceptance_does_not_replace_them(env):  # noqa: F811
    c, orca, dirs = _no_proof(env)
    assert _next(c, orca, dirs, _moved("1.35"), accepted=[NEW]) == "installed"
    c.calls.clear()
    assert _run(c, None, orca, dirs, now=T0 + 1200) in ("up_to_date", "uploaded") and not _names(c, "build")
    assert _next(c, orca, dirs, _moved("1.35"), LATER, T0 + 1800, [NEW]) == "installed"      # the same acceptance
    assert _read(orca, NEW)["filament_density"] == ["1.24"] and _read(orca, NEW)["nozzle_temperature"] == ["233"]
    assert _next(c, orca, dirs, _moved("1.40"), FOURTH, T0 + 2400, [NEW]) == "installed"     # other values: a new one
    assert _read(orca, NEW)["filament_density"] == ["1.40"]


def test_an_edit_made_after_they_were_found_stays(env):  # noqa: F811
    c, orca, dirs = _no_proof(env)
    assert _next(c, orca, dirs, _moved("1.35")) == "installed"
    _change(orca, NEW, nozzle_temperature=["240"])
    assert _next(c, orca, dirs, _moved("1.40"), LATER, T0 + 1200, [NEW]) == "installed"
    assert _read(orca, NEW)["filament_density"] == ["1.40"] and _read(orca, NEW)["nozzle_temperature"] == ["240"]


def test_a_record_saved_without_the_difference(env):  # noqa: F811
    """Old values that an earlier version of the record took for edits have no value of the build there."""
    c, orca, dirs = _refused_install(env, _moved("1.24"))
    for path in (dirs.edits, dirs.installed / installer.EDITS):
        statexml.write(path, {"stamps": {"orca": STAMP}, "edits": {"orca": {
            "edited": {NEW: {"filament_density": None}}, "deleted": []}}}, keep_old_form=False)
    assert _next(c, orca, dirs, _moved("1.35")) == "installed" and _read(orca, NEW)["filament_density"] == ["1.24"]
    assert _next(c, orca, dirs, _moved("1.40"), LATER, T0 + 1200, [NEW]) == "installed"
    assert _read(orca, NEW)["filament_density"] == ["1.40"] and not installer.read_record(dirs)["edits"]


def test_an_added_value_is_an_edit_with_a_proof(env):  # noqa: F811
    """The build has no such key, so the record has no value of it either."""
    c, orca, dirs = _refused_install(env, _moved("1.24"))
    _change(orca, NEW, filament_max_volumetric_speed=["9"])
    for number, stamp in enumerate((NEXT, LATER)):
        assert _next(c, orca, dirs, _moved(f"1.3{number}"), stamp, T0 + 600 * (number + 1), [NEW]) == "installed"
        assert _read(orca, NEW)["filament_max_volumetric_speed"] == ["9"]
        assert _read(orca, NEW)["filament_density"] == [f"1.3{number}"]


def test_a_stop_between_the_two_renames_of_the_snapshot(env, monkeypatch):  # noqa: F811
    c, orca, dirs = _refused_install(env, _moved("1.24"))
    rename = installer.Path.rename

    def stopping(path, target):
        if path.name == "installed" and path.parent.name.startswith(".installed."):
            raise Stop
        return rename(path, target)
    with monkeypatch.context() as patch:
        patch.setattr(installer.Path, "rename", stopping)
        patch.setattr(installer.shutil, "rmtree", lambda *args, **kw: None)     # nothing is cleaned up after a power loss
        with pytest.raises(Stop):
            _next(c, orca, dirs, _moved("1.30"))
    assert not dirs.installed.exists()
    assert _next(c, orca, dirs, _moved("1.35"), LATER, T0 + 1200) == "installed"
    assert not installer.read_record(dirs)["edits"] and not list(dirs.base.glob(".installed.*"))
    assert _next(c, orca, dirs, _moved("1.40"), FOURTH, T0 + 1800, [NEW]) == "installed"
    assert _read(orca, NEW)["filament_density"] == ["1.40"]
