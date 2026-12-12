"""Regression tests for the orders importer number checks (maintenance release 0.8.2)."""
from __future__ import annotations

import json

import pytest

from spoolwarden import orders_import


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    return tmp_path


@pytest.mark.parametrize("field,value", [
    ("weight_kg", "nan"), ("weight_kg", "inf"), ("weight_g", "nan"), ("weight_g", "inf"), ("weight_g", "1e999"),
    ("price", "nan"), ("price", "inf"), ("price", "$inf"), ("weight_kg", "1e306"), ("weight_g", "1e13"), ("price", "1e13"), ("qty", "1e300"), ("qty", "1000001"), ("price", "$nan"), ("qty", "inf"), ("qty", "-inf"), ("qty", "nan"),
])
def test_x0266_non_finite_numbers_are_refused_as_an_invalid_row(state_env, field, value):
    row = {"order_id": "A1", "weight_g": "1000", "price": "10", "qty": "1", field: value}
    if field == "weight_kg":
        row.pop("weight_g")
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(json.dumps([row]), fmt="json")
    assert err.value.code == "invalid_row"
    assert not orders_import.orders_path().exists()


def test_x0266_json_nan_tokens_are_refused_and_nothing_is_stored(state_env):
    raw = '[{"order_id": "A2", "weight_g": NaN, "price": Infinity, "qty": 1}]'
    with pytest.raises(orders_import.OrderImportError):
        orders_import.import_orders(raw, fmt="json")
    assert not orders_import.orders_path().exists()


def test_x0266_a_stored_non_finite_price_does_not_poison_the_summary(state_env):
    summary = orders_import.summarize_orders([
        {"id": "a", "price": float("nan"), "currency": "USD", "qty": 1},
        {"id": "b", "price": float("inf"), "currency": "USD", "qty": 1},
        {"id": "c", "price": 5.0, "currency": "USD", "qty": 2},
    ])
    assert summary["by_currency"] == {"USD": 10.0}


def test_x0266_a_stored_total_that_overflows_is_left_out_of_the_summary(state_env):
    summary = orders_import.summarize_orders([
        {"id": "a", "price": 1e300, "currency": "USD", "qty": 10**300},
        {"id": "b", "price": 5.0, "currency": "USD", "qty": 2},
    ])
    assert summary["by_currency"] == {"USD": 10.0}


def test_d26_a_stored_quantity_beyond_float_range_is_left_out_of_the_summary(state_env):
    summary = orders_import.summarize_orders([
        {"id": "a", "price": 2.0, "currency": "USD", "qty": 10**400},  # stored by a release without the quantity cap
        {"id": "b", "price": 5.0, "currency": "USD", "qty": 2},
    ])
    assert summary["by_currency"] == {"USD": 10.0}
    assert summary["total_spools"] == 10**400 + 2
