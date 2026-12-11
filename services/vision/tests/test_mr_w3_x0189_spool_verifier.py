"""RTA-X0189: four defects of the harvester's label verifier (data_engine/spool_verifier.py).

1. LABEL_SPEC_RE had `600\\s*g\\s*400\\s*g` (a missing `|`): "600 g" or "400 g" alone was no spec token.
2. The RFID-badge check kept ASCII letters only, so a label of "RFID" plus Chinese spec text counted as a badge.
3. "jayo" was an alias of SUNLU, but JAYO is its own vendor: a JAYO label read as SUNLU and was refused for JAYO.
4. "carbon" and "walnut" in NON_FILAMENT_TITLE_RE refused carbon-fibre and walnut-wood filaments."""
from __future__ import annotations

from spoolwarden_vision.data_engine import spool_verifier as sv


def test_600_g_and_400_g_are_spec_tokens_each():
    assert sv.LABEL_SPEC_RE.search("Net weight 600 g")
    assert sv.LABEL_SPEC_RE.search("400g")


def test_rfid_with_chinese_spec_text_is_not_a_badge():
    from spoolwarden_vision.data_engine.spool_verifier import is_rfid_badge_only

    assert is_rfid_badge_only("RFID NEW")
    assert not is_rfid_badge_only("RFID 净重")


def test_jayo_is_its_own_brand():
    from spoolwarden_vision.data_engine.spool_verifier import brands_in

    assert brands_in("JAYO PLA 1.75mm") == ["JAYO"]
    assert brands_in("SUNLU PLA+") == ["SUNLU"]


def test_carbon_fibre_and_walnut_wood_filaments_are_filament_titles():
    assert sv.is_valid_filament_product_title("PLA-CF Carbon Fiber Filament 1kg")
    assert sv.is_valid_filament_product_title("Walnut Wood PLA Filament")
    assert not sv.is_valid_filament_product_title("Walnut bamboo board")       # still no filament
    assert not sv.is_valid_filament_product_title("Carbon fiber build plate")  # hardware stays out
