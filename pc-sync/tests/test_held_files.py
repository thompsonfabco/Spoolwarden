"""A queue file another program has open (a copy, antivirus, backup): Windows refuses to replace, open or remove it."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from sw_sync import store, submit_store

pytestmark = pytest.mark.skipif(sys.platform != "win32",  # these need Windows' own refusal of an open file
                                reason="only Windows refuses a file another program has open")

HELD = 0.4  # seconds the other program keeps the file in the tests that expect success


def _reader(path: Path):
    """Open the file as a copy of it does: others may read and write it, not replace or remove it."""
    return open(path, "rb")


def _alone(path: Path):
    """Open the file shared with nobody, as a scanner may: it cannot be opened a second time."""
    import ctypes
    from ctypes import wintypes
    import msvcrt
    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                       wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80000000, 0, None, 3, 0x80, None)  # GENERIC_READ, no sharing, OPEN_EXISTING
    assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    return open(msvcrt.open_osfhandle(handle, 0), "rb")


@pytest.fixture
def dirs(tmp_path):
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "data")
    dirs.ensure()
    return dirs


def _later(action) -> threading.Timer:
    timer = threading.Timer(HELD, action)
    timer.start()
    return timer


@pytest.mark.parametrize("name", [submit_store.UPLOADS_FILE, "journal.json"])
def test_a_write_waits_for_a_program_that_reads_the_file(dirs, name):
    path = dirs.queue_dir / name
    path.write_bytes(b"[]")
    save = submit_store._save_uploads_raw if name == submit_store.UPLOADS_FILE else submit_store._save_journal_raw
    timer = _later(_reader(path).close)
    try:
        save(dirs, [{"account": "a"}])
    finally:
        timer.join()
    assert b'"account"' in path.read_bytes()


def test_a_file_that_stays_held_gives_the_old_error_and_leaves_no_temporary_file(dirs, monkeypatch):
    monkeypatch.setattr(store, "_HELD_WAIT", 0.3)
    path = dirs.queue_dir / submit_store.UPLOADS_FILE
    path.write_bytes(b"[]")
    with _reader(path), pytest.raises(submit_store.QueueTrouble, match="uploads.json: Access is denied"):
        submit_store._save_uploads_raw(dirs, [{"account": "a"}])
    assert path.read_bytes() == b"[]"
    assert not list(dirs.queue_dir.glob("*.tmp"))


def _send_lock(dirs) -> Path:
    with submit_store.content_lock(dirs, "a", "s", "p"):
        path, = dirs.queue_dir.glob("send-*.lock")
    return path


def test_a_send_lock_held_for_a_moment_is_then_taken(dirs):
    path = _send_lock(dirs)
    path.write_bytes(b"")
    timer = _later(_alone(path).close)
    try:
        with submit_store.content_lock(dirs, "a", "s", "p"):
            pass
    finally:
        timer.join()


def test_a_send_lock_that_stays_held_gives_the_old_error(dirs, monkeypatch):
    monkeypatch.setattr(store, "_HELD_WAIT", 0.3)
    path = _send_lock(dirs)
    path.write_bytes(b"")
    with _alone(path), pytest.raises(submit_store.QueueTrouble, match="Permission denied"):
        with submit_store.content_lock(dirs, "a", "s", "p"):
            pass


def test_a_send_lock_read_while_its_sender_ends_is_still_removed(dirs):
    timers = []
    with submit_store.content_lock(dirs, "a", "s", "p"):
        path, = dirs.queue_dir.glob("send-*.lock")
        timers.append(_later(_reader(path).close))
    timers[0].join()
    assert not path.exists()
