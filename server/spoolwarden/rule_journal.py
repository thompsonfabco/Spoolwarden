"""Durable operational rule intents, consumed only by an explicitly authorized executor.

The journal starts at the current event cursor (no historical replay). A gap or
rewound event store stops polling rather than guessing. A claim is persisted
before a side effect; interrupted claims are never retried automatically.
"""
from __future__ import annotations

import contextlib
from dataclasses import asdict
import hashlib
import json
import logging
import re
import threading

from . import config, datastore_mode, demo, event_kinds, events, moved_store, operational_state, rules
from .enterprise.store.repos import forms

FILE = "operational-rules.json"
MAX_PENDING = 1000
BATCH = 100
KEEP_DENIED = 200  # denied intents kept as evidence; older ones are dropped
_CURSOR = forms.Records("ops.rule_cursor", ("singleton",))  # one row: the last event the rules saw
_INTENTS = forms.Records("ops.rule_intent", ("rule", "event_id"), json_columns=("arguments",))  # pending intents
_FIELDS = ("rule", "event_id", "action", "arguments", "status", "definition", "event_digest",
           "reason")  # an intent's columns
# Why an intent was denied, or claimed and not finished. A claimed one without a code: the Hub stopped in between.
REASONS = frozenset(("rule_changed", "event_gone", "too_old", "not_allowed", "owner_missing", "restored", "failed",
                     "too_many", "uncertain"))
_RULE_FIELDS = frozenset(("key", "trigger", "conditions", "action", "arguments", "enabled"))  # of one saved rule


log = logging.getLogger(__name__)  # says when the queue has no room for more


class Unsent(Exception):
    """An executor did nothing and cannot say yet whether it may: the claimed intent is pending again."""


class Uncertain(Exception):
    """An executor cannot tell whether its effect happened: the intent stays claimed and is not run again."""


