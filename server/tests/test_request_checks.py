"""The safety checks of a request: what is kept between them is never served once the file or the folders changed, a
writer looks for itself every time, and the count of the costly steps per request stays low."""
import contextvars
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from spoolwarden import alerts_api, config, datastore_mode as dm, event_sink, events, pairing, safe_fs, status
from spoolwarden.api import create_app
from spoolwarden.event_sink import StoreSink
from spoolwarden.inventory import save_records
from spoolwarden.secret_text import secrets
from spoolwarden.inventory_client import InventoryClient
from test_save_records import KEY, _record

posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows keeps nothing by signature and reads no mode record")  # the Linux-only tests


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Own folders, an own HOME record, and files that count as settled at once."""
    for name in ("etc", "state", "backups", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    path = tmp_path / "record" / dm.RECORD_NAME
    path.parent.mkdir()
    path.write_bytes(dm.render(dm.Record(mode=dm.HOME, generation=1, changed_at="2026-12-01T00:00:00Z", release="1.0.0")))
    monkeypatch.setattr(safe_fs, "SETTLED_NS", 0)
    monkeypatch.setattr(save_records, "_kept", {})
    save_records._verdicts.clear()
    with pytest.MonkeyPatch.context() as record:      # undone before the harness checks its own record path
        record.setattr(dm, "record_path", lambda: path)
        dm.forget_cache()
        yield path
    dm.forget_cache()
    event_sink.set_sink(None)


def _count(monkeypatch, owner, name) -> list:
    """The calls of `owner.name` from here on."""
    real, seen = getattr(owner, name), []
    monkeypatch.setattr(owner, name, lambda *a, **k: seen.append(a) or real(*a, **k))
    return seen


def _tick() -> None:
    time.sleep(0.05)     # past one step of the file system's clock, as any later change of a settled file is


def _other(path: Path) -> bytes:
    """The record's bytes for another generation: the same length."""
    return dm.render(replace(dm.parse(path.read_bytes()), generation=2))


@posix_only
def test_an_unchanged_record_is_read_once(home, monkeypatch):
    reads = _count(monkeypatch, dm, "_record_bytes")
    assert [dm.read_mode().mode for _ in range(5)] == [dm.HOME] * 5 and len(reads) == 1


@posix_only
def test_a_record_just_written_is_read_again_each_time(home, monkeypatch):
    monkeypatch.setattr(safe_fs, "SETTLED_NS", 3600 * 10**9)
    reads = _count(monkeypatch, dm, "_record_bytes")
    first, second = dm.read_mode(), dm.read_mode()
    assert first.ok and len(reads) == 2 and second.record is first.record      # `readiness` keys its answer on it


@posix_only
@pytest.mark.parametrize("how", ["replaced", "in place"])
def test_a_changed_record_is_seen_by_the_next_call(home, how):
    assert dm.read_mode().record.generation == 1
    data = _other(home)
    assert len(data) == home.stat().st_size
    _tick()
    if how == "replaced":
        new = home.with_name("new")
        new.write_bytes(data)
        os.replace(new, home)
    else:
        with open(home, "r+b") as fh:
            fh.write(data)
    assert dm.read_mode().record.generation == 2


@posix_only
def test_a_removed_record_is_seen_by_the_next_call(home):
    assert dm.read_mode().ok
    home.unlink()
    assert dm.read_mode().reason == "record_missing"


@posix_only
def test_a_changed_mode_of_the_record_is_seen_by_the_next_call(home, monkeypatch):
    assert dm.read_mode().ok
    reads = _count(monkeypatch, dm, "_record_bytes")
    _tick()
    os.chmod(home, 0o000)
    state = dm.read_mode()
    assert os.geteuid() == 0 or state.reason == "record_unreadable"
    assert len(reads) == 1


@posix_only
def test_a_changed_user_of_this_process_reads_the_record_again(home, monkeypatch):
    """A changed owner of the file moves its change time like the mode; a changed user of the process moves nothing."""
    assert dm.read_mode().ok
    reads = _count(monkeypatch, dm, "_record_bytes")
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    assert dm.read_mode().ok and len(reads) == 1


