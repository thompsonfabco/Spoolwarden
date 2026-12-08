"""Unknown printer families must survive storage without becoming Bambu printers."""
import json

from spoolwarden.bridge import registry, family


def test_future_family_roundtrip():
    printer = registry.Printer(serial="future", family="future", host="example", port=1234)
    restored = registry._from_xml(registry._to_xml({"future": printer}), "test")
    assert restored["future"].family == "future"
    assert restored["future"].port == 1234
    assert json.loads(registry._to_json(restored)) == {}


def test_unknown_provider_is_disabled():
    assert family.Printers(bambu=object()).provider_for("future") is None


def test_provider_slot_snapshot():
    from spoolwarden.bridge.provider_status import normalize

    report = {"slots": [{"label": "External", "present": True, "material": "PLA", "native": "private"},
                        {"label": "Rear", "present": False, "material": "stale"}]}
    assert normalize(report)["slots"] == [
        {"label": "External", "present": True, "material": "PLA"},
        {"label": "Rear", "present": False, "material": None}]
    assert "slots" not in normalize(report, brief=True)
    for invalid in ([{}], [{"label": "X", "present": 1}], [{"label": "X"}] * 2,
                    [{"label": str(n)} for n in range(65)]):
        assert normalize({"slots": invalid, "job": "part"})["slots"] == []
