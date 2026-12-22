"""Profiles, build publication and PC synchronization obey the current authority at each open."""
from __future__ import annotations

import io
import os

import pytest

from spoolwarden import config, datastore_mode as dm, library
from spoolwarden.bridge import registry
from spoolwarden.profiles import builds, lines, statexml, updates

import test_builds as tb
import test_generate as tg


pytestmark = pytest.mark.datastore_record  # The tests below publish their own temporary authority.
posix = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME without seals")  # mode transitions


@pytest.fixture
def record(tmp_path, monkeypatch):
    path = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)

    def write(mode, **fields):
        path.write_bytes(dm.render(dm.Record(mode=mode, **fields)))
        dm.forget_cache()

    write(dm.HOME)
    yield write
    dm.forget_cache()


def _seal(path):
    seal = dm.seal_path(path)
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_text("cutover", encoding="utf-8")
    return seal


def _upload():
    return builds.store_upload("live", io.BytesIO(tb.zip_of({"base/p.json": "{}"})), device_id="a")


def _writers(root):
    folder = root / "builds" / "20261111-121314"
    held = folder / "held" / "base" / "p.json"
    yield "C01", root / "lines.xml", lambda: lines.save({})
    yield "C01", root / "lines.xml", lines.load
    yield "C01", root / "lines.xml", lambda: lines.locked().__enter__()
    yield "C02", root / "live", _upload
    yield "C03", root / "owner-edits.xml", lambda: builds._forget_old_pc({})
    yield "C04", root / "builds", builds.sweep_uploads
    yield "C04", root / "builds", lambda: builds.run_build(None)
    yield "C04", folder, lambda: updates.record(folder, None, None, False)
    yield "C04", folder, lambda: builds.manifest(folder.name)
    yield "C05", root / "build-state.xml", lambda: builds._set_state(wait_live=True)
    yield "C05", root / "current.xml", lambda: builds.run_build(None)
    yield "C05", root / "deleted.xml", lambda: builds._forget_old_pc({})
    yield "C05", root / "rebuild-request", lambda: builds.request_rebuild("guard check")
    yield "C05", root / "restore-deleted", builds.restore_deleted_next
    yield "C06", root / "installed.xml", lambda: builds.record_installed(folder.name, "a")
    yield "C07", root / "updates.xml", lambda: builds._prune_accepted(folder)
    yield "C07", root / "updates.xml", lambda: builds.apply_updates(all_=True)
    yield "C07", root / "updates.xml", lambda: updates.save_accepted(root, {}, builds._write_json)
    yield "C08", root / "pc-heartbeat.xml", lambda: builds.record_heartbeat("a", "ok", None, None)
    yield "M18", held, lambda: updates._hold(root / "source", held, {}, {})


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_build_install_and_owner_transition(record, mode, monkeypatch):
    record(mode)
    monkeypatch.setattr(library, "load", lambda: tg.make_lib())
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    tb.pair("a")
    sm = tb.FakeSm(tb.SUNLU)
    tb.synced(sm)
    _upload()
    builds.request_rebuild("first")
    builds.restore_deleted_next()
    first = builds.run_build(sm, now=tg.NOW)
    assert first["ok"], first
    stamp = first["stamp"]
    assert lines.load() and builds.current()["stamp"] == stamp
    assert builds.build_zip(stamp)
    root = tb.profiles_dir()
    updates.save_accepted(root, {}, builds._write_json)
    builds.apply_updates(all_=True)
    builds.record_installed(stamp, "a", written={"base": ["p"]})
    assert builds.record_heartbeat("a", "ok", None, None)["stamp"] == stamp
    builds._forget_old_pc({})
    assert not statexml.exists(root / "installed.json")
    assert statexml.exists(root / "owner-edits.json")
    live = root / "live" / "user" / "base"
    out = root / "builds" / "20261111-121314" / "base"
    out.mkdir(parents=True)
    (out / "p.json").write_text("{}", encoding="utf-8")
    held = out.parent / "held" / "base"
    assert updates.classify(out, live, held)["p"]["status"] == "same"
    assert (held / "p.json").read_bytes() == b"{}"