@posix_only
def test_a_changed_save_record_is_judged_again(home, monkeypatch):
    save_records.store(_record())
    parses = _count(monkeypatch, save_records, "_parse")
    path = save_records._path(KEY)
    assert save_records.problems()[0] == [] and save_records.problems()[0] == [] and len(parses) == 1
    _tick()
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 1
    with open(path, "r+b") as fh:
        fh.write(data)
    assert save_records.problems()[0] == [path]
    _tick()
    path.write_bytes(save_records.render(_record(looks=save_records.LOOKS)))
    assert [r["key"] for r in save_records.problems()[3]] == [KEY]
    assert [r["key"] for r in save_records.problems()[3]] == [KEY]
    path.unlink()
    assert save_records.problems() == ([], [], 0, [])


def test_the_folders_follow_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "one"))
    assert config.paths().state == tmp_path / "one" and config.paths() is config.paths()
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "two"))
    assert config.paths().state == tmp_path / "two"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "three"))
    assert config.paths().state == tmp_path / "three"


@posix_only
def test_a_seal_under_folders_set_later_is_found(home, tmp_path, monkeypatch):
    for name in ("first", "second"):
        store = tmp_path / name / "sub" / "file"
        store.parent.mkdir(parents=True)
        monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / name))
        dm.guard_store("O14", store)
        dm.seal_path(store.parent).touch()
        with pytest.raises(dm.DatastoreRefused):
            dm.guard_store("O14", store)


@posix_only
def test_a_writer_looks_for_the_seal_again_and_a_read_once_a_request(home, tmp_path, monkeypatch):
    store = config.paths().state / "file"
    looks = _count(monkeypatch, dm, "is_sealed")

    @dm.one_settings_reading
    def request():
        dm.guard_store("O14", store, read=True)
        first = len(looks)
        dm.guard_store("O14", store, read=True)
        assert len(looks) == first
        dm.seal_path(store).touch()
        with pytest.raises(dm.DatastoreRefused):
            dm.guard_store("O14", store)

    request()

    @dm.one_settings_reading
    def next_request():
        with pytest.raises(dm.DatastoreRefused):
            dm.guard_store("O14", store, read=True)

    next_request()
    dm.seal_path(store).unlink()
    dm.guard_store("O14", store, read=True)        # outside a request nothing is kept
    dm.seal_path(store).touch()
    with pytest.raises(dm.DatastoreRefused):
        dm.guard_store("O14", store, read=True)


@posix_only
def test_a_long_request_looks_for_the_seal_again(home, monkeypatch):
    store = config.paths().state / "file"
    monkeypatch.setattr(dm, "SEAL_REUSE_S", 0.01)

    @dm.one_settings_reading
    def request():
        dm.guard_store("O14", store, read=True)
        dm.seal_path(store).touch()
        _tick()
        with pytest.raises(dm.DatastoreRefused):
            dm.guard_store("O14", store, read=True)

    request()


@posix_only
def test_a_task_that_outlives_its_request_looks_for_the_seal_itself(home, monkeypatch):
    store = config.paths().state / "file"
    monkeypatch.setattr(dm, "SEAL_REUSE_S", 3600)

    @dm.one_settings_reading
    def request():
        dm.guard_store("O14", store, read=True)
        return contextvars.copy_context()      # what a task started by the request holds

    task = request()
    dm.seal_path(store).touch()
    with pytest.raises(dm.DatastoreRefused):
        task.run(dm.guard_store, "O14", store, read=True)


@posix_only
@pytest.mark.parametrize("variable, below", [("SPOOLWARDEN_BACKUPS", "."), ("SPOOLWARDEN_NATIVE_INVENTORY_DB", "..")])
def test_a_seal_under_one_folder_set_later_is_found(home, tmp_path, monkeypatch, variable, below):
    """Only that one variable changes, so every other part of what the closing folders are kept under stays."""
    for name in ("first", "second"):
        store = tmp_path / name / "sub" / "file"
        store.parent.mkdir(parents=True)
        root = tmp_path / name
        monkeypatch.setenv(variable, str(root if below == "." else root / "inventory.db"))
        dm.guard_store("O14", store)
        dm.seal_path(store.parent).touch()
        with pytest.raises(dm.DatastoreRefused):
            dm.guard_store("O14", store)


