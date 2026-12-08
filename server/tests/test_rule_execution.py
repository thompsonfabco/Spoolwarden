"""The rule executor cannot bypass its caller, resource or audit gates."""
from types import SimpleNamespace

import pytest

from spoolwarden import rule_execution as execution, rules


def test_explicit_execution_refuses_unacknowledged_claim(monkeypatch):
    monkeypatch.setattr(execution.demo, "is_on", lambda: False)
    seen = []
    action = execution.ActionExecutor("extra.notify", lambda intent, caller: True,
                                      lambda intent: seen.append("executed"),
                                      lambda intent, status, caller: False)
    registry = execution.ContributionRegistry()
    registry.register(action.key, action)
    registry.seal()
    monkeypatch.setattr(execution, "configured_registry", lambda cfg: registry)
    intent = rules.Intent("test", action.key, (), 1)

    def run(**callbacks):
        assert callbacks["authorize"](intent)
        callbacks["audit"](intent, "claimed")
        callbacks["execute"](intent)

    with pytest.raises(ValueError, match="durably acknowledged"):
        execution.execute_one(SimpleNamespace(execute_one=run), {}, {"type": "user"},
                              permission=lambda *args: True)
    assert seen == []


def test_execution_requires_both_permission_and_resource_authorization(monkeypatch):
    monkeypatch.setattr(execution.demo, "is_on", lambda: False)
    action = execution.ActionExecutor("extra.notify", lambda intent, caller: False,
                                      lambda intent: pytest.fail("executed"), lambda *args: True)
    registry = execution.ContributionRegistry()
    registry.register(action.key, action)
    registry.seal()
    monkeypatch.setattr(execution, "configured_registry", lambda cfg: registry)
    intent = rules.Intent("test", action.key, (), 1)
    journal = SimpleNamespace(execute_one=lambda **kw: kw["authorize"](intent))
    assert not execution.execute_one(journal, {}, {"type": "user"}, permission=lambda *args: True)
