"""Seal contents are optional diagnostics, never authority to reopen a store."""
import os

import pytest

from spoolwarden import datastore_mode as dm


def test_missing_and_regular_seals(tmp_path):
    store = tmp_path / "inventory.db"
    assert not dm.is_sealed(store)
    assert dm.read_seal(store) == ""
    dm.seal_path(store).write_text("cutover-7\n", encoding="utf-8")
    assert dm.read_seal(store) == "cutover-7"


@pytest.mark.parametrize("kind", ["link", "fifo", "oversize", "directory", "hardlink"])
def test_odd_seal_is_never_opened_but_still_refuses(tmp_path, monkeypatch, kind):
    store = tmp_path / "inventory.db"
    seal = dm.seal_path(store)
    target = tmp_path / "unrelated"
    target.write_bytes(b"unrelated contents")
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("no named pipes on this filesystem")
        os.mkfifo(seal)
    elif kind == "link":
        try:
            seal.symlink_to(target)
        except OSError:
            if os.name != "nt":
                raise
            pytest.skip("no Windows symlink privilege")
    elif kind == "hardlink":
        seal.hardlink_to(target)
    elif kind == "oversize":
        seal.write_bytes(b"x" * 65536)
    else:
        seal.mkdir()

    def unexpected_open(*args, **kwargs):
        pytest.fail("opened an odd seal")

    monkeypatch.setattr(dm, "windows", lambda: False)
    monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.HOME))
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", unexpected_open)
        patch.setattr(type(seal), "read_text", unexpected_open)
        assert dm.is_sealed(store)
        assert dm.read_seal(store) == ""
        with pytest.raises(dm.DatastoreRefused) as refused:
            dm.guard_store("I01", store)
    assert refused.value.reason == "sealed_source"
    assert "no cutover id" in refused.value.detail


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor flags")
def test_seal_replaced_before_open_is_not_read(tmp_path, monkeypatch):
    store = tmp_path / "inventory.db"
    seal = dm.seal_path(store)
    seal.write_bytes(b"cutover")
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"unrelated")
    original_open = os.open

    def swap(path, flags):
        assert flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK
        replacement.replace(path)
        return original_open(path, flags)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", swap)
        assert dm.read_seal(store) == ""
    assert not replacement.exists()
    assert dm.is_sealed(store)
