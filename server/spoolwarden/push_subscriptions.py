"""The phones' push subscriptions (O16, C34) in ENTERPRISE_PG, kept by the Hub for the web unit.

The web unit's database role cannot write and the web unit holds no master key, so in ENTERPRISE_PG it asks the Hub
for each change (`api/routes_push.py`, the web unit's pairing only) and keeps nothing itself. One row of
`delivery.push_subscription` per subscription (the endpoint's digest, the order added, language and delivery state);
the endpoint and its keys are sealed in `ops.sealed_secret` under O16, opened here only. HOME and LEGACY_SPLIT keep
`push.xml` (`web/push.Store`), whose rules this class keeps: it is that class with its file swapped for one
transaction per call, under a lock that serialises the read, the change and the write (the 10-phone cap included).

Owners: a subscription a signed-in person makes records their user id (`owner_user_id`). A store made for a person
(`person=` a user id) sees and changes only that person's rows and rows without an owner (made before sign-in was on),
which the first change makes theirs. A row of someone else is never read into it, written over or removed, though it
still counts toward the cap. The one exception: subscribing with that row's endpoint and both its keys moves it to the
person doing so, with fresh preferences and one event (the phone changed hands; only its browser holds the keys).
`person=None` (a Hub without sign-in, or the web unit's own sender) sees every row, as
today.

A sealed row that cannot be opened is skipped with a log line, so a single damaged row can be subscribed again; when
two or more rows fail and none opens (the key, not the rows), the error is raised. Another person's damaged row
cannot be taken over: the keys that prove the phone cannot be read."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from . import datastore_mode, moved_store
from .enterprise.store.repos import forms
from .web import push

log = logging.getLogger(__name__)  # this module's log

CODE = "O16"  # guard-list code of the subscriptions (C34, the keys, rides with it)
ROWS = forms.Records("delivery.push_subscription", ("endpoint_sha256",), json_columns=("delivery",))  # one per phone
SEALED = forms.Sealed(CODE)  # endpoint and keys, keyed by the endpoint's digest
# One change at a time. A table lock: the service role has no advisory locks
LOCK_SQL = "LOCK TABLE delivery.push_subscription IN SHARE ROW EXCLUSIVE MODE"


def digest(endpoint: str) -> str:
    """The row key of a subscription: sha256 of its endpoint, hex."""
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()


class _Transaction:
    """`with store.lock:` as `push.Store` writes it: one write transaction holding the subscriptions' lock."""

    def __init__(self, owner: "HubSubscriptions") -> None:
        self.owner = owner  # the store whose calls run inside
        self.stack: contextlib.ExitStack | None = None  # the open transaction

    def __enter__(self) -> None:
        stack = contextlib.ExitStack()
        try:
            tx = stack.enter_context(moved_store.write())
            tx.cur.execute(LOCK_SQL)
            if self.owner.check is not None:
                self.owner.check(tx)    # the caller's pairing and session, read in this transaction (T05-3)
        except BaseException:
            stack.close()
            raise
        self.stack, self.owner._tx = stack, tx

    def __exit__(self, *exc) -> bool:
        stack, self.stack = self.stack, None
        try:
            return bool(stack.__exit__(*exc))
        finally:
            self.owner._tx, self.owner._seen = None, {}


