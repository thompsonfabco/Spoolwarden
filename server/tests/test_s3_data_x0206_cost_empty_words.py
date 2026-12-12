"""X0206: the analytics cost panel shows its empty text whenever no print has a cost, also when spools do have prices
(no prints yet). The text must not claim that no prices are recorded; it says no print cost exists yet."""
import json
from pathlib import Path

import pytest

STRINGS = Path(__file__).resolve().parents[2] / "strings"  # the source string tables


@pytest.mark.parametrize("lang, wrong", [("en", "No spool prices are recorded"), ("de", "Noch keine Spulenpreise erfasst"),
                                         ("ru", "Цены катушек ещё не указаны")])
def test_the_empty_cost_text_does_not_blame_missing_prices(lang, wrong):
    text = json.loads((STRINGS / f"{lang}.json").read_text(encoding="utf-8"))["analytics_cost_empty"]
    assert wrong not in text
