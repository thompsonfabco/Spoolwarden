import json
import sqlite3
from contextlib import closing

import pytest

from spoolwarden import inventory_meta as meta


def _file(tmp_path):
    path = tmp_path / "inventory-meta.db"
    meta.create(path)
    return path


def test_create_writes_the_kit_fields_and_refuses_to_overwrite(tmp_path):
    path = _file(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["inventory-meta.db"]
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("PRAGMA user_version").fetchone() == (meta.USER_VERSION,)
        assert raw.execute("SELECT value FROM meta WHERE key='format'").fetchone() == ("spoolwarden-meta-v1",)
    with closing(meta.open_meta(path)) as db:
        spool = {f["key"]: f["field_type"] for f in meta.list_fields(db, "spool")}
        assert spool == {"nfc_id": "text", "prev_location": "text", "prev_since": "text", "box_humidity": "float",
                         "humidity_checked": "datetime"}
        assert [f["key"] for f in meta.list_fields(db, "filament")] == ["bed_range", "line", "nozzle_range"]
        assert meta.list_fields(db, "vendor") == []
        assert set(meta.list_fields(db, "spool")[0]) >= {"key", "name", "order", "unit", "field_type",
                                                          "default_value", "choices", "multi_choice"}
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        meta.create(path)
    assert path.read_bytes() == before


def test_open_meta_refuses_foreign_files(tmp_path):
    foreign = tmp_path / "other.db"
    with closing(sqlite3.connect(foreign)) as raw:
        raw.execute("CREATE TABLE vendor(id INTEGER PRIMARY KEY, payload TEXT)")
        raw.commit()
    with pytest.raises(ValueError):
        meta.open_meta(foreign)
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not sqlite at all" * 100)
    with pytest.raises(ValueError):
        meta.open_meta(garbage)
    wrong = _file(tmp_path)
    with closing(sqlite3.connect(wrong)) as raw:
        raw.execute("UPDATE meta SET value='other' WHERE key='format'")
        raw.commit()
    with pytest.raises(ValueError):
        meta.open_meta(wrong)
    with closing(sqlite3.connect(tmp_path / "newer.db")) as raw:
        raw.execute("PRAGMA user_version=2")
        raw.execute("CREATE TABLE meta(x)")
    with pytest.raises(ValueError):
        meta.open_meta(tmp_path / "newer.db")


def test_read_only_connection_cannot_write(tmp_path):
    path = _file(tmp_path)
    with closing(meta.open_meta(path)) as db, pytest.raises(sqlite3.OperationalError):
        meta.set_currency(db, "USD")


def test_import_fields_merges_names_keeps_kit_types_and_reports_conflicts(tmp_path):
    path = _file(tmp_path)
    source = [
        {"entity_type": "spool", "key": "nfc_id", "name": "Tag", "field_type": "text", "order": 3, "unit": None},
        {"entity_type": "spool", "key": "box_humidity", "name": "Humidity", "field_type": "text", "order": 1},
        {"entity_type": "filament", "key": "batch", "name": "Batch", "field_type": "choice", "order": 2,
         "choices": ["a", "b"], "multi_choice": True, "default_value": "\"a\""},
    ]
    with closing(meta.open_meta(path, write=True)) as db:
        result = meta.import_fields(db, source)
        assert result.added == ("filament.batch",)
        assert result.merged == ("spool.nfc_id", "spool.box_humidity")
        assert result.conflicts == (meta.FieldConflict("spool.box_humidity", "float", "text"),)
        spool = {f["key"]: f for f in meta.list_fields(db, "spool")}
        assert (spool["nfc_id"]["name"], spool["nfc_id"]["order"]) == ("Tag", 3)
        assert (spool["box_humidity"]["name"], spool["box_humidity"]["field_type"]) == ("Humidity", "float")
        batch, = [f for f in meta.list_fields(db, "filament") if f["key"] == "batch"]
        assert (batch["choices"], batch["multi_choice"], batch["default_value"]) == (["a", "b"], True, '"a"')
        assert [f["key"] for f in meta.list_fields(db, "spool")] == [
            "humidity_checked", "prev_location", "prev_since", "box_humidity", "nfc_id"]    # by order, then key
        again = meta.import_fields(db, source)          # a retry absorbs the same definitions again
        assert again.added == () and set(again.merged) == {"spool.nfc_id", "spool.box_humidity", "filament.batch"}


@pytest.mark.parametrize("bad", [
    {"entity_type": "printer", "key": "x", "field_type": "text"},
    {"entity_type": "spool", "key": "Bad Key", "field_type": "text"},
    {"entity_type": "spool", "key": "x", "field_type": "blob"},
    {"entity_type": "spool", "key": "x"},
    {"entity_type": "spool", "key": "x", "field_type": "text", "choices": "a"},
])
def test_import_fields_rejects_malformed_definitions_without_a_partial_merge(tmp_path, bad):
    path = _file(tmp_path)
    with closing(meta.open_meta(path, write=True)) as db:
        with pytest.raises(ValueError):
            meta.import_fields(db, [{"entity_type": "spool", "key": "fine", "field_type": "text"}, bad])
        assert "fine" not in [f["key"] for f in meta.list_fields(db, "spool")]


def test_set_field_creates_renames_and_reorders_but_never_changes_type(tmp_path):
    path = _file(tmp_path)
    with closing(meta.open_meta(path, write=True)) as db:
        made = meta.set_field(db, "spool", "colour_note", {"field_type": "text", "name": "Colour note", "order": 5})
        assert (made["key"], made["name"], made["order"]) == ("colour_note", "Colour note", 5)
        assert meta.set_field(db, "spool", "colour_note", {"name": "Note"})["order"] == 5      # untouched parts stay
        assert meta.set_field(db, "spool", "colour_note", {"order": 1, "field_type": "text"})["name"] == "Note"
        with pytest.raises(ValueError):
            meta.set_field(db, "spool", "colour_note", {"field_type": "float"})
        with pytest.raises(ValueError):
            meta.set_field(db, "spool", "brand_new", {"name": "no type"})
        with pytest.raises(ValueError):
            meta.set_field(db, "box", "x", {"field_type": "text"})
        assert meta.set_field(db, "spool", "nfc_id", {"name": "Tag"})["field_type"] == "text"


def test_settings_currency_default_set_and_import(tmp_path):
    path = _file(tmp_path)
    with closing(meta.open_meta(path, write=True)) as db:
        assert meta.get_setting(db, "currency") == {"value": '"EUR"', "is_set": False, "type": "string"}
        assert meta.get_setting(db, "round_prices") is None
        assert meta.set_currency(db, "USD") == {"value": '"USD"', "is_set": True, "type": "string"}
        for bad in ("usd", "US", "USDX", 5, None):
            with pytest.raises(ValueError):
                meta.set_currency(db, bad)
        result = meta.import_settings(db, {"currency": '"GBP"', "locations_spoolorders": '{"Shelf": [3, 1]}',
                                           "round_prices": "true", "currency_bad": '"x"'})
        assert result == meta.SettingsResult(("currency", "locations_spoolorders"), ("round_prices", "currency_bad"))
        assert json.loads(meta.get_setting(db, "currency")["value"]) == "GBP"
        order = meta.get_setting(db, "locations_spoolorders")
        assert (json.loads(order["value"]), order["type"]) == ({"Shelf": [3, 1]}, "object")
        bad = meta.import_settings(db, {"currency": '"gbp"', "locations_spoolorders": "[1]"})
        assert (bad.imported, bad.skipped) == ((), ("currency", "locations_spoolorders"))
