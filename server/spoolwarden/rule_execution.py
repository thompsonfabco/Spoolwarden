"""Trusted operational rule executors with explicit authorization and audit acknowledgement.

The owning feature supplies the resource checks, action implementation and a
durable audit writer. The caller must supply its ordinary permission check.
The Hub's 5-minute round dispatches planned intents through `dispatch`; this
contract is not an HTTP authorization bypass.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
import contextlib
from datetime import datetime, timezone
import logging

from . import demo, iso_time, rules
from .core.registry import ContributionRegistry

MAX_AGE = 3600.0  # seconds: an intent whose event is this old, or this far in the future, is denied, not run
MAX_PER_ROUND = 100  # intents one round takes up
_CALLER = {"id": "rule_execution", "active": True}  # the round's fixed service caller; it is no signed-in person
log = logging.getLogger(__name__)  # one line for each dispatched action, never its arguments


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
        """True, or else False or the journal's reason code."""
        spec = get(intent)
        if spec is None:
            return "owner_missing"
        allowed = permission(caller, intent)
        if allowed is not True:
            return allowed
        return spec.authorize(intent, caller) is True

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
        if demo.is_on() or authorize(intent) is not True:
            raise ValueError("rule authorization changed before dispatch")
        with control_gate.forbid_printer_actuation():
            get(intent).execute(intent)

    return journal.execute_one(authorize=authorize, execute=execute, audit=audit)


def _recent(journal, event_id):
    """The age limit: whether the intent's event can be read and is less than MAX_AGE away from now."""
    event = journal._store().get(event_id)
    at = iso_time.parse_utc(event.get("at")) if isinstance(event, dict) else None
    return at is not None and abs((datetime.now(timezone.utc) - at).total_seconds()) < MAX_AGE


def discard(journal, rule, event_id, *, second_process=False, as_account=contextlib.nullcontext):
    """Remove one claimed or denied intent on a person's word; nothing is run. The journal's word for the outcome.

    The owning module records it first, under `as_account`; the row stays when that fails. A module that is gone
    has no record to write. `second_process` is for a caller beside the Hub's own process.
    """
    executors = configured_registry(journal.config_loader())
    seen = []  # the intent the journal found, for the log line

    def audit(intent, status):
        seen.append(intent)
        if intent.action not in executors.keys():
            return True
        try:
            with as_account():
                return executors.get(intent.action).audit(intent, status, dict(_CALLER)) is True
        except Exception as exc:  # only the kind is logged: the text may hold arguments or addresses
            log.warning("rule %s, event %s: the audit failed (%s)", intent.rule, intent.event_id, type(exc).__name__)
            return False

    if second_process:
        outcome = journal.discard_stored(rule, event_id, running=lambda eid: _recent(journal, eid), audit=audit)
    else:
        outcome = journal.settle(rule, event_id, authorize=lambda _intent: True, audit=audit)
    if outcome == "discarded":
        log.info("rule %s, action %s, event %s: %s", rule, seen[0].action, event_id, "discarded")
    return outcome


def dispatch(journal):
    """Take up the planned intents, oldest first; the number of actions completed.

    A check that raises ModuleError before the claim leaves the row pending for a later round. Any other failure
    ends this round's dispatch and reaches the caller; a claimed row is never taken up again.
    """
    from .modules import ModuleError

    if demo.is_on():
        return 0
    view = journal.overview()
    if view.get("available") is not True:
        return 0
    rows = [row for row in view["pending"] if row["status"] == "pending"]
    if not rows:
        return 0
    cfg, done = journal.config_loader(), 0
    checks = []  # one entry for each permission check of the current row: the second one follows the claim

    def permission(_caller, intent):
        checks.append(intent.event_id)
        return _recent(journal, intent.event_id) or "too_old"

    for row in rows[:MAX_PER_ROUND]:
        line = "rule %s, action %s, event %s: %s"  # the log line of one action
        what = (row["rule"], row["action"], row["event_id"])
        checks.clear()
        try:
            ran = execute_one(journal, cfg, dict(_CALLER), permission=permission)
        except ModuleError:
            if len(checks) > 1:
                log.info(line, *what, "failed")
                raise
            log.info(line, *what, "waiting")
            break
        except Exception:
            log.info(line, *what, "failed")
            raise
        outcome = "completed"
        if not ran:
            status = next((r["status"] for r in journal.overview()["pending"]
                           if (r["rule"], r["event_id"]) == (row["rule"], row["event_id"])), None)
            if status == "pending":
                break  # nothing could take it up: no executor, or another dispatch holds the journal
            outcome = "denied" if status == "denied" else "uncertain"
        log.info(line, *what, outcome)
        done += ran
    return done
