"""Trusted operational rule executors with explicit authorization and audit acknowledgement.

The owning feature supplies the resource checks, action implementation and a
durable audit writer. The caller must supply its ordinary permission check.
This contract is not a scheduled dispatcher or an HTTP authorization bypass.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable

from . import demo, rules
from .core.registry import ContributionRegistry


@dataclass(frozen=True)
class ActionExecutor:
    key: str
    authorize: Callable[[rules.Intent, dict], bool]
    execute: Callable[[rules.Intent], None]
    audit: Callable[[rules.Intent, str, dict], bool]


def configured_registry(cfg, actions=None):
    from .core.plugins import enabled_trusted_plugins

    actions = rules.configured_registry(cfg) if actions is None else actions
    result = ContributionRegistry()
    for plugin in enabled_trusted_plugins(cfg):
        for spec in plugin.rule_executors:
            if (type(spec) is not ActionExecutor or not isinstance(spec.key, str)
                    or not spec.key.startswith(plugin.meta.name + ".")
                    or spec.key not in actions.keys()
                    or not all(callable(fn) for fn in (spec.authorize, spec.execute, spec.audit))):
                raise ValueError("invalid operational rule executor")
            result.register(spec.key, spec)
    result.seal()
    return result


def execute_one(journal, cfg, caller, *, permission):
    """Dispatch one intent only through a currently enabled, authorized executor.

    The feature's durable audit writer must affirm the claim before dispatch.
    A no-op audit sink or a missing executor cannot authorize an action.
    """
    if demo.is_on() or not isinstance(caller, dict) or not callable(permission):
        return False
    executors = configured_registry(cfg)

    def get(intent):
        return executors.get(intent.action) if intent.action in executors.keys() else None

    def authorize(intent):
        spec = get(intent)
        return (spec is not None and permission(caller, intent) is True
                and spec.authorize(intent, caller) is True)

    def audit(intent, status):
        spec = get(intent)
        if spec is None:
            if status == "denied":
                return
            raise ValueError("no rule executor audit writer")
        if spec.audit(intent, status, caller) is not True:
            raise ValueError("rule audit was not durably acknowledged")

    def execute(intent):
        from .plugins.print_management import control_gate

        # Recheck the request-level and resource authorization immediately
        # before invoking the feature, not only when claiming the journal.
        if demo.is_on() or not authorize(intent):
            raise ValueError("rule authorization changed before dispatch")
        with control_gate.forbid_printer_actuation():
            get(intent).execute(intent)

    if not executors.keys():
        return False
    return journal.execute_one(authorize=authorize, execute=execute, audit=audit)
