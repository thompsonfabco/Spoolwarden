"""File authority for the catalog snapshot, its controls, local entries and the optional token."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode as dm, library
from spoolwarden.cli import cmd_catalog_presets as commands

pytestmark = pytest.mark.datastore_record    # These tests manage the authority record.
posix = pytest.mark.skipif(os.name == "nt", reason="Windows has fixed HOME")    # Only POSIX consumes seals.
_ENTRY = Path(__file__).parent / "data/library/library/elegoo/petg-cf.json"    # A valid sample from the catalog.


@pytest.fixture
def catalog(tmp_path, monkeypatch, no_library):
    record = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(library, "_load_cache", None)
    monkeypatch.setattr(library.event_sink, "_sink", library.event_sink.NullSink())
    monkeypatch.setattr(commands, "_request_rebuild", lambda reason: None)

    def set_mode(mode, **fields):
        record.write_bytes(dm.render(dm.Record(mode=mode, **fields)))
        dm.forget_cache()

    set_mode(dm.HOME)
    yield set_mode
    dm.forget_cache()


def _release(tmp_path):
    source = tmp_path / "release"
    data = _ENTRY.read_bytes()
    entry = json.loads(data)
    rel = library.rel_path(entry)
    (source / rel).parent.mkdir(parents=True)
    (source / rel).write_bytes(data)
    row = {**entry, "path": rel, "sha256": hashlib.sha256(data).hexdigest()}
    index = {"schema_version": 1, "library_version": 1, "entries": [row]}
    (source / "index.json").write_text(json.dumps(index), encoding="utf-8")
    return source


def _opener(req, timeout):
    return io.BytesIO(b'{"schema_version":1,"library_version":2,"entries":[]}')


def _seal(path):
    marker = dm.seal_path(path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("test", encoding="ascii")
    return marker


@pytest.mark.parametrize("mode", [dm.HOME, pytest.param(dm.LEGACY_SPLIT, marks=posix)])
def test_catalog_writers_allowed(catalog, tmp_path, mode, monkeypatch):
    catalog(mode)
    assert commands.cmd_library_adopt(str(_release(tmp_path))) == 0
    assert library.load().version == 1
    update = library.update
    monkeypatch.setattr(library, "update", lambda url, **kwargs: update("https://catalog.example/", opener=_opener, **kwargs))
    assert commands.cmd_library_update(False) == 0
    assert library.load().version == 2
    assert library.rollback() == 1
    assert library.load().version == 1
    _, key = library.add_local(_ENTRY.read_bytes())
    assert library.load().local_count == 1
    assert library.remove_local(key)
    assert library.write_token("fixture").is_file()
    assert library._token() == "fixture"
    assert library.remove_token()


@posix
@pytest.mark.parametrize("mode,fields,reason", [
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row", "generation": 2}, "cutover_row"),
    (dm.ENTERPRISE_PG, {"cutover_id": "one", "system_identifier": "1", "database_name": "db"}, "sealed_source"),
])
def test_denied_before_side_effects(catalog, tmp_path, mode, fields, reason):
    source = _release(tmp_path)
    catalog(mode, **fields)
    from spoolwarden.enterprise.store.errors import Unreachable
    for operation in (
        lambda: library._write_state("current.json", {}), lambda: library._prune(set()),
        lambda: library.adopt(source), lambda: library.update("https://catalog.example/", opener=_opener),
        library.rollback, lambda: library.add_local(_ENTRY.read_bytes()), lambda: library.remove_local("a--b"),
        lambda: library.write_token("fixture"), library.remove_token, library.load, library.local_list, library._token,
    ):
        allowed = (dm.DatastoreRefused, Unreachable) if mode == dm.ENTERPRISE_PG else dm.DatastoreRefused
        with pytest.raises(allowed) as caught:
            operation()
        if isinstance(caught.value, dm.DatastoreRefused):
            assert caught.value.reason == reason and caught.value.action
    if mode == dm.ENTERPRISE_PG:    # the database is away: only the local change lock may be left behind
        assert {p.relative_to(config.paths().state).as_posix()
                for p in config.paths().state.rglob("*")} <= {"library.lock"}
    else:
        assert not config.paths().state.exists()
    assert not config.paths().etc.exists()


@posix
@pytest.mark.parametrize("target", ["library", "library/current.xml", "library/versions", "library-local"])
def test_loaded_catalog_rechecks_seals(catalog, tmp_path, target):
    library.adopt(_release(tmp_path))
    assert library.load().version == 1
    _seal(config.paths().state / target)
    with pytest.raises(dm.DatastoreRefused, match=".+") as refused:
        library.load()
    assert refused.value.reason == "sealed_source"
    if target == "library-local":
        with pytest.raises(dm.DatastoreRefused):
            library.add_local(_ENTRY.read_bytes())
    else:
        with pytest.raises(dm.DatastoreRefused):
            library.rollback()


@posix
def test_token_and_local_removal_recheck_independent_seals(catalog):
    _, key = library.add_local(_ENTRY.read_bytes())
    local = config.paths().state / "library-local"
    file = next(local.glob("*/*.xml"))
    marker = _seal(local)
    with pytest.raises(dm.DatastoreRefused):
        library.remove_local(key)
    assert file.exists()
    marker.unlink()
    token = library.write_token("fixture")
    _seal(token)
    for operation in (library._token, library.remove_token, lambda: library.write_token("replacement")):
        with pytest.raises(dm.DatastoreRefused) as caught:
            operation()
        assert "S26" in caught.value.detail
    assert token.read_text(encoding="utf-8").strip() == "fixture"


@posix
def test_seal_after_download_blocks_publication_and_check_record(catalog):
    root = config.paths().state / "library"

    def seal_after_download(req, timeout):
        _seal(root / "versions")
        return _opener(req, timeout)

    with pytest.raises(dm.DatastoreRefused) as caught:
        library.update("https://catalog.example/", opener=seal_after_download)
    assert "C10" in caught.value.detail
    assert not list((root / "versions").iterdir())
    assert not (root / "current.xml").exists()
    assert not (root / "last_check.xml").exists()


@posix
def test_cli_refusal_preserves_action_without_opening_the_store(catalog, tmp_path, monkeypatch):
    source = _release(tmp_path)
    _seal(config.paths().state / "library" / "versions")
    rows = []
    monkeypatch.setattr(commands, "_failed_row", lambda message, action: rows.append((message, action)) or 1)
    assert commands.cmd_library_update(False) == 1
    assert commands.cmd_library_adopt(str(source)) == 1
    assert len(rows) == 2
    assert all("sealed_source" in message and action == dm.ACTIONS["sealed_source"] for message, action in rows)
    assert not (config.paths().state / "library.lock").exists()


@posix
def test_cli_adopt_checks_local_count_before_install(catalog, tmp_path, monkeypatch):
    source = _release(tmp_path)
    state = config.paths().state
    _seal(state / "library-local")
    failures = []
    monkeypatch.setattr(commands, "_failed_row", lambda message, action: failures.append((message, action)) or 1)
    assert commands.cmd_library_adopt(str(source)) == 1
    assert failures and failures[0][1] == dm.ACTIONS["sealed_source"]
    assert not (state / "library").exists()
    assert not (state / "library.lock").exists()


@posix
def test_sealed_event_store_prevents_catalog_changes(catalog, tmp_path, monkeypatch):
    from spoolwarden import event_sink, events

    source = _release(tmp_path)
    assert library.adopt(source) == 1
    _, key = library.add_local(_ENTRY.read_bytes())
    state = config.paths().state
    sink = event_sink.StoreSink(events.EventStore(state / "events"))
    monkeypatch.setattr(event_sink, "_sink", sink)
    seal = _seal(state / "events")
    for operation in (library.rollback, lambda: library.remove_local(key),
                      lambda: library.add_local(_ENTRY.read_bytes()),
                      lambda: library.update("https://catalog.example/", opener=_opener)):
        with pytest.raises(dm.DatastoreRefused) as caught:
            operation()
        assert caught.value.reason == "sealed_source" and "O01" in caught.value.detail
        assert library.load().version == 1
        assert library.load().local_count == 1
        assert library.last_check() is None
    seal.unlink()
    assert library.rollback() == 0
