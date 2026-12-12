"""RTA-X0338: an explicit 0 g net or tare in the XML is kept, not turned into the 1000 g / 200 g default.

`net-grams="0"` (an empty spool, or no tare) read back as 1000 and 200 because the parse used `or default`; only a
missing or unreadable value takes the default."""
from __future__ import annotations

import xml.etree.ElementTree as ET

from spoolwarden_vision.xml_io import FilamentItem


def _item(specs: str) -> FilamentItem:
    return FilamentItem.from_element(ET.fromstring(f"<item><vendor>Acme</vendor>{specs}</item>"))


def test_x0338_an_explicit_zero_net_and_tare_are_kept():
    it = _item("<specs net-grams='0' tare-grams='0'/>")
    assert it.net_grams == 0 and it.tare_grams == 0
    sent = it.to_intake_item()
    assert sent["net"] == 0 and sent["tare"] == 0


def test_x0338_a_zero_survives_a_write_and_read_back():
    it = _item("<specs net-grams='0' tare-grams='0'/>")
    again = FilamentItem.from_element(it.to_element())
    assert again.net_grams == 0 and again.tare_grams == 0


def test_x0338_a_missing_or_unreadable_value_still_takes_the_default():
    assert (_item("<specs/>").net_grams, _item("<specs/>").tare_grams) == (1000, 200)
    it = _item("<specs net-grams='' tare-grams='heavy'/>")
    assert (it.net_grams, it.tare_grams) == (1000, 200)
    it = _item("<specs net-grams='750' tare-grams='180'/>")
    assert (it.net_grams, it.tare_grams) == (750, 180)
