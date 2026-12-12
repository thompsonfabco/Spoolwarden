"""RTA-X0179 / RTA-X0288: what the intake history takes as a temperature range or a line is what the rest of the Hub
reads: an en dash between the two temperatures is a range, and a line with an `@` is refused as an add refuses it."""
import json

import pytest

from spoolwarden import intake_history
from spoolwarden.profiles.values import _nozzle_range


@pytest.mark.parametrize("text", ["200-230", "200–230", "200 – 230", "200—230"])
def test_a_nozzle_range_with_any_dash_is_read(text):
    assert _nozzle_range({"extra": {"nozzle_range": json.dumps(text)}}) == (200, 230)


def test_a_range_the_history_accepts_is_one_the_hub_reads():
    kept = intake_history._check_values({"nozzle_range": "200–230"})
    assert _nozzle_range({"extra": {"nozzle_range": json.dumps(kept["nozzle_range"])}}) == (200, 230)


def test_a_line_with_an_at_sign_is_refused_by_the_history():
    with pytest.raises(intake_history.HistoryError) as refused:
        intake_history._check_values({"line": "PLA Basic @BBL H2D"})
    assert refused.value.status == 400 and "@" in str(refused.value)


def test_a_line_without_an_at_sign_is_kept():
    assert intake_history._check_values({"line": " PLA Basic "}) == {"line": "PLA Basic"}
