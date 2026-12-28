"""The rule action `hub.send_alert`: one `rule.alert` event for the event that set the rule off, limited per hour."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

KEY = "hub.send_alert"  # the action's name in a saved rule
EVENT = "rule.alert"  # the event kind that is the alert
SEVERITIES = ("info", "warn", "bad")  # what a rule may choose
MESSAGE_MAX = 120  # characters of a rule's message
PER_RULE = 10  # alerts of one rule in an hour
PER_HUB = 60  # alerts of all rules in an hour


def check_arguments(arguments: dict) -> None:
    """ValueError for a message or a severity a rule may not save."""
    message = arguments.get("message")
    if (type(message) is not str or not 0 < len(message) <= MESSAGE_MAX or not message.isprintable()
            or message != message.strip()):
        raise ValueError(f"the message of {KEY} is one line of 1 to {MESSAGE_MAX} characters, "
                         "without a blank at either end")
    if arguments.get("severity") not in SEVERITIES:
        raise ValueError(f"the severity of {KEY} is {', '.join(SEVERITIES)}")


def _sent(journal) -> list:
    """The stored rule alerts of the last hour, the newest of them (one more than the limit). Raises ModuleError when
    the event store cannot be read: the intent then waits."""
    from .modules import ModuleError

    since = datetime.now(timezone.utc) - timedelta(hours=1)
    try:
        return journal._store().read(kinds=(EVENT,), since_at=since, newest=PER_HUB + 1)["events"]
    except Exception as exc:  # noqa: BLE001 - whatever the store raises, the count is not known
        raise ModuleError("the rule alerts of the last hour cannot be read") from exc


def _recorded() -> bool:
    from . import event_sink  # read here, as below: rules.py imports this module while the modules load
    from .modules import ModuleError

    try:
        return event_sink.is_recorded(EVENT, strict=True)
    except Exception as exc:  # noqa: BLE001 - not known: the intent waits
        raise ModuleError("whether rule alerts are recorded cannot be read") from exc


def _of_rule(events: list, rule: str) -> list:
    return [ev for ev in events if (ev.get("data") or {}).get("rule") == rule]


def executor(journal):
    """The core's ActionExecutor for `hub.send_alert`, over the journal the intent comes from."""
    from . import demo, event_sink
    from .modules import ModuleError
    from .rule_execution import ActionExecutor
    from .rule_journal import Uncertain, Unsent

    def authorize(intent, _caller):
        if demo.is_on() or not _recorded():
            return "not_allowed"
        sent = _sent(journal)
        if len(sent) >= PER_HUB or len(_of_rule(sent, intent.rule)) >= PER_RULE:
            return "too_many"
        return True

    def execute(intent):
        try:  # nothing is written yet: what cannot be read here leaves the intent waiting
            sent = _sent(journal)
            cause = journal._store().get(intent.event_id)
        except Exception as exc:  # noqa: BLE001
            raise Unsent("the alert could not be prepared") from exc
        if not isinstance(cause, dict):
            raise Unsent("the event behind the alert cannot be read")
        arguments = dict(intent.arguments)
        data = {"rule": intent.rule, "message": arguments["message"], "trigger": cause["kind"],
                "event": str(intent.event_id)}
        if len(sent) + 1 >= PER_HUB or len(_of_rule(sent, intent.rule)) + 1 >= PER_RULE:
            data["held"] = "yes"  # this one reaches a limit: the next ones are not sent
        try:
            written = event_sink.emit(EVENT, dict(cause.get("subject") or event_sink.HUB), data,
                                      actor=event_sink.HUB, severity=arguments["severity"])
        except Exception as exc:  # noqa: BLE001 - it may be stored all the same
            raise Uncertain("the write of the alert failed") from exc
        if written is None:
            raise Uncertain("the write of the alert gave no answer")

    def audit(intent, status, _caller):
        """The journal and the event store themselves are the record: each status is checked against them."""
        if status == "completed":
            try:
                sent = _sent(journal)
            except ModuleError as exc:  # the write was acknowledged, its read-back was not
                raise Uncertain("the alert cannot be read back") from exc
            return any((ev.get("data") or {}).get("event") == str(intent.event_id) for ev in _of_rule(sent, intent.rule))
        try:
            stored = journal.stored_status(intent.rule, intent.event_id)
        except (ModuleError, OSError, ValueError):
            return False
        if status == "discarded":
            return stored is not None
        return stored == {"claimed": "claimed", "denied": "denied", "uncertain": "claimed"}.get(status)

    return ActionExecutor(key=KEY, authorize=authorize, execute=execute, audit=audit)
