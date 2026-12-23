"""A saved order history that cannot be read is kept as it is: an import is refused and the display stays up."""
from __future__ import annotations

import errno
import json
import os
import re
from pathlib import Path

import pytest

from spoolwarden import orders_import

NEW = json.dumps([{"order_id": "B1", "weight_g": "1000", "qty": "1"}])  # a valid order to import


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    return tmp_path


@pytest.mark.parametrize("content", [b'[{"id": "a"}', b"\xff\xfe\x00", b'"text"', b'{"orders": 3}', b'[{"id": "a"}, 7]',
                                     b"", b"[" * 100000])
def test_a_damaged_file_refuses_the_import_and_stays_as_it_is(state_env, content):
    path = orders_import.orders_path()
    path.write_bytes(content)
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json")
    assert err.value.code == "orders_unreadable" and err.value.status == 409
    assert str(path) in str(err.value) and "Repair it, or move it elsewhere" in str(err.value)
    assert path.read_bytes() == content
    assert orders_import.orders_damaged() is True


def test_one_odd_entry_still_shows_the_good_orders(state_env):
    orders_import.orders_path().write_text('[{"id": "a"}, null, {"id": "b"}]', encoding="utf-8")
    assert [o["id"] for o in orders_import.load_orders()] == ["a", "b"]
    assert orders_import.orders_damaged() is True and orders_import.summarize_orders()["count"] == 2


@pytest.mark.parametrize("content", [b'[{"id": "a"}', b'[{"id": "a"}, 7]'])
def test_replace_keeps_the_damaged_file_under_another_name(state_env, content):
    path = orders_import.orders_path()
    path.write_bytes(content)
    out = orders_import.import_orders(NEW, fmt="json", replace=True)
    kept = Path(out["kept_as"])  # where the old content is now
    assert kept.parent == path.parent and kept != path and kept.read_bytes() == content
    assert out["total"] == 1 and orders_import.orders_damaged() is False


def test_replace_of_a_readable_file_keeps_no_other_copy(state_env):
    orders_import.orders_path().write_text('[{"id": "old"}]', encoding="utf-8")
    out = orders_import.import_orders(NEW, fmt="json", replace=True)
    assert out["kept_as"] is None and out["total"] == 1


@pytest.mark.skipif(os.name == "nt" or getattr(os, "getuid", lambda: 0)() == 0, reason="folder modes (not for root)")
@pytest.mark.parametrize("replace", [False, True])
def test_a_folder_that_cannot_be_searched_refuses_by_name(state_env, replace):
    path = orders_import.orders_path()
    path.write_text("[]", encoding="utf-8")
    path.parent.chmod(0)
    try:
        with pytest.raises(orders_import.OrderImportError) as err:
            orders_import.import_orders(NEW, fmt="json", replace=replace)
        assert err.value.code == "orders_unreadable" and orders_import.orders_damaged() is True
    finally:
        path.parent.chmod(0o700)


def test_a_folder_in_the_files_place_refuses_the_import(state_env):
    orders_import.orders_path().mkdir()
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json")
    assert err.value.code == "orders_unreadable"


@pytest.mark.parametrize("content", ['[{"id": "old"}]', '{"orders": [{"id": "old"}]}'])
def test_a_readable_file_is_added_to(state_env, content):
    orders_import.orders_path().write_text(content, encoding="utf-8")
    assert orders_import.import_orders(NEW, fmt="json")["total"] == 2


def test_replace_names_the_kept_copy_by_time_and_counter(state_env, monkeypatch):
    path = orders_import.orders_path()
    names = []
    for content in (b"first", b"second"):
        path.write_bytes(content)
        kept = Path(orders_import.import_orders(NEW, fmt="json", replace=True)["kept_as"])
        assert kept.read_bytes() == content
        names.append(kept.name)
    assert len(set(names)) == 2
    assert all(re.fullmatch(r"orders\.json\.damaged-\d{8}T\d{6}Z-\d+", name) for name in names)


@pytest.mark.parametrize("step", ["write", "reserve", "aside", "swap"])
def test_a_full_disk_at_any_step_of_a_replace_leaves_the_file_as_it_was(state_env, monkeypatch, step):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")
    full = OSError(errno.ENOSPC, "No space left on device")
    real_replace, real_open, moves = os.replace, os.open, []  # moves: the renames of the history so far

    def failing_replace(src, dst, *args, **kwargs):
        if str(path) in (str(src), str(dst)) and str(path.name) + ".new." not in str(src):
            moves.append(src)
            if len(moves) == (1 if step == "aside" else 2) and step in ("aside", "swap"):
                raise full
        return real_replace(src, dst, *args, **kwargs)

    def failing_open(name, flags, *args, **kwargs):
        if step == "reserve" and ".damaged-" in str(name):
            raise full
        return real_open(name, flags, *args, **kwargs)

    def failing_write(*args, **kwargs):
        raise full

    monkeypatch.setattr(os, "replace", failing_replace)
    monkeypatch.setattr(os, "open", failing_open)
    if step == "write":
        monkeypatch.setattr(orders_import.pairing, "_write_atomic", failing_write)
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json", replace=True)
    monkeypatch.undo()
    assert err.value.code == "orders_not_saved" and "No space left on device" in str(err.value)
    assert path.read_bytes() == b"damaged"
    assert [p.name for p in path.parent.iterdir() if p.name.startswith("orders.json")] == ["orders.json"]
