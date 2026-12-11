"""MR-AT-X0048 / RTA-X0048: two distinct spools in one CPU batch stay two items.

Oracle (ACCEPTANCE.csv): two distinct spools in the same CPU batch give two results; an ambiguous label never silently
merges. Scope: the batch grouping in CPUHybridPipeline.predict (cpu_tier/pipeline.py:414-454), the real method and the
real CatalogMatcher. Per-photo recognition (predict_image: OCR/detector models) is replaced by fixed FilamentItems,
because the defect is in the grouping step after recognition; a model-backed run with photo fixtures is not part of
this reproduction (model-backed run: owner fixtures, not in this file)."""
from __future__ import annotations

from spoolwarden_vision.catalog.matcher import CatalogMatcher
from spoolwarden_vision.cpu_tier.pipeline import CPUHybridPipeline
from spoolwarden_vision.xml_io import FilamentItem


def _pipeline(per_photo):
    p = CPUHybridPipeline.__new__(CPUHybridPipeline)      # no model load: grouping only
    p.matcher = CatalogMatcher()
    p.predict_image = lambda img, photo_index=0: per_photo[photo_index]
    return p


def test_control_two_known_vendors_stay_separate():
    a = FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Red", color_family="Red", photos=[0])
    b = FilamentItem(vendor="Sunlu", material="PETG", line="PETG", color_name="Blue", color_family="Blue", photos=[1])
    assert len(_pipeline([a, b]).predict([b"0", b"1"]).items) == 2


def test_x0048_unknown_vendor_spool_is_merged_into_a_different_known_spool():
    # spool 1: label unreadable -> vendor Unknown, default material PLA, colour Red
    a = FilamentItem(vendor="Unknown", material="PLA", line="PLA", color_name="Red", color_family="Red", photos=[0])
    # spool 2: a different spool, known vendor, also PLA (most common material), colour Blue
    b = FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Blue", color_family="Blue", photos=[1])
    items = _pipeline([a, b]).predict([b"0", b"1"]).items
    assert len(items) == 2, (f"two distinct spools became {len(items)} item(s): "
                             f"{[(i.vendor, i.color_name, i.photos) for i in items]}")


def test_x0048_unknown_vendor_with_a_different_material_stays_separate():
    a = FilamentItem(vendor="Unknown", material="PETG", line="PETG", color_name="Red", color_family="Red", photos=[0])
    b = FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Red", color_family="Red", photos=[1])
    items = _pipeline([a, b]).predict([b"0", b"1"]).items
    assert [(i.vendor, i.material) for i in items] == [("Unknown", "PETG"), ("Bambu Lab", "PLA")]


def test_x0048_multi_angle_join_still_works_and_is_told():
    a = FilamentItem(vendor="Unknown", material="PLA", line="PLA", color_name="Blue", color_family="Blue", photos=[0])
    b = FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Blue", color_family="Blue", photos=[1])
    res = _pipeline([a, b]).predict([b"0", b"1"])
    assert len(res.items) == 1 and res.items[0].vendor == "Bambu Lab" and res.items[0].photos == [0, 1]
    assert any("read as one spool" in q for q in res.questions)


def test_x0048_two_unreadable_labels_never_join_silently():
    a = FilamentItem(vendor="Unknown", material="PLA", line="PLA", color_name="Blue", color_family="Blue", photos=[0])
    b = FilamentItem(vendor="Unknown", material="PLA", line="PLA", color_name="Blue", color_family="Blue", photos=[1])
    res = _pipeline([a, b]).predict([b"0", b"1"])
    joined = [q for q in res.questions if "read as one spool" in q]
    assert len(res.items) == 2 or joined == ["Photos 0, 1 were read as one spool (same colour and material, brand not "
                                             "read on every photo). If they are different spools, scan them separately."]


def test_x0048_a_three_photo_join_asks_once():
    shots = [FilamentItem(vendor=v, material="PLA", line=line, color_name="Blue", color_family="Blue", photos=[i])
             for i, (v, line) in enumerate([("Unknown", "PLA"), ("Bambu Lab", "PLA Basic"), ("Unknown", "PLA")])]
    res = _pipeline(shots).predict([b"0", b"1", b"2"])
    joined = [q for q in res.questions if "read as one spool" in q]
    assert len(res.items) == 1 and res.items[0].photos == [0, 1, 2]
    assert len(joined) == 1 and joined[0].startswith("Photos 0, 1, 2 ")


def test_control_two_identical_branded_photos_join_without_a_question():
    shots = [FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Blue", color_family="Blue",
                          photos=[i]) for i in range(2)]
    res = _pipeline(shots).predict([b"0", b"1"])
    assert len(res.items) == 1 and not [q for q in res.questions if "read as one spool" in q]
