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
import re
import threading

from . import config, datastore_mode, demo, events, moved_store, operational_state, rules
from .enterprise.store.repos import forms

FILE = "operational-rules.json"
MAX_PENDING = 1000
BATCH = 100
_CURSOR = forms.Records("ops.rule_cursor", ("singleton",))  # one row: the last event the rules saw
_INTENTS = forms.Records("ops.rule_intent", ("rule", "event_id"), json_columns=("arguments",))  # pending intents
_FIELDS = ("rule", "event_id", "action", "arguments", "status", "definition", "event_digest")  # an intent's columns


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

    @staticmethod
    def _together():
        """In the database: one write transaction that `_save` and the audit events raised inside it join (T05-4).
        In the files nothing is joined."""
        if moved_store.in_database("O06"):
            return moved_store.write()
        return contextlib.nullcontext()

    def _save(self, path, state):
        """Replace the journal with `state` in one step."""
        if not moved_store.in_database("O06"):
            datastore_mode.guard_store("O06", path)
            operational_state.write(path, state)
            return
        with moved_store.write() as tx:
            _CURSOR.put(tx, {"singleton": True, "event_id": state["cursor"]})
            stored = {(row["rule"], row["event_id"]): row["status"] for row in _INTENTS.rows(tx)}
            for row in state["pending"]:
                identity = (row["rule"], row["event_id"])
                status = stored.pop(identity, None)
                if status is None:
                    _INTENTS.add(tx, {key: row.get(key) for key in _FIELDS})
                elif status != row["status"]:
                    _INTENTS.change(tx, {"rule": identity[0], "event_id": identity[1]}, {"status": row["status"]})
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
        cfg = self.config_loader()
        actions = rules.configured_registry(cfg)
        return actions, rules.decode_rules(cfg.get("operational_rules", []), actions)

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
            pending = state["pending"]
            additions = []
            fingerprints = {rule.key: _fingerprint(rule) for rule in configured}
            seen = {(row["rule"], row["event_id"]) for row in pending}
            for event in result["events"]:
                if not cursor < event["id"] <= next_cursor:
                    raise ValueError("invalid rule event order")
                for intent in rules.matching(configured, actions, event):
                    identity = (intent.rule, intent.event_id)
                    if identity not in seen:
                        additions.append({**asdict(intent), "status": "pending",
                                          "definition": fingerprints[intent.rule],
                                          "event_digest": _event_fingerprint(event)})
                        seen.add(identity)
            if len(pending) + len(additions) > MAX_PENDING:
                raise ValueError("rule journal full; operator reconciliation required")
            self._save(path, {"version": 1, "cursor": next_cursor, "pending": pending + additions})
            return len(additions)

    def overview(self):
        """Bounded metadata for an already-authorized operator; omit arguments."""
        if demo.is_on():
            return {"pending": [], "available": False}
        with self._lock:
            state = self._load(self._path(), self._store().last_id)
            return {"available": True, "cursor": state["cursor"],
                    "pending": [{key: row[key] for key in ("rule", "action", "event_id", "status")}
                                for row in state["pending"]]}

    def reconcile(self, rule, event_id, *, authorize, audit):
        """Explicitly discard a terminal/ambiguous intent; never replay it.

        The operator must investigate the side effect externally before
        confirming this operation. The caller provides current authorization
        and durable audit acknowledgement. No API or CLI is granted by this.
        """
        if demo.is_on() or not self._dispatch_lock.acquire(blocking=False):
            return False
        try:
            with self._together(), self._lock:     # the audit event and the removal commit together
                path, store = self._path(), self._store()
                state = self._load(path, store.last_id())
                entry = next((row for row in state["pending"] if row["rule"] == rule
                              and row["event_id"] == event_id), None)
                if entry is None or entry["status"] not in ("claimed", "denied"):
                    return False
                intent = rules.Intent(entry["rule"], entry["action"],
                                      tuple(tuple(pair) for pair in entry["arguments"]), entry["event_id"])
                if authorize(intent) is not True or audit(intent, "discarded") is not True:
                    return False
                state["pending"].remove(entry)
                self._save(path, state)
                return True
        finally:
            self._dispatch_lock.release()

    def execute_one(self, *, authorize, execute, audit):
        if not self._dispatch_lock.acquire(blocking=False):
            return False
        try:
            return self._execute_one(authorize=authorize, execute=execute, audit=audit)
        finally:
            self._dispatch_lock.release()

    def _still_matches(self, entry, intent):
        actions, configured = self._rules()
        rule = next((r for r in configured if r.enabled and r.key == intent.rule), None)
        if rule is None or entry.get("definition") != _fingerprint(rule):
            return False
        event = self._store().get(intent.event_id)
        return (isinstance(event, dict) and entry.get("event_digest") == _event_fingerprint(event)
                and intent in rules.matching((rule,), actions, event))

    def _execute_one(self, *, authorize, execute, audit):
        """Explicit caller-provided current authorization, dispatch and audit.

        An action must still be registered and its originating rule unchanged.
        No automatic retry of ambiguous side effects. No credentials are stored.
        The owning module must supply callbacks and enforce its ordinary action
        permission and resource checks; this method is not an API route.
        """
        if demo.is_on():
            return False
        with self._together():          # the claim (or denial) and its audit event commit together
            with self._lock:
                path, store = self._path(), self._store()
                state = self._load(path, store.last_id())
                entry = next((row for row in state["pending"] if row["status"] == "pending"), None)
                if entry is None:
                    return False
                intent = rules.Intent(entry["rule"], entry["action"],
                                      tuple(tuple(pair) for pair in entry["arguments"]), entry["event_id"])
                permitted = not demo.is_on() and self._still_matches(entry, intent) and authorize(intent) is True
                entry["status"] = "claimed" if permitted else "denied"
                self._save(path, state)
            if not permitted:
                audit(intent, "denied")
                return False
            # Audit before dispatch; in the files a failure leaves a durable ambiguous claim.
            audit(intent, "claimed")
        # The audit write may block while the operator disables the rule or restores the event store.
        if demo.is_on() or not self._still_matches(entry, intent):
            audit(intent, "uncertain")
            return False
        self._guard(path)
        try:
            execute(intent)
        except Exception:
            audit(intent, "uncertain")
            raise
        with self._together():          # the completion audit and the removal commit together
            audit(intent, "completed")
            with self._lock:
                state = self._load(path, store.last_id())
                state["pending"] = [row for row in state["pending"]
                                    if not (row["rule"] == intent.rule and row["event_id"] == intent.event_id)]
                self._save(path, state)
        return True
