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
    for _, _, call in _writers(root):
        with pytest.raises(dm.DatastoreRefused) as caught:
            call()
        assert caught.value.reason == reason and caught.value.action
        assert not root.exists()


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

    class Source:
        def read_bytes(self):
            _seal(held)
            return b"{}"

    with pytest.raises(dm.DatastoreRefused):
        updates._hold(Source(), held, {}, {})
    assert not held.exists()


@posix
@pytest.mark.parametrize("point", ["owner", "meta"])
def test_refusal_after_live_swap_restores_previous_upload(record, monkeypatch, point):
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
