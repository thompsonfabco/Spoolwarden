"""Webhook rules (O20) and their delivery outbox (O21) in PostgreSQL: `delivery.webhook_rule`,
`delivery.webhook_delivery` and the signing keys in `ops.sealed_secret` under O20 (migration 0055). Each rule's
position in the event log (the last event id it has been queued up to) is its `position` column (migration 0066), so
it is durable and moves in the same transaction as the deliveries it queues.

Used by `spoolwarden.webhooks` in ENTERPRISE_PG only. Every function takes the transaction of
`spoolwarden.moved_store.read()` or `write()`. A delivery is claimed with a lease in one short transaction, sent with
no transaction open, and its result recorded in another, only while the claim is still the one that sent it."""
from __future__ import annotations

from typing import Any

from . import forms

RULE_LIMIT = 32  # most enabled rules at once (the cap of the file store)
LIST_LIMIT = 100  # rows shown by the settings view, newest first
LEASE_SECONDS = 120  # how long a claimed delivery waits before another worker may take it again

RULES = forms.Records("delivery.webhook_rule", ("id",))  # O20 rules, without their keys
DELIVERIES = forms.Records("delivery.webhook_delivery", ("id",))  # O21 outbox
KEYS = forms.Sealed("O20")  # signing key of each rule, keyed by rule id


def lock_rules(tx: Any) -> None:
    """Serialise rule changes (count and insert of the 32 cap) until the transaction ends. The service role has no
    advisory locks; this lock mode conflicts with itself and with row writes on the rules, but not with readers or
    with the foreign-key checks of a delivery insert."""
    tx.cur.execute("LOCK TABLE delivery.webhook_rule IN SHARE ROW EXCLUSIVE MODE")


def rule(tx: Any, rid: str, *, lock: bool = False) -> dict[str, Any] | None:
    return RULES.get(tx, rid, lock=lock)


def enabled_count(tx: Any) -> int:
    tx.cur.execute("SELECT count(*) FROM delivery.webhook_rule WHERE enabled")
    return tx.cur.fetchone()[0]


def save_rule(tx: Any, row: dict[str, Any], key: str, *, actor: str) -> None:
    """Insert or replace a rule (it keeps its list position) and seal its new signing key."""
    RULES.put(tx, row)
    KEYS.put(tx, row["id"], key, actor=actor)


def signing_key(tx: Any, rid: str) -> str | None:
    return KEYS.get(tx, rid)


def position(tx: Any, rid: str) -> int | None:
    """The last event id rule `rid` has been queued up to; None for a rule saved before positions were kept."""
    tx.cur.execute("SELECT position FROM delivery.webhook_rule WHERE id = %s", (rid,))
    row = tx.cur.fetchone()
    return None if row is None or row[0] is None else int(row[0])


def set_position(tx: Any, rid: str, event_id: int) -> None:
    """Move rule `rid` to event id `event_id`, in the caller's transaction (with the deliveries it queued)."""
    tx.cur.execute("UPDATE delivery.webhook_rule SET position = %s WHERE id = %s", (int(event_id), rid))


def disable_rule(tx: Any, rid: str) -> None:
    tx.cur.execute("UPDATE delivery.webhook_rule SET enabled = false, version = version + 1 WHERE id = %s", (rid,))


def disabled_ids(tx: Any) -> list[str]:
    tx.cur.execute("SELECT id FROM delivery.webhook_rule WHERE NOT enabled")
    return [str(row[0]) for row in tx.cur.fetchall()]


def revoke_pending(tx: Any, rid: str | None = None) -> int:
    """Stop the unsent deliveries of one rule (all rules: None). A claim in flight then cannot record its result."""
    tx.cur.execute("UPDATE delivery.webhook_delivery SET state = 'revoked' WHERE state IN ('ready', 'sending')"
                   " AND (%s::text IS NULL OR rule = %s)", (rid, rid))
    return tx.cur.rowcount


