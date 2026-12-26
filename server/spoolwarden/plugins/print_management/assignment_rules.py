"""Typed assignment rule validation, canonical digests, and private outbox recompute."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from uuid import UUID

from ...enterprise import store
from ...enterprise.store.repos import production_assignment
from ...rules import ActionSpec
from . import control_gate, service

_TOP_KEYS = frozenset({
    "schema_version",
    "mode",
    "scope",
    "hard_filters",
    "weights",
    "aging",
    "minimum_mass_buffer_percent",
    "minimum_mass_buffer_g",
    "buffer_percent",
    "buffer_g",
})  # Allowlisted top-level keys in a typed assignment rule definition.

_MODES = frozenset({"manual", "recommend", "shadow", "auto_assign"})  # Allowed assignment modes (auto_start is forbidden).
_HARD_PREDICATE_OPS = frozenset({"eq", "ne", "in", "not_in", "gte", "lte", "gt", "lt", "bool"})  # Typed filter operators.
_MANDATORY_INVARIANTS = frozenset({
    "qualified_profile",
    "verified_slot_mapping",
    "require_fresh_state",
    "require_readiness_for_start",
})  # Mandatory safety gates that rules may tighten but never weaken or disable.
_DEFAULT_WEIGHTS = {
    "material_loaded": "30",
    "predicted_finish": "25",
    "fewer_changes": "15",
    "lower_waste": "10",
    "energy_cost": "10",
    "balanced_utilization": "5",
    "qualification_preference": "5",
}  # Default soft scoring weights per 14-accounting-and-scale.md.
_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")  # Safe identifier pattern for rule fields and scopes.
_MAX_FILTERS = 16  # Hard complexity cap on filter predicates per rule set.
_MAX_WEIGHTS = 16  # Hard complexity cap on scoring weight entries per rule set.
_MAX_WEIGHT_VALUE = Decimal("1000")  # Upper bound on any single soft scoring weight.
_MIN_BUFFER_PERCENT = Decimal("10")  # Minimum mass buffer percentage invariant.
_MIN_BUFFER_G = Decimal("10")  # Minimum mass buffer grams invariant.

REQUEST_RECOMPUTE_SPEC = ActionSpec("print_management.request_recompute", ("scope",))  # Public-safe recompute action spec.


@dataclass(frozen=True)
class ValidatedRuleSet:
    definition: dict  # Canonicalized JSON-serializable rule definition.
    definition_digest: str  # SHA-256 hex digest of canonical definition.
    mode: str  # Validated rule mode.
    minimum_mass_buffer_percent: Decimal  # Enforced mass buffer percentage (>= 10).
    minimum_mass_buffer_g: Decimal  # Enforced mass buffer grams (>= 10).


def _parse_decimal(value, *, field: str) -> Decimal:
    if type(value) is bool or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError(f"{field} must be a finite decimal")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a finite decimal") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field} must be finite")
    return parsed


def _validate_scope(scope) -> dict:
    if scope is None:
        return {}
    if not isinstance(scope, dict) or set(scope) - {"owner_id", "project_key", "pool_id"}:
        raise ValueError("invalid rule scope")
    out = {}
    for key, val in scope.items():
        if val is not None and (not isinstance(val, str) or len(val) > 160 or not val.isprintable()):
            raise ValueError(f"invalid scope.{key}")
        if val is not None:
            out[key] = val
    return out


def _validate_hard_filters(filters) -> list[dict]:
    if filters is None:
        return []
    if not isinstance(filters, list) or len(filters) > _MAX_FILTERS:
        raise ValueError("hard_filters must be a list of at most 16 predicates")
    normalized = []
    for item in filters:
        if not isinstance(item, dict) or set(item) != {"field", "op", "value"}:
            raise ValueError("each hard_filter requires exact keys: field, op, value")
        field = item["field"]
        op = item["op"]
        val = item["value"]
        if not isinstance(field, str) or not _KEY_RE.fullmatch(field):
            raise ValueError("invalid hard_filter field")
        if op not in _HARD_PREDICATE_OPS:
            raise ValueError("invalid hard_filter operator")
        if field in _MANDATORY_INVARIANTS and (op not in ("bool", "eq") or val is not True):
            raise ValueError(f"mandatory constraint {field} cannot be weakened or disabled")
        if op in ("in", "not_in"):
            if not isinstance(val, list) or len(val) > 32 or not all(isinstance(v, (str, int, float, bool)) for v in val):
                raise ValueError("invalid list operand in hard_filter")
        elif op == "bool":
            if type(val) is not bool:
                raise ValueError("bool operator requires boolean value")
        elif op in ("gte", "lte", "gt", "lt"):
            _parse_decimal(val, field=f"hard_filter.{field}")
        elif not isinstance(val, (str, int, float, bool)) or (isinstance(val, str) and len(val) > 160):
            raise ValueError("invalid scalar operand in hard_filter")
        normalized.append({"field": field, "op": op, "value": val})
    return normalized


def _validate_weights(weights) -> dict[str, str]:
    raw = _DEFAULT_WEIGHTS if weights is None else weights
    if not isinstance(raw, dict) or not raw or len(raw) > _MAX_WEIGHTS:
        raise ValueError("weights must be a non-empty mapping of at most 16 entries")
    normalized = {}
    total = Decimal("0")
    for key, val in sorted(raw.items()):
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
            raise ValueError("invalid weight factor key")
        parsed = _parse_decimal(val, field=f"weights.{key}")
        if parsed < 0 or parsed > _MAX_WEIGHT_VALUE:
            raise ValueError(f"weights.{key} must be between 0 and 1000")
        total += parsed
        normalized[key] = str(parsed)
    if total <= 0:
        raise ValueError("weights sum must be positive")
    return normalized


def _validate_aging(aging) -> dict:
    if aging is None:
        return {"interval_s": 3600, "max_priority": 100}
    if not isinstance(aging, dict) or set(aging) - {"interval_s", "max_priority"}:
        raise ValueError("invalid aging configuration")
    interval_s = aging.get("interval_s", 3600)
    max_priority = aging.get("max_priority", 100)
    if type(interval_s) is not int or not 60 <= interval_s <= 86400 * 30:
        raise ValueError("aging.interval_s must be between 60 and 2592000")
    if type(max_priority) is not int or not 1 <= max_priority <= 10000:
        raise ValueError("aging.max_priority must be between 1 and 10000")
    return {"interval_s": interval_s, "max_priority": max_priority}


def canonical_digest(definition: dict) -> str:
    """Compute canonical SHA-256 hex digest for a validated rule definition."""
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_rule_set(doc: dict) -> ValidatedRuleSet:
    """Validate a typed assignment rule set without eval or script execution."""
    if not isinstance(doc, dict):
        raise ValueError("rule definition must be an object")
    unknown = set(doc) - _TOP_KEYS
    if unknown:
        raise ValueError(f"disallowed rule keys: {sorted(unknown)}")
    if type(doc.get("schema_version")) is not int or doc.get("schema_version") != 1:
        raise ValueError("schema_version must be 1")
    mode = doc.get("mode", "recommend")
    if not isinstance(mode, str) or mode not in _MODES:
        raise ValueError("invalid assignment mode")

    pct_raw = doc.get("minimum_mass_buffer_percent", doc.get("buffer_percent", "10"))
    gram_raw = doc.get("minimum_mass_buffer_g", doc.get("buffer_g", "10"))
    pct = _parse_decimal(pct_raw, field="minimum_mass_buffer_percent")
    grams = _parse_decimal(gram_raw, field="minimum_mass_buffer_g")
    if pct < _MIN_BUFFER_PERCENT or grams < _MIN_BUFFER_G:
        raise ValueError("mass buffer minimums cannot be weaker than 10% and 10 g")

    normalized = {
        "schema_version": 1,
        "mode": mode,
        "scope": _validate_scope(doc.get("scope")),
        "hard_filters": _validate_hard_filters(doc.get("hard_filters")),
        "weights": _validate_weights(doc.get("weights")),
        "aging": _validate_aging(doc.get("aging")),
        "minimum_mass_buffer_percent": str(pct),
        "minimum_mass_buffer_g": str(grams),
    }
    return ValidatedRuleSet(
        definition=normalized,
        definition_digest=canonical_digest(normalized),
        mode=mode,
        minimum_mass_buffer_percent=pct,
        minimum_mass_buffer_g=grams,
    )


def consume_private_outbox(
    tx,
    *,
    cursor_name: str,
    event_epoch: str,
    last_sequence: int,
    rule_set_digest: str | None = None,
    projection_id: str | None = None,
) -> dict:
    """Advance private assignment outbox cursor and deduplicate shared projection UUIDs."""
    UUID(str(event_epoch))
    if projection_id is not None:
        UUID(str(projection_id))
    return production_assignment.outbox_advance(
        tx,
        cursor_name,
        str(event_epoch),
        int(last_sequence),
        rule_set_digest,
        str(projection_id) if projection_id is not None else None,
    )


def _filter_published_rules(published: list[dict], args: dict) -> list[dict]:
    """Filter published rule snapshots by optional rule_set_id, owner_id, project_key, or pool."""
    rule_set_id = args.get("rule_set_id")
    owner_id = args.get("owner_id")
    project_key = args.get("project_key")
    pool = args.get("pool")
    matched = []
    for item in published:
        if rule_set_id is not None and str(item.get("rule_set_id")) != str(rule_set_id):
            continue
        if owner_id is not None and item.get("owner_id") != owner_id:
            continue
        if project_key is not None and (item.get("project_key") or "") != project_key:
            continue
        if pool is not None and item.get("pool_id") != pool:
            continue
        matched.append(item)
    return matched


def execute_request_recompute(
    intent,
    *,
    projection_id: str | None = None,
    expected_epoch: str | None = None,
    expected_digest: str | None = None,
) -> dict:
    """Handle public-safe print_management.request_recompute without any hardware actuation."""
    service.require_capability("assignment")
    args = dict(getattr(intent, "arguments", ()) or ())
    scope = args.get("scope")
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("request_recompute requires a non-empty scope")

    with control_gate.forbid_printer_actuation():
        with store.get("service").write.task("production_dispatch") as tx:
            snap = production_assignment.recompute_policy_snapshot(tx, pool=args.get("pool"))
            if not isinstance(snap, dict) or snap.get("outcome") != "ok":
                return {"outcome": "denied"}
            published = snap.get("rules") or []
            matched = _filter_published_rules(published, args)
            live_epoch = snap.get("event_epoch") or (
                matched[0].get("event_epoch") if matched else expected_epoch
            )
            if not matched:
                live_digest = None
            elif len(matched) == 1:
                live_digest = matched[0]["definition_digest"]
            else:
                entries = sorted(
                    (
                        str(r.get("rule_set_id") or ""),
                        int(r.get("revision") or 0),
                        str(r.get("definition_digest") or ""),
                    )
                    for r in matched
                )
                encoded = json.dumps(entries, separators=(",", ":"), allow_nan=False).encode("utf-8")
                live_digest = hashlib.sha256(encoded).hexdigest()
            if expected_epoch is not None and live_epoch is not None and str(live_epoch) != str(expected_epoch):
                return {"outcome": "stale_epoch"}
            if expected_digest is not None and live_digest != expected_digest:
                return {"outcome": "stale_digest"}
            if live_epoch is None:
                return {"outcome": "no_epoch"}
            return consume_private_outbox(
                tx,
                cursor_name=f"recompute:{scope}",
                event_epoch=str(live_epoch),
                last_sequence=int(getattr(intent, "event_id", 0) or 0),
                rule_set_digest=live_digest,
                projection_id=projection_id,
            )


def build_request_recompute_executor():
    """Return an ActionExecutor tuple entry for plugin.rule_executors registration."""
    from ...rule_execution import ActionExecutor

    def _authorize(intent, caller) -> bool:
        if not isinstance(caller, dict) or not caller.get("id"):
            return False
        if service.capability_configured("assignment") is False:
            return False
        service.require_capability("assignment")  # draining, busy or no database: its ModuleError means "wait"
        args = dict(intent.arguments)
        scope = args.get("scope")
        return isinstance(scope, str) and bool(scope.strip())

    def _execute(intent) -> None:
        args = dict(getattr(intent, "arguments", ()) or ())
        result = execute_request_recompute(
            intent,
            projection_id=args.get("projection_id") or getattr(intent, "projection_id", None),
            expected_epoch=args.get("expected_epoch"),
            expected_digest=args.get("expected_digest"),
        )
        if result.get("outcome") not in ("ok", "duplicate"):
            raise ValueError(f"recompute rejected: {result['outcome']}")

    def _audit(intent, status: str, caller: dict) -> bool:
        if not caller.get("id") or status not in ("claimed", "completed", "uncertain", "denied", "discarded"):
            return False
        args = dict(getattr(intent, "arguments", ()) or ())
        scope = str(args.get("scope") or "").strip()
        if not scope:
            return False
        from ...enterprise.store.repos import production_automation

        with store.get("service").write.task("production_automation") as tx:
            res = production_automation.record_schedule_recompute_audit(
                tx,
                actor=str(caller["id"]),
                scope=scope,
                reason=f"rule_recompute:{status}",
            )
        return isinstance(res, dict) and res.get("outcome") == "ok"

    return ActionExecutor(
        key=REQUEST_RECOMPUTE_SPEC.key,
        authorize=_authorize,
        execute=_execute,
        audit=_audit,
    )