class HubSubscriptions(push.Store):
    """`push.Store` over the database. Make one for each request; `actor` is who changed a sealed row. `check(tx)`,
    when given, runs first in every transaction and raises when the caller may no longer change these rows."""

    def __init__(self, actor: str, person: str | None = None,
                 check: Callable[[Any], None] | None = None) -> None:    # no file: push.Store.__init__ not called
        self.path = None  # no file in this mode
        self.legacy = None  # no push.json to convert
        self._mem, self._bad = None, False  # push.Store's file states, never set here
        self.actor = actor  # recorded as updated_by on sealed rows
        self.lock = _Transaction(self)  # one transaction per call
        self._tx = None  # the open transaction, inside `lock`
        self._seen: dict = {}  # the subscriptions as read in this transaction
        self.person = person  # the signed-in person this store is for; None: every row
        self._others: dict[str, str] = {}  # other people's rows read in this transaction: endpoint digest -> owner id
        self._unowned: set[str] = set()  # digests of rows without an owner, read in this transaction
        self.check = check  # the caller's right, checked again inside each transaction; None: none to check

    def _guard(self) -> None:
        datastore_mode.guard_store(CODE, backend="postgresql")    # refuses in every mode but ENTERPRISE_PG

    def _load(self) -> dict:
        self._guard()
        from .enterprise.secrets_store import SecretsError
        out: dict = {}
        self._others, self._unowned = {}, set()
        bad: list[Exception] = []  # why each unreadable row did not open
        for row in ROWS.rows(self._tx, order=("seq",)):
            if row["owner_user_id"] is None:
                self._unowned.add(row["endpoint_sha256"])
            elif self.person is not None and row["owner_user_id"] != self.person:
                self._others[row["endpoint_sha256"]] = row["owner_user_id"]
                continue
            try:
                raw = SEALED.get(self._tx, row["endpoint_sha256"])
            except SecretsError as e:
                bad.append(e)
                log.warning("push subscription %s cannot be opened; skipped", row["endpoint_sha256"][:12])
                continue
            if raw is None:
                log.warning("push subscription %s has no sealed endpoint; skipped", row["endpoint_sha256"][:12])
                continue
            info = json.loads(raw)
            created = row["created_at"]
            sub = {"info": {"endpoint": info["endpoint"], "keys": {"p256dh": info["keys"]["p256dh"],
                                                                     "auth": info["keys"]["auth"]}},
                   "created": created.timestamp() if created is not None else 0.0, "lang": row["lang"]}
            if row["delivery"]:
                sub["delivery"] = row["delivery"]
            out[info["endpoint"]] = sub
        if len(bad) > 1 and not out:
            raise bad[-1]    # nothing opens (the key, not one row): never an empty list
        self._seen = copy.deepcopy(out)
        return out

    def _holds_keys(self, endpoint: str, keys: dict) -> bool:
        """True when `keys` are those stored for `endpoint`. A stored row that cannot be opened matches nothing."""
        from .enterprise.secrets_store import SecretsError
        try:
            raw = SEALED.get(self._tx, digest(endpoint))
        except SecretsError:
            return False
        if raw is None:
            return False
        stored = json.loads(raw)["keys"]
        return (stored["p256dh"], stored["auth"]) == (keys.get("p256dh"), keys.get("auth"))

    def _save(self, subs: dict) -> None:
        self._guard()
        tx = self._tx
        fresh = subs.keys() - self._seen.keys()
        moved = [ep for ep in fresh if digest(ep) in self._others]    # other people's rows being subscribed again
        if not all(self._holds_keys(ep, subs[ep]["info"]["keys"]) for ep in moved):
            raise ValueError("Subscription is unavailable.")    # not that phone's browser: not reached, not taken over
        if fresh and len(subs) + len(self._others) - len(moved) > push.MAX_SUBS:
            raise ValueError(f"too many subscribed phones ({push.MAX_SUBS}); unsubscribe one first")
        for ep in self._seen.keys() - subs.keys():
            ROWS.delete(tx, {"endpoint_sha256": digest(ep)})
            SEALED.delete(tx, digest(ep))
        for ep in moved:
            tx.event("settings.changed", {"type": "device", "id": digest(ep)[:12], "name": "phone notifications"},
                     {"type": "user", "id": self.person, "name": self.person},
                     {"group": "Notifications",
                      "changes": f"A phone's notifications moved from user {self._others[digest(ep)]} to the signed-in person."})
        for ep, sub in subs.items():
            old = self._seen.get(ep)
            if old == sub:
                continue
            key = digest(ep)
            row = {"endpoint_sha256": key, "lang": sub.get("lang"), "delivery": sub.get("delivery") or None,
                   "created_at": datetime.fromtimestamp(float(sub.get("created") or 0), timezone.utc)}
            if self.person is not None and (old is None or key in self._unowned):
                row["owner_user_id"] = self.person      # made or first changed by this person; an owned row keeps its owner
            ROWS.put(tx, row)
            if old is None or old["info"] != sub["info"]:
                SEALED.put(tx, key, json.dumps(sub["info"], separators=(",", ":")), actor=self.actor)
        self._seen = copy.deepcopy(subs)
