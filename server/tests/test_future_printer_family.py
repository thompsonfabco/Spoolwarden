"""Unknown printer families must survive storage without becoming Bambu printers."""
import json

from filament_kit.bridge import registry, family


def test_future_family_roundtrip():
    printer = registry.Printer(serial="future", family="future", host="example", port=1234)
    restored = registry._from_xml(registry._to_xml({"future": printer}), "test")
    assert restored["future"].family == "future"
    assert restored["future"].port == 1234
    assert json.loads(registry._to_json(restored)) == {}


def test_unknown_provider_is_disabled():
    assert family.Printers(bambu=object()).provider_for("future") is None
