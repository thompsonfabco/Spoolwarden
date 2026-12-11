"""RTA-X0173: the catalog matcher does not snap an unmatched line to the vendor's first product.

match_product_line returned the vendor's first product of that material when no line scored 72, so an item whose line
the catalog does not know took that product's line, colour list and bed/nozzle temperatures: a measured colour could
be renamed to one of that product's colours, and the bed temperature became the other product's."""
from __future__ import annotations

from spoolwarden_vision.catalog.matcher import CatalogMatcher
from spoolwarden_vision.xml_io import FilamentItem


def test_an_unknown_line_matches_no_product():
    m = CatalogMatcher()
    assert m.match_product_line("Bambu Lab", "PolyTerra PLA", "PLA") is None


def test_a_known_line_still_matches():
    m = CatalogMatcher()
    prod = m.match_product_line("Bambu Lab", "PLA Basic", "PLA")
    assert prod is not None and prod.line == "PLA Basic"


def test_enrich_keeps_the_items_own_line_colour_and_bed_range():
    m = CatalogMatcher()
    item = FilamentItem(vendor="Bambu Lab", material="PLA", line="PolyTerra PLA", color_name="unknown",
                        color_family="Blue", color_hex="1E5AC8", color_hex_source="estimate", bed_range="55-65")
    m.enrich_item(item)
    assert item.line == "PolyTerra PLA"
    assert item.color_hex == "1E5AC8"          # the measured colour stays
    assert item.bed_range == "55-65" and item.bed == 60