@posix
@pytest.mark.parametrize("mode,fields,reason", [
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row"}, "cutover_row"),
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
    (dm.ENTERPRISE_PG, {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}, "sealed_source"),
])
def test_refused_mode_creates_neither_locks_nor_state(record, mode, fields, reason):
    record(mode, **fields)
    root = config.paths().state / "profiles"
    from spoolwarden.enterprise.store.errors import Unreachable
    # By position in _writers, in ENTERPRISE_PG: the calls that do not ask the database. lines.locked() takes a local
    # lock and sweep_uploads() empties a scratch folder; updates.record(), _prune_accepted() and updates._hold() are
    # given the old file build folder, which is closed. Every other writer needs the database.
    local_only = {2: None, 5: None}
    old_folder = {7, 15, 19}                                # calls refused as sealed_source
    scratch = {"lines.lock", "build.lock", "state.lock"}    # the only files those calls may leave under `root`
    for index, (_, _, call) in enumerate(_writers(root)):
        if mode == dm.ENTERPRISE_PG:
            expected = local_only.get(index, Unreachable)     # what this call raises; None: it returns
            if index in old_folder:
                _refused_sealed(call)
            elif expected is None:
                call()
            else:
                with pytest.raises(expected):
                    call()
            assert {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} <= scratch, index
        else:
            with pytest.raises(dm.DatastoreRefused) as caught:
                call()
            assert caught.value.reason == reason and caught.value.action
            assert not root.exists()


PG = {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}  # fields of an ENTERPRISE_PG record


def _refused_sealed(call):
    with pytest.raises(dm.DatastoreRefused) as caught:
        call()
    assert caught.value.reason == "sealed_source"


@posix
def test_pg_leaves_existing_old_build_files_unchanged(record):
    root = tb.profiles_dir()
    folder = root / "builds" / "20261111-121314"
    held = folder / "held" / "base" / "p.json"
    held.parent.mkdir(parents=True)
    held.write_text("old", encoding="utf-8")
    (folder / updates.SLICER).write_text("{}", encoding="utf-8")
    source = root / "source.json"
    source.write_text("new", encoding="utf-8")
    record(dm.ENTERPRISE_PG, **PG)
    before = tb.tree_files(root)
    _refused_sealed(lambda: updates.record(folder, None, None, False))
    _refused_sealed(lambda: updates._hold(source, held, {}, {}))
    assert tb.tree_files(root) == before


@posix
def test_pg_refuses_old_build_folder_through_a_symlink(record, tmp_path):
    old = tb.profiles_dir() / "builds"
    old.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(old, target_is_directory=True)
    record(dm.ENTERPRISE_PG, **PG)
    folder = link / "20261111-121314"
    _refused_sealed(lambda: updates.record(folder, None, None, False))
    _refused_sealed(lambda: updates._hold(tmp_path / "source", folder / "held" / "base" / "p.json", {}, {}))
    assert not list(old.iterdir())


@posix
def test_pg_scratch_workspace_stays_usable(record):
    record(dm.ENTERPRISE_PG, **PG)
    folder = builds._builds() / "20261111-121314"
    (folder / "base").mkdir(parents=True)
    (folder / "base" / "p.json").write_text("{}", encoding="utf-8")
    assert updates.record(folder, None, None, False)["base"]["p"]["status"] == "new"
    assert (folder / updates.SLICER).is_file()
    held = folder / "held" / "base" / "p.json"
    held.parent.mkdir(parents=True, exist_ok=True)
    updates._hold(folder / "base" / "p.json", held, {}, {})
    assert held.read_bytes() == b"{}"


@posix
def test_each_seal_prevents_its_first_side_effect(record):
    root = tb.profiles_dir()
    for code, path, call in _writers(root):
        seal = _seal(path)
        before = tb.tree_files(root)
        with pytest.raises(dm.DatastoreRefused) as caught:
            call()
        assert caught.value.reason == "sealed_source" and code in caught.value.detail
        assert tb.tree_files(root) == before
        seal.unlink()


@posix
def test_lines_cannot_migrate_or_save_after_seal(record):
    root = tb.profiles_dir()
    root.mkdir(parents=True)
    legacy = root / "lines.json"
    legacy.write_text('{"lines":[]}', encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused):
        with lines.transaction():
            _seal(root / "lines.xml")
    before = tb.tree_files(root)
    with pytest.raises(dm.DatastoreRefused):
        lines.load()
    assert tb.tree_files(root) == before


@posix
def test_seal_while_receiving_preserves_old_tree(record, monkeypatch):
    tb.pair("a")
    _upload()
    root = tb.profiles_dir()
    before = tb.tree_files(root / "live")
    extract = builds._extract

    def extracted(*args, **kwargs):
        count = extract(*args, **kwargs)
        _seal(root / "live")
        return count

    monkeypatch.setattr(builds, "_extract", extracted)
    with pytest.raises(dm.DatastoreRefused):
        builds.store_upload("live", io.BytesIO(tb.zip_of({"base/q.json": "{}"})), device_id="a")
    assert tb.tree_files(root / "live") == before
    assert not list(root.glob("upload-*.tmp"))