def disarm(tx: Any) -> None:
    """What `webhooks.disarm_snapshot` does to a restored file store: disable every rule and stop unsent deliveries.
    For the PostgreSQL restore steps to call; not wired here."""
    tx.cur.execute("UPDATE delivery.webhook_rule SET enabled = false, version = version + 1 WHERE enabled")
    revoke_pending(tx)


def enabled_rules(tx: Any) -> list[dict[str, Any]]:
    return RULES.rows(tx, {"enabled": True}, order=("seq",))


def add_delivery(tx: Any, row: dict[str, Any]) -> bool:
    """Queue one delivery, due now. Its id is derived from rule and event, so a second enqueue of the same event for
    the same rule adds nothing. True when a row was added."""
    columns = ("id", "rule", "version", "event_id", "kind", "stamp", "fingerprint")
    tx.cur.execute(
        "INSERT INTO delivery.webhook_delivery (id, rule, version, event_id, kind, stamp, fingerprint, state, attempts,"
        " due) VALUES (%s, %s, %s, %s, %s, %s, %s, 'ready', 0, now()) ON CONFLICT (id) DO NOTHING",
        [row[c] for c in columns])
    return tx.cur.rowcount == 1


def take_due(tx: Any) -> dict[str, Any] | None:
    """The next due delivery, ready or with a lapsed lease, locked for this transaction; another worker skips it.
    The row keeps the state it had (`state`), which decides a lapsed last attempt."""
    tx.cur.execute("SELECT * FROM delivery.webhook_delivery WHERE state IN ('ready', 'sending') AND due <= now()"
                   " ORDER BY due, seq LIMIT 1 FOR UPDATE SKIP LOCKED")
    rows = forms.Records._rows(tx.cur)
    return rows[0] if rows else None


def lease(tx: Any, did: str, attempts: int) -> None:
    """Mark a taken delivery as being sent (attempt `attempts`), leased for LEASE_SECONDS."""
    tx.cur.execute("UPDATE delivery.webhook_delivery SET state = 'sending', attempts = %s,"
                   " due = now() + make_interval(secs => %s) WHERE id = %s", (attempts, LEASE_SECONDS, did))


def finish(tx: Any, did: str, state: str, delay: float, *, attempts: int | None = None) -> bool:
    """Set the outcome and the next due time. With `attempts`, only while the row is still the claim that sent
    (state 'sending' at that attempt): a revoked or re-claimed delivery is not revived. True when written."""
    statement = ("UPDATE delivery.webhook_delivery SET state = %s, due = now() + make_interval(secs => %s)"
                 " WHERE id = %s")
    values: list[Any] = [state, delay, did]
    if attempts is not None:
        statement += " AND state = 'sending' AND attempts = %s"
        values.append(attempts)
    tx.cur.execute(statement, values)
    return tx.cur.rowcount == 1


def still_claimed(tx: Any, did: str, attempts: int, rid: str, version: int) -> bool:
    """True when the delivery is still this claim and its rule is still enabled at the same version: checked just
    before the send, so a revoke or rule change made after the claim stops it."""
    tx.cur.execute("SELECT 1 FROM delivery.webhook_delivery d JOIN delivery.webhook_rule r ON r.id = d.rule"
                   " WHERE d.id = %s AND d.state = 'sending' AND d.attempts = %s AND r.id = %s AND r.version = %s"
                   " AND r.enabled", (did, attempts, rid, version))
    return tx.cur.fetchone() is not None


def listing(tx: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(rules, deliveries) for the settings view, newest first, at most LIST_LIMIT each; no keys."""
    tx.cur.execute("SELECT id, version, url, private_ip, kinds, enabled FROM delivery.webhook_rule"
                   " ORDER BY seq DESC LIMIT %s", (LIST_LIMIT,))
    rules = forms.Records._rows(tx.cur)
    tx.cur.execute("SELECT id, rule, kind, attempts, state FROM delivery.webhook_delivery ORDER BY seq DESC LIMIT %s",
                   (LIST_LIMIT,))
    return rules, forms.Records._rows(tx.cur)
