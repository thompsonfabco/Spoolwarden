"""RTA-X0323: the Devices page and the apps agree on whether a Tag Reader is out of date.

The Devices rows (and the status check that counts them) compared a reader's build with the firmware the Hub offers
readers over the air, or, with none on offer, with the image bundled for flashing over USB. The apps' list
(`reader_tokens.readers`) compares with the over-the-air offer only. With a bundled image and no offer the page said
"Out of date. Hold the knob for 4 seconds to update", an update the reader cannot get, while the apps said current.
Now both use the over-the-air offer only."""
from __future__ import annotations

import pytest

from spoolwarden import reader_flash, reader_tokens
from spoolwarden.setup_console import device_tab


@pytest.fixture
def bundled(monkeypatch, tmp_path):
    """A USB flash image of build 9 is bundled; the test sets the over-the-air offer."""
    monkeypatch.setattr(reader_flash, "bundled_image", lambda: (tmp_path / "reader.bin", "9"))
    return monkeypatch


def test_a_bundled_image_with_no_offer_does_not_make_a_reader_out_of_date(bundled):
    bundled.setattr(reader_tokens, "offered_build", lambda: None)
    row = device_tab._judge("reader", 5)
    assert row["out_of_date"] is False and "advice" not in row and "newest" not in row


def test_the_over_the_air_offer_still_judges_a_reader(bundled):
    bundled.setattr(reader_tokens, "offered_build", lambda: 7)
    row = device_tab._judge("reader", 5)
    assert row["out_of_date"] is True and row["newest"] == "7" and "4 seconds" in row["advice"]
    assert device_tab._judge("reader", 7)["out_of_date"] is False