@posix
def test_refusal_during_build_is_not_a_failed_build_result(record, monkeypatch):
    root = tb.profiles_dir()

    def refused(*args):
        _seal(root / "current.xml")
        builds.current()

    monkeypatch.setattr(builds, "_snapshot_live_inputs", refused)
    with pytest.raises(dm.DatastoreRefused) as caught:
        builds.run_build(None)
    assert caught.value.reason == "sealed_source"
    assert not (root / "current.xml").exists()
    assert builds._state()["last_attempt"]["ok"] is None


@posix
def test_sealed_build_prevents_cached_updates_and_install(record):
    root = tb.profiles_dir()
    stamp = "20261111-121314"
    folder = root / "builds" / stamp
    folder.mkdir(parents=True)
    statexml.write_plain(folder / "BUILD.json", {"presets": []})
    builds._write_json(root / "current.json", {"stamp": stamp})
    assert builds.updates_view()["stamp"] == stamp
    _seal(folder)
    for call in (builds.updates_view, lambda: builds.record_installed(stamp, "a")):
        with pytest.raises(dm.DatastoreRefused):
            call()
    assert not (root / "installed.xml").exists()


@posix
def test_held_copy_rechecks_after_read(record, monkeypatch):
    root = tb.profiles_dir()
    held = root / "builds" / "20261111-121314" / "held" / "base" / "p.json"

    source = root / "live" / "user" / "base" / "p.json"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"{}")
    read_bytes = type(source).read_bytes

    def seal_after_read(path):
        data = read_bytes(path)
        if path == source:
            _seal(held)
        return data

    monkeypatch.setattr(type(source), "read_bytes", seal_after_read)
    with pytest.raises(dm.DatastoreRefused) as caught:
        updates._hold(source, held, {}, {})
    assert "M18" in caught.value.detail and dm.seal_path(held).exists()
    assert not held.exists()


@posix
@pytest.mark.parametrize("point", ["owner", "meta"])
def test_refusal_after_live_swap_restores_previous_upload(record, monkeypatch, point):
    tb.pair("a")
    _upload()
    root = tb.profiles_dir()
    builds._write_json(root / "installed.json", {"stamp": "20250101-000000", "device_id": "a"})
    builds._write_json(root / "deleted.json", {"deleted_before": ["keep"]})
    before = tb.tree_files(root)
    refusal = dm.DatastoreRefused("sealed_source")

    def refuse(*args):
        assert (root / "live/user/base/new.json").is_file()
        raise refusal

    monkeypatch.setattr(builds, "_forget_old_pc" if point == "owner" else "_write_json", refuse)
    with pytest.raises(dm.DatastoreRefused) as caught:
        builds.store_upload("live", io.BytesIO(tb.zip_of({"base/new.json": "{}"})), device_id="a", fresh=True)
    assert caught.value is refusal
    assert tb.tree_files(root) == before
    assert not list(root.glob("upload-*.tmp"))


@posix
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_retention_refusal_preserves_history_and_publication_state(record, monkeypatch, caplog, held, late):
    monkeypatch.setattr(library, "load", lambda: tg.make_lib())
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    tb.pair("a")
    sm = tb.FakeSm(tb.SUNLU)
    tb.synced(sm)
    monkeypatch.setattr(builds, "KEEP", 1)
    first = builds.run_build(sm, now=tg.NOW)
    assert first["ok"]
    folder = tb.profiles_dir() / "builds" / first["stamp"]
    copy = folder / "held" / "base" / "keep.json"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(b"{}")
    target = copy if held else folder
    builds.request_rebuild("retention")
    if late:
        prune = builds._prune

        def seal_then_prune():
            _seal(target)
            prune()

        monkeypatch.setattr(builds, "_prune", seal_then_prune)
        result = builds.run_build(sm, now=tg.NOW + 1)
        assert result["ok"] and result["stamp"] != first["stamp"]
        assert builds.current()["stamp"] == result["stamp"]
        assert builds._state()["last_attempt"]["ok"] is True
        assert builds._pending_request() is None
        assert "sealed_source" in caplog.text and dm.ACTIONS["sealed_source"] in caplog.text
    else:
        _seal(target)
        with pytest.raises(dm.DatastoreRefused) as caught:
            builds.run_build(sm, now=tg.NOW + 1)
        assert caught.value.reason == "sealed_source"
        assert statexml.read(tb.profiles_dir() / "current.json")["stamp"] == first["stamp"]
        assert builds._pending_request() is not None
    assert copy.read_bytes() == b"{}"
    assert dm.seal_path(target).exists()


