"""Declarative operational rule planning, without implicit execution.

Declare ActionSpec records on trusted HubPlugin descriptors, then assemble an
ActionSpec registry with configured_registry(). Compile user-authored rules
against that registry and the event catalogue. Plan actions with matching()
and hand the resulting intents to the owning module's authorized executor.
Neither planning nor registry membership grants authority to mutate anything.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any, Callable

from . import event_kinds, rule_alerts
from .core.registry import ContributionRegistry

# Only bounded comparisons over declared event fields are supported.
_OPERATORS = frozenset(("eq", "ne", "lt", "le", "gt", "ge"))
_MISSING = object()
_KEY = re.compile(r"[a-z][a-z0-9_.-]{0,95}")


@dataclass(frozen=True)
class ActionSpec:
    key: str  # module-owned action identifier
    parameters: tuple[str, ...] = ()  # required scalar parameter names
    check: Callable[[dict], None] | None = None  # raises ValueError for arguments the action does not take


@dataclass(frozen=True)
class Condition:
    field: str  # declared event data field, severity or subject.type
    operator: str  # one of the supported comparisons
    value: Any  # validated scalar comparison operand


@dataclass(frozen=True)
class Rule:
    key: str  # stable rule identifier
    trigger: str  # exact operational event kind
    conditions: tuple[Condition, ...]
    action: str  # registered action identifier
    arguments: tuple[tuple[str, Any], ...] = ()  # immutable scalar arguments
    enabled: bool = False  # opt-in by default


@dataclass(frozen=True)
class Intent:
    rule: str  # originating rule
    action: str  # action the owning module may execute
    arguments: tuple[tuple[str, Any], ...]
    event_id: int  # idempotency key together with rule identifier


def _scalar(value: Any) -> bool:
    return (value is None or type(value) is bool
            or (type(value) is str and len(value) <= 512)
            or (type(value) is int and abs(value) <= 10**15)
            or (type(value) is float and math.isfinite(value)))


def _numeric(value: Any) -> float | None:
    # Event storage normalizes data values to strings; accept bounded finite numerals only.
    if type(value) not in (str, int, float) or (isinstance(value, str) and len(value) > 64):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def build_registry(specs: tuple[ActionSpec, ...] = ()) -> ContributionRegistry[ActionSpec]:
    registry: ContributionRegistry[ActionSpec] = ContributionRegistry()
    for spec in specs:
        if (type(spec) is not ActionSpec or not _KEY.fullmatch(spec.key)
                or len(spec.parameters) > 16 or len(set(spec.parameters)) != len(spec.parameters)
                or any(not _KEY.fullmatch(key) for key in spec.parameters)):
            raise ValueError("invalid rule action specification")
        registry.register(spec.key, spec)
    registry.seal()
    return registry


# The actions of the Hub's core: every Hub has them, whatever modules are on.
CORE_ACTIONS = (ActionSpec(rule_alerts.KEY, ("message", "severity"), check=rule_alerts.check_arguments),)


def configured_registry(cfg: dict | None = None) -> ContributionRegistry[ActionSpec]:
    from .core.plugins import enabled_trusted_plugins

    specs = list(CORE_ACTIONS)
    for plugin in enabled_trusted_plugins(cfg):
        for spec in plugin.rule_actions:
            if type(spec) is not ActionSpec or not spec.key.startswith(f"{plugin.meta.name}."):
                raise ValueError("rule action must be owned by its module")
            specs.append(spec)
    return build_registry(tuple(specs))


def compile_rules(rules: tuple[Rule, ...], actions: ContributionRegistry[ActionSpec]) -> tuple[Rule, ...]:
    """Reject invalid triggers, conditions, arguments and duplicates before evaluation."""
    if not actions.is_sealed or len(rules) > 256:
        raise ValueError("invalid rule collection")
    seen = set()
    for rule in rules:
        if type(rule) is not Rule or not _KEY.fullmatch(rule.key) or rule.key in seen:
            raise ValueError("invalid or duplicate rule identifier")
        seen.add(rule.key)
        kind = event_kinds.get(rule.trigger)
        if (kind is None or not kind.emitted or event_kinds.is_security(rule.trigger)
                or rule.trigger == rule_alerts.EVENT):  # a rule's alert never sets off a rule
            raise ValueError("rule trigger must be an operational event")
        action = actions.get(rule.action)
        if (type(rule.enabled) is not bool or len(rule.conditions) > 16
                or len(rule.arguments) != len(action.parameters)
                or {k for k, _ in rule.arguments} != set(action.parameters)
                or any(not _scalar(v) for _, v in rule.arguments)):
            raise ValueError("invalid rule arguments")
        if action.check is not None:
            action.check(dict(rule.arguments))
        fields = {"severity", "subject.type"} | {f"data.{v}" for v in kind.values}
        for condition in rule.conditions:
            if (type(condition) is not Condition or condition.field not in fields
                    or condition.operator not in _OPERATORS or not _scalar(condition.value)
                    or (condition.operator not in ("eq", "ne") and _numeric(condition.value) is None)):
                raise ValueError("invalid rule condition")
    return rules


def _matches(condition: Condition, event: dict) -> bool:
    if "." in condition.field:
        group, key = condition.field.split(".", 1)
        parent = event.get(group)
        actual = parent.get(key, _MISSING) if isinstance(parent, dict) else _MISSING
    else:
        actual = event.get(condition.field, _MISSING)
    if actual is _MISSING or not _scalar(actual):
        return False
    expected = condition.value
    op = condition.operator
    if op in ("eq", "ne"):
        equal = type(actual) is type(expected) and actual == expected
        return equal if op == "eq" else not equal
    left, right = _numeric(actual), _numeric(expected)
    if left is None or right is None:
        return False
    return {"lt": left < right, "le": left <= right,
            "gt": left > right, "ge": left >= right}[op]


def decode_rules(raw, actions: ContributionRegistry[ActionSpec]) -> tuple[Rule, ...]:
    """Decode a bounded JSON-compatible config without evaluating code."""
    if not isinstance(raw, list) or len(raw) > 256:
        raise ValueError("operational_rules must be a list")
    out = []
    for item in raw:
        if (not isinstance(item, dict) or set(item) - {"key", "trigger", "conditions", "action", "arguments", "enabled"}
                or not all(isinstance(item.get(k), str) for k in ("key", "trigger", "action"))):
            raise ValueError("invalid operational rule")
        conditions = item.get("conditions", [])
        arguments = item.get("arguments", {})
        if not isinstance(conditions, list) or len(conditions) > 16 or not isinstance(arguments, dict):
            raise ValueError("invalid operational rule conditions or arguments")
        if any(not isinstance(v, dict) or set(v) != {"field", "operator", "value"}
               or not isinstance(v["field"], str) or not isinstance(v["operator"], str) for v in conditions):
            raise ValueError("invalid operational rule condition")
        if any(not isinstance(k, str) for k in arguments):
            raise ValueError("invalid operational rule parameter")
        out.append(Rule(item["key"], item["trigger"], tuple(Condition(**v) for v in conditions),
                        item["action"], tuple(sorted(arguments.items())), item.get("enabled", False)))
    try:
        return compile_rules(tuple(out), actions)
    except KeyError:
        raise ValueError("unknown operational rule action") from None


def matching(rules: tuple[Rule, ...], actions: ContributionRegistry[ActionSpec],
             event: dict) -> tuple[Intent, ...]:
    """Produce intents for a stored event; no side effects or implicit authorization."""
    kind, event_id = event.get("kind"), event.get("id")
    if not isinstance(kind, str) or event_kinds.is_security(kind) or type(event_id) is not int or event_id <= 0:
        return ()
    return tuple(Intent(rule.key, rule.action, rule.arguments, event_id)
                 for rule in compile_rules(rules, actions)
                 if rule.enabled and rule.trigger == kind
                 and all(_matches(condition, event) for condition in rule.conditions))
