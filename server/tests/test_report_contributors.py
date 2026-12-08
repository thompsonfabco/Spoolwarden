"""Report contribution ordering and duplicate rejection."""
import pytest
from spoolwarden import report


def test_report_registry_rejects_duplicate():
    with pytest.raises(ValueError):
        report.build_report_registry((("Versions", lambda cfg, journal: []),))


def test_report_registry_accepts_extra():
    registry = report.build_report_registry((("Extra", lambda cfg, journal: ["value"]),))
    assert registry.is_sealed
    assert registry.keys()[-1] == "Extra"
    assert registry.get("Extra")({}, None) == ["value"]
