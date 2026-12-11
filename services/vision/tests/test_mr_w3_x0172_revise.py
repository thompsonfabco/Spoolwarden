"""RTA-X0172: a revise note that names another filament drops the old Spoolman filament id, and null numbers in the
previous item do not fail the revise.

revise() copied `existing_filament_id` from the previous item whatever the note changed, so "brand is Bambu Lab" on a
Polymaker item still pointed at the Polymaker filament in Spoolman (the Hub would add the spool to the wrong filament);
and `int(previous.get("net", 1000))` raised on `"net": null`, a 500 for the caller."""
from __future__ import annotations

from spoolwarden_vision.service.daemon import FilamentRecognizer

PREVIOUS = {"vendor": "Polymaker", "material": "PLA", "line": "PolyTerra PLA", "color_name": "Charcoal Black",
            "color_family": "Black", "net": 1000, "tare": 140, "density": 1.24, "count": 1,
            "existing_filament_id": 17}  # an item the first read matched to Spoolman filament 17


def _rec(tmp_path):
    return FilamentRecognizer(default_tier="cpu", state_dir=tmp_path)


def test_a_note_naming_another_brand_drops_the_old_filament_id(tmp_path):
    out = _rec(tmp_path).revise(dict(PREVIOUS), "brand is Bambu Lab")
    item = out.items[0]
    assert item.vendor == "Bambu Lab"
    assert item.existing_filament_id is None


def test_a_note_that_keeps_the_filament_keeps_its_id(tmp_path):
    out = _rec(tmp_path).revise(dict(PREVIOUS), "bare spool")
    assert out.items[0].existing_filament_id == 17


def test_the_new_filament_is_matched_again_when_spoolman_is_given(tmp_path):
    rec = _rec(tmp_path)
    first = rec.revise(dict(PREVIOUS), "brand is Bambu Lab").items[0]
    spoolman = [{"id": 99, "name": first.name, "vendor": {"name": "Bambu Lab"}}]
    out = rec.revise(dict(PREVIOUS), "brand is Bambu Lab", spoolman_filaments=spoolman)
    assert out.items[0].existing_filament_id == 99


def test_null_numbers_in_the_previous_item_do_not_fail(tmp_path):
    prev = dict(PREVIOUS, net=None, tare=None, density=None, count=None)
    item = _rec(tmp_path).revise(prev, "").items[0]
    assert (item.net_grams, item.count) == (1000, 1)
