"""RTA-X0015: the Playground reads FilamentRecognizer.predict() as the tuple it returns.

predict() answers (result, escalated, fallback_reason). The Playground read `.latency_ms` on the tuple, the
AttributeError was caught into an error entry, so every prediction showed an error. The recognizer here is a stand-in
with the real return shape; the result is the real IntakeReadResult."""
from __future__ import annotations

from spoolwarden_vision.service import playground_ui
from spoolwarden_vision.xml_io import FilamentItem, IntakeReadResult


class _Recognizer:
    def __init__(self, reason=None, escalated=False):
        self.reason, self.escalated, self.tiers = reason, escalated, []

    def predict(self, images, tier=None, **kw):
        self.tiers.append(tier)
        item = FilamentItem(vendor="Bambu Lab", material="PLA", line="PLA Basic", color_name="Red", color_family="Red")
        return IntakeReadResult(items=[item], latency_ms=12.34), self.escalated, self.reason


def test_a_prediction_is_shown_not_an_error():
    out = playground_ui.evaluate_tiers(_Recognizer(), b"jpg", "cpu")
    assert list(out) == ["CPU Mode"]
    entry = out["CPU Mode"]
    assert "error" not in entry, entry.get("error")
    assert entry["latency_ms"] == 12.3
    assert entry["dict"]["items"][0]["vendor"] == "Bambu Lab" and "<intake-read" in entry["xml"]


def test_both_runs_the_two_tiers_and_shows_the_fallback_reason():
    rec = _Recognizer(reason="GPU unavailable for escalation", escalated=False)
    out = playground_ui.evaluate_tiers(rec, b"jpg", "both")
    assert rec.tiers == ["cpu", "gpu"] and len(out) == 2
    for entry in out.values():
        assert "error" not in entry and entry["fallback_reason"] == "GPU unavailable for escalation"


def test_the_page_shows_the_fallback_reason():
    assert "data.fallback_reason" in playground_ui.PLAYGROUND_HTML


def test_a_failing_tier_is_still_an_error_entry():
    class Boom(_Recognizer):
        def predict(self, images, tier=None, **kw):
            raise RuntimeError("no model")
    assert "no model" in playground_ui.evaluate_tiers(Boom(), b"jpg", "cpu")["CPU Mode"]["error"]