def test_no_secret_stays_in_the_masked_texts_kept(monkeypatch):
    monkeypatch.setattr(alerts_api, "_masked_by_digest", {})
    made_up = ("hunter2made", "tok3nmadeup")
    texts = [f"login password={made_up[0]} failed", f"see http://user:{made_up[1]}@printer.local/x", "plain text",
             "lone \udc80 sign", f"password={made_up[0]} " + "x" * alerts_api.MASKED_LENGTH]
    expected = [secrets(t) for t in texts]
    assert not any(word in out for word in made_up for out in expected)
    assert [alerts_api._masked(t) for t in texts] == expected
    assert [alerts_api._masked(t) for t in texts] == expected      # from what is kept
    kept = alerts_api._masked_by_digest
    assert sorted(kept.values()) == sorted(expected[:-1])          # the long one is not kept
    assert all(isinstance(key, bytes) and len(key) == 32 for key in kept)
    assert not any(word in repr(kept) for word in made_up)


def test_the_masked_texts_kept_stay_bounded(monkeypatch):
    monkeypatch.setattr(alerts_api, "_masked_by_digest", {})
    monkeypatch.setattr(alerts_api, "MASKED_TEXTS", 3)
    texts = [f"text {n}" for n in range(10)]
    assert [alerts_api._masked(t) for t in texts] == texts
    assert 0 < len(alerts_api._masked_by_digest) <= 3


@posix_only
def test_both_job_units_are_asked_in_one_call(monkeypatch):
    calls = []

    class Answer:
        stdout = "ActiveState=inactive\n\nActiveState=failed\n\nActiveState=inactive\n"

    monkeypatch.setattr(status.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or Answer())
    token = status._ASKED_UNITS.set({})
    try:
        assert status._unit_failure(status.LIBRARY_UNIT) is None
        assert status._unit_failure(status.BUILD_UNIT) is not None
    finally:
        status._ASKED_UNITS.reset(token)
    assert len(calls) == 1 and calls[0][2:5] == [status.LIBRARY_UNIT, status.BUILD_UNIT, status.hostlayout.BACKUP_UNIT]


# route -> at most (reads of the mode record, looks for a seal, maskings of a text) for one request after the first
BOUNDS = {"/api/info": (0, 6, 0), "/api/printers": (0, 16, 0), "/api/events": (0, 14, 0), "/api/health": (1, 200, 0)}


@posix_only
def test_the_checks_of_a_request_stay_few(home, spoolman_url, monkeypatch):
    log = events.EventStore()
    event_sink.set_sink(StoreSink(log))
    for n in range(100):
        log.write("print.finished", {"type": "printer", "id": "p-1", "name": f"Printer {n}"}, {"type": "hub"},
                  {"job": f"job {n}"})
    for n in range(40):
        save_records.store(_record(f"{n:064x}", phase=save_records.PLANNED, tag="", uid=None))
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    pairing.make_cert("fkhost", [], config.paths().etc)
    hub = TestClient(create_app(sm=sm))
    headers = {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue("Pixel").code)}
    for route in BOUNDS:
        assert hub.get(route, headers=headers).status_code == 200
    reads = _count(monkeypatch, dm, "_record_bytes")
    looks = _count(monkeypatch, dm, "is_sealed")
    masked = _count(monkeypatch, alerts_api, "secrets")
    got = {}
    for route in BOUNDS:
        for seen in (reads, looks, masked):
            seen.clear()
        assert hub.get(route, headers=headers).status_code == 200
        got[route] = (len(reads), len(looks), len(masked))
    print("counts", got)
    assert all(n <= most for route, bounds in BOUNDS.items() for n, most in zip(got[route], bounds)), got
