"""Regression coverage for trusted importer, usage and alert contributions."""
from types import SimpleNamespace

import pytest

from spoolwarden import alerts, analytics, orders_import


def test_order_parser_uses_common_normalization():
    parsers = orders_import.build_parser_registry((
        ("vendor", lambda raw: [{"seller": raw, "weight_g": 1000, "qty": 2}]),
    ))
    rows = orders_import.parse_orders("Example", "vendor", parsers=parsers)
    assert rows[0]["seller"] == "Example"
    assert rows[0]["weight_g"] == 1000


def test_parser_cannot_replace_builtin():
    with pytest.raises(ValueError):
        orders_import.build_parser_registry((("csv", lambda raw: []),))


def test_parser_output_is_checked():
    parsers = orders_import.build_parser_registry((("bad", lambda raw: ["not an object"]),))
    with pytest.raises(orders_import.OrderImportError):
        orders_import.parse_orders("sample", "bad", parsers=parsers)


def test_usage_reader_for_extra_family(monkeypatch, tmp_path):
    monkeypatch.setattr(analytics.registry, "load", lambda: {"p": SimpleNamespace(family="extra")})
    monkeypatch.setattr(analytics.registry, "display_name", lambda p: "Extra printer")
    monkeypatch.setattr(analytics.config, "paths", lambda: SimpleNamespace(state=tmp_path))
    entry = {"grams": 10}
    readers = analytics.build_usage_registry((("extra", lambda pid, days: [entry]),))
    assert analytics._collect_entries(1, None, readers=readers) == [("p", "Extra printer", entry)]


def test_alert_predicate_does_not_enable_disabled_alert():
    predicates = alerts.build_predicate_registry((("print.finished", lambda event, settings: True),))
    settings = alerts.defaults()
    assert not alerts.is_alert({"kind": "print.finished"}, settings, predicates=predicates)
    settings["types"]["finished"] = True
    assert alerts.is_alert({"kind": "print.finished"}, settings, predicates=predicates)
