"""Cross-framework security and compatibility regressions."""
import pytest

from spoolwarden import alerts
from spoolwarden.bridge import registry
from spoolwarden.core.registry import ContributionRegistry


def test_security_alert_cannot_be_suppressed_by_injected_predicate():
    predicates = ContributionRegistry()
    predicates.register("auth.setup_code_used", lambda event, settings: False)
    predicates.seal()
    assert alerts.is_alert({"kind": "auth.setup_code_used"}, alerts.defaults(), predicates=predicates)


def test_bambu_announcement_cannot_retarget_contributed_printer(monkeypatch):
    printer = registry.Printer("P1", family="extra", host="old", configured=True)
    monkeypatch.setattr(registry, "_read", lambda: {"P1": printer})
    from contextlib import nullcontext
    monkeypatch.setattr(registry, "_locked", nullcontext)
    monkeypatch.setattr(registry, "_write", lambda rows: pytest.fail("must not write"))
    assert registry.detected("P1", "new") is printer
    assert printer.host == "old" and printer.ip != "new"
    with pytest.raises(registry.AlreadyConfigured):
        registry.set_code("P1", "code", replace=True)
    assert not registry.set_address("P1", "new")
    assert not registry.set_api_key("P1", "key")
