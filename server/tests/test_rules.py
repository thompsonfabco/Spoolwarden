"""Operational rule planning must remain bounded and side-effect free."""
import pytest
from spoolwarden import rules


def registry():
    return rules.build_registry((rules.ActionSpec("print.notify", ("channel",)),))


def rule(*conditions, enabled=True, trigger="print.failed"):
    return rules.Rule("failure", trigger, conditions, "print.notify", (("channel", "ops"),), enabled)


def test_numeric_condition_and_idempotency():
    event = {"id": 9, "kind": "print.failed", "data": {"percent": "75"}}
    r = rule(rules.Condition("data.percent", "ge", 50))
    assert rules.matching((r,), registry(), event) == (
        rules.Intent("failure", "print.notify", (("channel", "ops"),), 9),)


def test_missing_does_not_match_not_equal():
    event = {"id": 9, "kind": "print.failed", "data": {}}
    r = rule(rules.Condition("data.reason", "ne", "cancelled"))
    assert rules.matching((r,), registry(), event) == ()


def test_disabled_and_unstored_events():
    event = {"id": 9, "kind": "print.failed"}
    assert rules.matching((rule(enabled=False),), registry(), event) == ()
    assert rules.matching((rule(),), registry(), {**event, "id": 0}) == ()


def test_security_trigger_refused():
    with pytest.raises(ValueError):
        rules.compile_rules((rule(trigger="auth.login"),), registry())


def test_unknown_field_refused():
    with pytest.raises(ValueError):
        rules.compile_rules((rule(rules.Condition("data.unknown", "eq", 1)),), registry())