@posix
@pytest.mark.parametrize("file, code", [("updates.xml", "C07"), ("owner-edits.xml", "C03")])
@pytest.mark.parametrize("waiting", [False, True])
def test_install_refuses_before_replacing_any_state(record, monkeypatch, file, code, waiting):
    tb.pair("a")
    from contextlib import contextmanager

    root = tb.profiles_dir()
    stamp = "20261111-121314"
    folder = root / "builds" / stamp
    folder.mkdir(parents=True)
    statexml.write_plain(folder / "BUILD.json", {"presets": []})
    builds._write_json(root / "installed.json", {"stamp": "20250101-000000", "device_id": "a"})
    updates.save_accepted(root, {"base": {"p": "keep"}}, builds._write_json)
    builds._write_json(root / "owner-edits.json", {"stamp": "20250101-000000"})
    before = tb.tree_files(root)
    locked = builds._locked

    @contextmanager
    def seal_on_entry(name):
        with locked(name):
            if name == "state.lock":
                _seal(root / file)
            yield

    if waiting:
        monkeypatch.setattr(builds, "_locked", seal_on_entry)
    else:
        _seal(root / file)
    with pytest.raises(dm.DatastoreRefused) as caught:
        builds.record_installed(stamp, "a", written={"base": ["p"]})
    assert caught.value.reason == "sealed_source" and code in caught.value.detail
    after = tb.tree_files(root)
    del after[dm.seal_path(root / file).name]
    assert {k: v for k, v in after.items() if k not in ("live.lock", "state.lock")} == before


@posix
def test_classify_checks_canonical_live_seal_before_indexing_subtree(record):
    root = tb.profiles_dir()
    live = root / "live" / "user" / "base"
    out = root / "builds" / "20261111-121314" / "base"
    held = out.parent / "held" / "base"
    for tree in (live, out):
        tree.mkdir(parents=True)
        (tree / "p.json").write_text("{}", encoding="utf-8")
    _seal(root / "live")
    with pytest.raises(dm.DatastoreRefused) as caught:
        updates.classify(out, live, held)
    assert caught.value.reason == "sealed_source" and "C02" in caught.value.detail
    assert not held.exists()


@posix
@pytest.mark.parametrize("file", ["state.lock", "restore-deleted", "updates.xml"])
def test_cleanup_refusal_after_publication_preserves_build_success(record, monkeypatch, caplog, file):
    monkeypatch.setattr(library, "load", lambda: tg.make_lib())
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    tb.pair("a")
    sm = tb.FakeSm(tb.SUNLU)
    tb.synced(sm)
    builds.restore_deleted_next()
    root = tb.profiles_dir()
    write = builds._write_json

    def seal_after_publication(path, value):
        write(path, value)
        if path == root / "current.json":
            _seal(root / file)

    monkeypatch.setattr(builds, "_write_json", seal_after_publication)
    result = builds.run_build(sm, now=tg.NOW)
    assert result["ok"] and builds.current()["stamp"] == result["stamp"]
    assert dm.seal_path(root / file).exists()
    assert "sealed_source" in caplog.text and dm.ACTIONS["sealed_source"] in caplog.text
    if file == "restore-deleted":
        assert (root / file).is_file()


@posix
def test_update_preflight_refuses_sealed_missing_telemetry_before_probe(record, monkeypatch):
    from spoolwarden import telemetry_history, update_preflight, updates as hub_updates

    path = config.paths().state / telemetry_history.FILE
    assert not path.exists()
    _seal(path)
    monkeypatch.setattr(hub_updates, "idle_problem", lambda: None)
    for refusal in (update_preflight.site(config.load(), live=False), hub_updates.job_refusal("update")):
        assert "sealed_source" in refusal and dm.ACTIONS["sealed_source"] in refusal
        assert str(path) not in refusal


@posix
def test_update_admission_refuses_sealed_missing_native_database_before_probe(record, monkeypatch, tmp_path):
    from spoolwarden import release, update_preflight

    path = tmp_path / "inventory.db"
    monkeypatch.setattr(update_preflight, "native_db", lambda: path)
    _seal(path)
    with pytest.raises(release.ReleaseError) as caught:
        with update_preflight.admission({"inventory_backend": "native"}, "0.8.2"):
            pytest.fail("sealed inventory admitted")
    assert "sealed_source" in str(caught.value) and dm.ACTIONS["sealed_source"] in str(caught.value)
    assert str(path) not in str(caught.value)
