"""RTA-X0303: the Tag Reader's "Default printer" takes every printer id the Hub gives out.

A printer's id reaches 48 characters plus a "-2", "-3" ... suffix (`bridge/registry.py` `slug`), and the reader's
firmware holds 64 (`reader/lib/reader_core/src/reader_api.h` MAX_ID), but the setting refused anything over 32, so a
long printer could not be the reader's default. The limit is now the firmware's: 64."""
from __future__ import annotations

import pytest

from spoolwarden import reader_config
from spoolwarden.bridge import registry

TID = "r1"  # a reader id in the token store's id form


def test_the_longest_printer_id_the_hub_makes_is_saved(tmp_path):
    p = tmp_path / "reader-config.xml"
    base = registry.slug("x" * 80, set())
    pid = registry.slug("x" * 80, {base, *(f"{base}-{n}" for n in range(2, 10))})
    assert len(pid) > 32
    reader_config.update(TID, {"default_printer": pid}, path=p)
    assert reader_config.effective(TID, path=p)["default_printer"] == pid


def test_the_limit_is_what_the_reader_holds(tmp_path):
    p = tmp_path / "reader-config.xml"
    spec = {s["id"]: s for s in reader_config.specs()}["default_printer"]
    assert spec["max_len"] == 64
    reader_config.update(TID, {"default_printer": "p" * 64}, path=p)
    with pytest.raises(reader_config.ReaderConfigError):
        reader_config.update(TID, {"default_printer": "p" * 65}, path=p)
    assert reader_config.effective(TID, path=p)["default_printer"] == "p" * 64