def _fingerprint(rule):
    """Bind an intent to the entire definition, including trigger and conditions."""
    raw = json.dumps(asdict(rule), sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _event_fingerprint(event):
    """Bind the original event, not merely its numeric ID (which restore may reuse)."""
    fields = ("id", "at", "kind", "severity", "subject", "actor", "data", "condition", "undo_of")
    raw = json.dumps({key: event.get(key) for key in fields}, sort_keys=True, allow_nan=False,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reason_of(value):
    """`value` when it is a known reason code, else None."""
    return value if isinstance(value, str) and value in REASONS else None


def _owner_missing(item, actions):
    """Whether a saved rule, well formed otherwise, names an action or a trigger that is no longer there."""
    if (not isinstance(item, dict) or set(item) - _RULE_FIELDS
            or not all(isinstance(item.get(name), str) for name in ("key", "trigger", "action"))
            or not rules._KEY.fullmatch(item["key"])):
        return False
    kind = event_kinds.get(item["trigger"])
    return item["action"] not in actions.keys() or kind is None or not kind.emitted


def _split(raw, actions):
    """The saved rules without those whose owner is gone, and the keys of those. What else is wrong stays in."""
    if not isinstance(raw, list) or len(raw) > 256:
        return raw, frozenset()
    kept, gone = [], set()
    for item in raw:
        if not _owner_missing(item, actions):
            kept.append(item)
        elif item["key"] in gone:
            raise ValueError("invalid or duplicate rule identifier")
        else:
            gone.add(item["key"])
    if any(isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"] in gone for item in kept):
        raise ValueError("invalid or duplicate rule identifier")
    return kept, frozenset(gone)


def _trim(pending):
    """`pending` without its oldest denied rows beyond KEEP_DENIED; pending and claimed rows all stay."""
    excess = sum(row["status"] == "denied" for row in pending) - KEEP_DENIED
    kept = []
    for row in pending:
        if excess > 0 and row["status"] == "denied":
            excess -= 1
        else:
            kept.append(row)
    return kept


class RuleJournal:
    def __init__(self, *, path=None, store=None, config_loader=config.load):
        self.path = path
        self.store = store
        self.config_loader = config_loader
        self._lock = threading.Lock()
        self._dispatch_lock = threading.Lock()  # exclude concurrent execution and reconciliation

    def _path(self):
        path = self.path if self.path is not None else config.paths().state / FILE
        self._guard(path)
        return path

    def _guard(self, path):
        if not moved_store.in_database("O06"):
            datastore_mode.guard_store("O06", path)

    def _exists(self, path):
        if not moved_store.in_database("O06"):
            return path.exists()
        with moved_store.read() as tx:
            return _CURSOR.get(tx, True) is not None

    def _read(self, path, default):
        if not moved_store.in_database("O06"):
            return operational_state.read(path, default)
        with moved_store.read() as tx:
            # Intents first: the cursor only advances, so a later read of it never lags behind them.
            stored = _INTENTS.rows(tx, order=("seq",))
            cursor = _CURSOR.get(tx, True)
        if cursor is None:
            return default
        return {"version": 1, "cursor": cursor["event_id"],
                "pending": [{key: row[key] for key in _FIELDS if row[key] is not None} for row in stored]}

    def _save(self, path, state):
        """Replace the journal with `state` in one step."""
        if not moved_store.in_database("O06"):
            datastore_mode.guard_store("O06", path)
            operational_state.write(path, state)
            return
        with moved_store.write() as tx:
            _CURSOR.put(tx, {"singleton": True, "event_id": state["cursor"]})
            stored = {(row["rule"], row["event_id"]): (row["status"], row["reason"]) for row in _INTENTS.rows(tx)}
            for row in state["pending"]:
                identity = (row["rule"], row["event_id"])
                before = stored.pop(identity, None)
                now = (row["status"], row.get("reason"))
                if before is None:
                    # A new intent is pending. A claimed or denied one that is gone was discarded since it was read.
                    if row["status"] == "pending":
                        _INTENTS.add(tx, {key: row.get(key) for key in _FIELDS})
                elif before != now:
                    _INTENTS.change(tx, {"rule": identity[0], "event_id": identity[1]},
                                    {"status": now[0], "reason": now[1]})
            for rule, event_id in stored:
                _INTENTS.delete(tx, {"rule": rule, "event_id": event_id})

    def _store(self):
        return self.store if self.store is not None else events.store()

    def _load(self, path, head):
        self._guard(path)
        missing = object()
        state = self._read(path, missing)
        # An operator may inspect the journal from a second process while the
        # Hub advances it. Compare that snapshot with the subsequent event head.
        if callable(head):
            head = head()
        if state is missing:
            state = {"version": 1, "cursor": head, "pending": []}
        if (not isinstance(state, dict) or state.get("version") != 1
                or type(state.get("cursor")) is not int or not 0 <= state["cursor"] <= head
                or not isinstance(state.get("pending"), list) or len(state["pending"]) > MAX_PENDING):
            raise ValueError("rule journal invalid or event cursor rewound")
        seen = set()
        for row in state["pending"]:
            if (not isinstance(row, dict) or row.get("status") not in ("pending", "claimed", "denied")
                    or type(row.get("event_id")) is not int or not 0 < row["event_id"] <= state["cursor"]
                    or not isinstance(row.get("rule"), str) or not rules._KEY.fullmatch(row["rule"])
                    or not isinstance(row.get("action"), str) or not rules._KEY.fullmatch(row["action"])
                    or not isinstance(row.get("arguments"), list) or len(row["arguments"]) > 16
                    or any(not isinstance(pair, list) or len(pair) != 2
                           or not isinstance(pair[0], str) or not rules._KEY.fullmatch(pair[0])
                           or not rules._scalar(pair[1]) for pair in row["arguments"])):
                raise ValueError("invalid pending rule intent")
            definition = row.get("definition")
            if definition is not None and (not isinstance(definition, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", definition)):
                raise ValueError("invalid rule definition fingerprint")
            event_digest = row.get("event_digest")
            if event_digest is not None and (not isinstance(event_digest, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", event_digest)):
                raise ValueError("invalid event fingerprint")
            identity = (row["rule"], row["event_id"])
            if identity in seen:
                raise ValueError("duplicate rule intent")
            seen.add(identity)
        return state

    def _rules(self):
        """The action registry and the rules that can be decoded; a rule whose owner is gone is left out."""
        cfg = self.config_loader()
        actions = rules.configured_registry(cfg)
        kept, _gone = _split(cfg.get("operational_rules", []), actions)
        return actions, rules.decode_rules(kept, actions)

    def poll(self):
        # Never execute or persist demo events in a real operational journal.
        if demo.is_on():
            return 0
        path = self._path()
        actions, configured = self._rules()
        # No configured rules: advance an existing journal without planning.
        # Do not create a journal or scan events when this feature was never used.
        if not configured and not self._exists(path):
            return 0
        with self._lock:
            path, store = self._path(), self._store()
            head = store.last_id()
            state = self._load(path, head)
            cursor = state["cursor"]
            if not configured:
                state["cursor"] = head
                self._save(path, state)
                return 0
            oldest = store.oldest()
            if cursor and oldest and cursor < oldest - 1:
                raise ValueError("rule event history gap; operator reconciliation required")
            result = store.read(cursor, BATCH)
            next_cursor = result["next"]
            if type(next_cursor) is not int or not cursor <= next_cursor <= store.last_id():
                raise ValueError("invalid rule event cursor")
            pending = _trim(state["pending"])
            planned, saved, reached = 0, False, cursor
            fingerprints = {rule.key: _fingerprint(rule) for rule in configured}
            seen = {(row["rule"], row["event_id"]) for row in pending}
            for event in result["events"]:
                if not cursor < event["id"] <= next_cursor:
                    raise ValueError("invalid rule event order")
                additions = []
                for intent in rules.matching(configured, actions, event):
                    identity = (intent.rule, intent.event_id)
                    if identity not in seen:
                        additions.append({**asdict(intent), "status": "pending",
                                          "definition": fingerprints[intent.rule],
                                          "event_digest": _event_fingerprint(event)})
                        seen.add(identity)
                # An event is planned whole: kept denied rows make room, oldest first, else it waits.
                excess = len(pending) + len(additions) - MAX_PENDING
                if excess > 0:
                    denied = [row for row in pending if row["status"] == "denied"]
                    if excess > len(denied):
                        log.warning("the rule queue is full; planning goes on when it has room")
                        break
                    dropped = {(row["rule"], row["event_id"]) for row in denied[:excess]}
                    pending = [row for row in pending if (row["rule"], row["event_id"]) not in dropped]
                reached = event["id"]
                saved = bool(additions)  # an event no rule matches moves only the cursor, saved with the next one
                if saved:
                    pending = pending + additions
                    planned += len(additions)
                    self._save(path, {"version": 1, "cursor": reached, "pending": pending})
            else:
                reached, saved = next_cursor, False
            if not saved:
                self._save(path, {"version": 1, "cursor": reached, "pending": pending})
            return planned

    def overview(self):
        """Bounded metadata for an already-authorized operator; omit arguments."""
        if demo.is_on():
            return {"pending": [], "available": False}
        with self._lock:
            state = self._load(self._path(), self._store().last_id)
            return {"available": True, "cursor": state["cursor"],
                    "pending": [{**{key: row[key] for key in ("rule", "action", "event_id", "status")},
                                 **({"reason": row["reason"]} if reason_of(row.get("reason")) else {})}
                                for row in state["pending"]]}

    def reconcile(self, rule, event_id, *, authorize, audit):
        """Explicitly discard a terminal/ambiguous intent; never replay it.

        The operator must investigate the side effect externally before
        confirming this operation. The caller provides current authorization
        and durable audit acknowledgement. No API or CLI is granted by this.
        """
        return self.settle(rule, event_id, authorize=authorize, audit=audit) == "discarded"

    def settle(self, rule, event_id, *, authorize, audit):
        """`reconcile`, saying what happened: "discarded", or why nothing was removed: "missing" (no such row),
        "waiting" (still pending), "busy" (demo, or a dispatch holds the journal) or "unrecorded" (no authorization
        or no audit)."""
        if demo.is_on() or not self._dispatch_lock.acquire(blocking=False):
            return "busy"
        try:
            with self._lock:
                path, store = self._path(), self._store()
                state = self._load(path, store.last_id())
                entry, intent, refusal = self._settleable(state, rule, event_id)
                if refusal:
                    return refusal
                if authorize(intent) is not True or audit(intent, "discarded") is not True:
                    return "unrecorded"
                state["pending"].remove(entry)
                self._save(path, state)
                return "discarded"
        finally:
            self._dispatch_lock.release()

    def discard_stored(self, rule, event_id, *, running, audit):
        """`settle` for a second process, with the queue in the database: it deletes only this row and never writes
        the queue or the cursor, which the Hub goes on writing. A claimed row without a reason code whose event
        `running` calls recent is refused as "running": the Hub may be in the middle of it."""
        if demo.is_on():
            return "busy"
        state = self._load(self._path(), self._store().last_id)
        entry, intent, refusal = self._settleable(state, rule, event_id)
        if refusal:
            return refusal
        if entry["status"] == "claimed" and not entry.get("reason") and running(intent.event_id):
            return "running"
        if audit(intent, "discarded") is not True:
            return "unrecorded"
        with moved_store.write() as tx:
            deleted = _INTENTS.delete(tx, {"rule": rule, "event_id": event_id, "status": entry["status"]})
        return "discarded" if deleted else "missing"

    @staticmethod
    def _settleable(state, rule, event_id):
        """The row and its intent when a person may remove it, else the word for why not."""
        entry = next((row for row in state["pending"] if row["rule"] == rule
                      and row["event_id"] == event_id), None)
        if entry is None:
            return None, None, "missing"
        if entry["status"] not in ("claimed", "denied"):
            return None, None, "waiting"
        intent = rules.Intent(entry["rule"], entry["action"],
                              tuple(tuple(pair) for pair in entry["arguments"]), entry["event_id"])
        return entry, intent, None

    def stored_status(self, rule, event_id):
        """The status of one row as the store has it now, or None. Takes no lock: an audit writer calls it while
        `settle` holds it."""
        state = self._load(self._path(), self._store().last_id)
        return next((row["status"] for row in state["pending"]
                     if row["rule"] == rule and row["event_id"] == event_id), None)

    def execute_one(self, *, authorize, execute, audit, done=None, skip=frozenset()):
        if not self._dispatch_lock.acquire(blocking=False):
            return False
        try:
            return self._execute_one(authorize=authorize, execute=execute, audit=audit, done=done, skip=skip)
        finally:
            self._dispatch_lock.release()

    def _still_matches(self, entry, intent):
        """None while the intent's rule and event are what they were when it was planned, else the reason code."""
        actions, configured = self._rules()
        rule = next((r for r in configured if r.enabled and r.key == intent.rule), None)
        if rule is None:
            gone = _split(self.config_loader().get("operational_rules", []), actions)[1]
            return "owner_missing" if intent.rule in gone or intent.action not in actions.keys() else "rule_changed"
        if entry.get("definition") != _fingerprint(rule):
            return "rule_changed"
        event = self._store().get(intent.event_id)
        if not isinstance(event, dict) or entry.get("event_digest") != _event_fingerprint(event):
            return "event_gone"
        return None if intent in rules.matching((rule,), actions, event) else "rule_changed"

    def _mark(self, path, store, intent, reason="failed", status="claimed"):
        """Record what became of a claimed intent."""
        with self._lock:
            state = self._load(path, store.last_id())
            for row in state["pending"]:
                if row["rule"] == intent.rule and row["event_id"] == intent.event_id:
                    row["status"] = status
                    row.pop("reason", None)
                    if reason:
                        row["reason"] = reason
            self._save(path, state)

    def _reason(self, path, store, intent):
        with self._lock:
            return next((row.get("reason") for row in self._load(path, store.last_id())["pending"]
                         if row["rule"] == intent.rule and row["event_id"] == intent.event_id), None)

    def _execute_one(self, *, authorize, execute, audit, done, skip):
        """Explicit caller-provided current authorization, dispatch and audit.

        An action must still be registered and its originating rule unchanged.
        No automatic retry of ambiguous side effects. No credentials are stored.
        The owning module must supply callbacks and enforce its ordinary action
        permission and resource checks; this method is not an API route.

        `skip` names the pending rows (rule, event) this call leaves alone. `done` says of a permitted intent that
        another run has already done its work: its row is removed, nothing is claimed, run or audited.
        """
        if demo.is_on():
            return False
        with self._lock:
            path, store = self._path(), self._store()
            state = self._load(path, store.last_id())
            entry = next((row for row in state["pending"] if row["status"] == "pending"
                          and (row["rule"], row["event_id"]) not in skip), None)
            if entry is None:
                return False
            intent = rules.Intent(entry["rule"], entry["action"],
                                  tuple(tuple(pair) for pair in entry["arguments"]), entry["event_id"])
            reason = "not_allowed" if demo.is_on() else self._still_matches(entry, intent)
            if reason is None:
                # True permits; a reason code says why not, anything else is a plain refusal.
                answer = authorize(intent)
                if answer is not True:
                    reason = reason_of(answer) or "not_allowed"
            permitted = reason is None
            if permitted and done is not None and done(intent):
                state["pending"].remove(entry)
                self._save(path, state)
                return True
            entry["status"] = "claimed" if permitted else "denied"
            entry.pop("reason", None)
            if not permitted:
                entry["reason"] = reason
                state["pending"] = _trim(state["pending"])
            self._save(path, state)
        if not permitted:
            audit(intent, "denied")
            return False
        try:
            # Audit before dispatch; a failure leaves a durable ambiguous claim.
            audit(intent, "claimed")
            # The audit write may block while the operator disables the rule or restores the event store.
            if demo.is_on() or self._still_matches(entry, intent) is not None:
                self._mark(path, store, intent)
                audit(intent, "uncertain")
                return False
            self._guard(path)
            try:
                execute(intent)
            except Unsent:
                self._mark(path, store, intent, None, "pending")
                return False
            except Uncertain:
                self._mark(path, store, intent, "uncertain")
                with contextlib.suppress(Exception):
                    audit(intent, "uncertain")
                return False
            except Exception:
                audit(intent, "uncertain")
                raise
            try:
                audit(intent, "completed")
            except Uncertain:  # the effect cannot be confirmed: the claim stays, and the round goes on
                self._mark(path, store, intent, "uncertain")
                return False
            with self._lock:
                state = self._load(path, store.last_id())
                state["pending"] = [row for row in state["pending"]
                                    if not (row["rule"] == intent.rule and row["event_id"] == intent.event_id)]
                self._save(path, state)
        except Exception:
            # Only the code is kept, never the exception's text. A mark that cannot be saved leaves no code.
            with contextlib.suppress(Exception):
                if self._reason(path, store, intent) != "uncertain":
                    self._mark(path, store, intent)
            raise
        return True
