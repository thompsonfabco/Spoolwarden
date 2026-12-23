"""A saved order history that cannot be read is kept as it is: an import is refused and the display stays up."""
from __future__ import annotations

import json

import pytest

from spoolwarden import orders_import

NEW = json.dumps([{"order_id": "B1", "weight_g": "1000", "qty": "1"}])  # a valid order to import


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    return tmp_path


@pytest.mark.parametrize("content", [b'[{"id": "a"}', b"\xff\xfe\x00", b'"text"', b'{"orders": 3}', b'[{"id": "a"}, 7]',
                                     b"", b"[" * 100000])
@pytest.mark.parametrize("replace", [False, True])
def test_a_damaged_file_refuses_the_import_and_stays_as_it_is(state_env, content, replace):
    path = orders_import.orders_path()
    path.write_bytes(content)
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json", replace=replace)
    assert err.value.code == "orders_unreadable" and err.value.status == 409
    assert str(path) in str(err.value) and "Repair it, or move it elsewhere" in str(err.value)
    assert path.read_bytes() == content
    assert orders_import.load_orders() == []
    assert orders_import.summarize_orders()["count"] == 0


def test_a_folder_in_the_files_place_refuses_the_import(state_env):
    orders_import.orders_path().mkdir()
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json")
    assert err.value.code == "orders_unreadable"


@pytest.mark.parametrize("content", ['[{"id": "old"}]', '{"orders": [{"id": "old"}]}'])
def test_a_readable_file_is_added_to(state_env, content):
    orders_import.orders_path().write_text(content, encoding="utf-8")
    assert orders_import.import_orders(NEW, fmt="json")["total"] == 2
