"""RTA-X0222: the sentence every way of switching a feature prints when it took others with it names the features by
their plain names, with the key the commands take beside each (`features on <key>`), not by the keys alone."""
from __future__ import annotations

from spoolwarden import modules

NOTE_TITLE = modules.MODULES["orders"].title  # the plain name of the feature switched on
NEED_TITLE = modules.MODULES["ai_intake"].title  # the plain name of the feature it needs


def test_turning_on_names_the_features():
    on, notes = modules.toggle(frozenset({"server", "local_intake"}), "orders")
    assert "ai_intake" in on
    assert notes == [f"Turned on {NOTE_TITLE} (orders); it needs {NEED_TITLE} (ai_intake), now on too."]


def test_turning_off_names_the_features():
    on, notes = modules.toggle(frozenset({"server", "ai_intake", "orders"}), "ai_intake")
    assert "orders" not in on
    assert notes == [f"Turned off {NEED_TITLE} (ai_intake); that also turns off: {NOTE_TITLE} (orders)."]


def test_titles_are_not_the_keys():
    assert NOTE_TITLE != "orders" and NEED_TITLE != "ai_intake"
