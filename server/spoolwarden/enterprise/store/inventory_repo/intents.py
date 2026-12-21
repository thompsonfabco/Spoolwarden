"""The saves whose tag is still to be linked (inventory.save_intent): the spool and its intent are one transaction, so a
repeated save finds its spool and another save cannot take the tag meanwhile."""
from __future__ import annotations

from spoolwarden.inventory_client import InventoryError

_COLUMNS = ("producer", "save_id", "request_digest", "spool_id", "spool_registered", "pending_uid", "keep_sealed",
            "link_state")  # what a lookup answers


def _select(tail: str):
    """A read of `_COLUMNS` from the intents; `tail` is this module's own text."""
    from psycopg import sql

    return sql.SQL("SELECT {} FROM inventory.save_intent {}").format(
        sql.SQL(", ").join(map(sql.Identifier, _COLUMNS)), sql.SQL(tail))


def add(cursor, intent: dict, spool_id: int, registered) -> None:
    """Record `intent` (installation, producer, save_id, uid, keep_sealed, digest) for the spool just made. The caller
    holds the write transaction, which a refusal rolls back together with the spool."""
    from psycopg import errors

    try:
        cursor.execute(
            "INSERT INTO inventory.save_intent (installation, producer, save_id, request_digest, dataset_generation,"
            " spool_id, spool_registered, pending_uid, keep_sealed) VALUES (%s, %s, %s, %s, 0, %s, %s, %s, %s)"
            " ON CONFLICT (installation, producer, save_id) DO NOTHING",
            (intent["installation"], intent["producer"], intent["save_id"], intent["digest"], spool_id,
             str(registered), intent["uid"], intent.get("keep_sealed") is True))
    except errors.UniqueViolation:      # the index of pending tags: another save waits for this one
        raise InventoryError("another save waits for this tag", status=409, body={"code": "tag_save_pending"}) from None
    if cursor.rowcount != 1:
        raise InventoryError("this save was another request", status=409)


def find(cursor, installation: str, *, producer=None, save_id=None, uid=None) -> dict | None:
    """The intent of one producer's save, or the pending one of a tag; None without one."""
    if uid is not None:
        where, values = "pending_uid = %s AND link_state = 'pending'", (uid,)
    elif producer is not None and save_id is not None:
        where, values = "producer = %s AND save_id = %s", (producer, save_id)
    else:
        raise InventoryError("name a save or a tag", status=422)
    cursor.execute(_select("WHERE installation = %s AND " + where), (installation, *values))
    row = cursor.fetchone()
    return None if row is None else dict(zip(_COLUMNS, row))


def left_over(cursor, installation: str, older_s: int) -> list[dict]:
    """The intents still pending `older_s` seconds after their spool was made, the oldest first."""
    cursor.execute(
        "SELECT producer, save_id, spool_id, pending_uid, to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI \"UTC\"')"
        " FROM inventory.save_intent WHERE installation = %s AND link_state = 'pending'"
        " AND created_at <= clock_timestamp() - make_interval(secs => %s) ORDER BY created_at", (installation, older_s))
    return [dict(zip(("producer", "save_id", "spool_id", "pending_uid", "at"), row)) for row in cursor.fetchall()]


def pending(cursor, installation: str) -> list[dict]:
    """Every intent whose tag is still to be linked, oldest first."""
    cursor.execute(_select("WHERE installation = %s AND link_state = 'pending' ORDER BY created_at"), (installation,))
    return [dict(zip(_COLUMNS, row)) for row in cursor.fetchall()]


def end(cursor, installation: str, producer: str, save_id: str, state: str) -> None:
    """Settle a pending intent. One that is settled already stays as it is, but for a "conflict" whose tag another
    process linked after it: that becomes "linked"."""
    cursor.execute(
        "UPDATE inventory.save_intent SET link_state = %s,"
        " linked_at = CASE WHEN %s = 'linked' THEN clock_timestamp() END"
        " WHERE installation = %s AND producer = %s AND save_id = %s"
        " AND (link_state = 'pending' OR (link_state = 'conflict' AND %s = 'linked'))",
        (state, state, installation, producer, save_id, state))
