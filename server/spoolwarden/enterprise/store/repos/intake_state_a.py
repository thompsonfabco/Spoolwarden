"""Intake stores in PostgreSQL (schema `intake`): read stamps (S10), imported orders (S12), failed reads (S13),
reads not saved yet (S14) and the intake history (S15). Every function takes the transaction from
`spoolwarden.moved_store`."""
from __future__ import annotations

from typing import Any, Iterable

from . import forms
from .intake_state_b import clean

_ORDERS = forms.Records("intake.order_line", ("id",))  # S12
_FAILED = forms.Records("intake.failed_read", ("read_id",))  # S13
_FAILED_PHOTOS = forms.Records("intake.failed_read_photo", ("read_id", "n"))  # S13 photos
_PENDING = forms.Records("intake.pending_read", ("read_id",), json_columns=("body",))  # S14
_PENDING_PHOTOS = forms.Records("intake.pending_read_photo", ("read_id", "n"))  # S14 photos
_HISTORY = forms.Records("intake.history_record", ("record_id",), json_columns=("body",))  # S15
_HISTORY_PHOTOS = forms.Records("intake.history_photo", ("record_id", "n"))  # S15 photos


def _time(tx: Any, epoch: float) -> Any:
    tx.cur.execute("SELECT to_timestamp(%s)", (epoch,))
    return tx.cur.fetchone()[0]


# ---------------------------------------------------------------- S10 read stamps (times are epoch seconds)

def stamps_since(tx: Any, after: float) -> int:
    """The reads taken after `after`."""
    tx.cur.execute("SELECT count(*) FROM intake.read_stamp WHERE taken_at > to_timestamp(%s)", (after,))
    return tx.cur.fetchone()[0]


def add_stamp(tx: Any, now: float, ticket_hash: str, device: str | None) -> None:
    tx.cur.execute("INSERT INTO intake.read_stamp (taken_at, ticket_hash, device) VALUES (to_timestamp(%s), %s, %s)",
                   (now, ticket_hash, device))


def drop_stamps(tx: Any, until: float) -> None:
    """Delete the stamps taken at or before `until`."""
    tx.cur.execute("DELETE FROM intake.read_stamp WHERE taken_at <= to_timestamp(%s)", (until,))


def refund_stamp(tx: Any, ticket_hash: str, device: str | None, live_from: float) -> bool:
    """Delete the stamp of this ticket and device, if it was taken at or after `live_from`; True when it was there."""
    tx.cur.execute("DELETE FROM intake.read_stamp WHERE ticket_hash = %s AND device IS NOT DISTINCT FROM %s"
                   " AND taken_at >= to_timestamp(%s)", (ticket_hash, device, live_from))
    return tx.cur.rowcount > 0


# ---------------------------------------------------------------- S12 imported orders

def order_rows(tx: Any) -> list[dict]:
    """Every order line, in the order it was added."""
    return _ORDERS.rows(tx, order=("seq",))


def add_order(tx: Any, row: dict) -> None:
    _ORDERS.add(tx, clean(row))


def clear_orders(tx: Any) -> None:
    _ORDERS.delete(tx, {})


# ---------------------------------------------------------------- S13 failed reads (`holder`: hub or web)

def keep_failed(tx: Any, holder: str, read_id: str, images: list[bytes], hint: str, tag_uid: str | None) -> None:
    """Keep a failed read and its photos (numbered from 0). Kept again, it keeps its first time."""
    _FAILED.put(tx, clean({"read_id": read_id, "holder": holder, "hint": hint, "tag_uid": tag_uid}))
    _FAILED_PHOTOS.delete(tx, {"read_id": read_id})
    for n, data in enumerate(images):
        _FAILED_PHOTOS.add(tx, {"read_id": read_id, "holder": holder, "n": n, "jpeg": data})


def failed_read(tx: Any, holder: str, read_id: str) -> tuple[dict, list[bytes]] | None:
    """`({hint, tag_uid}, photos)` of a kept read, or None."""
    rows = _FAILED.rows(tx, {"read_id": read_id, "holder": holder})
    if not rows:
        return None
    photos = _FAILED_PHOTOS.rows(tx, {"read_id": read_id}, order=("n",))
    return {"hint": rows[0]["hint"], "tag_uid": rows[0]["tag_uid"]}, [bytes(p["jpeg"]) for p in photos]


def forget_failed(tx: Any, holder: str, read_id: str) -> None:
    _FAILED.delete(tx, {"read_id": read_id, "holder": holder})  # the photos go with it (cascade)


def sweep_failed(tx: Any, holder: str, cutoff: float) -> None:
    tx.cur.execute("DELETE FROM intake.failed_read WHERE holder = %s AND created_at < to_timestamp(%s)",
                   (holder, cutoff))


# ---------------------------------------------------------------- S14 reads not saved yet (photos numbered from 1)

def stash(tx: Any, read_id: str, body: dict, images: list[bytes], now: float) -> None:
    _PENDING.put(tx, {"read_id": read_id, "body": clean(body), "created_at": _time(tx, now)})
    _PENDING_PHOTOS.delete(tx, {"read_id": read_id})
    for n, data in enumerate(images, 1):
        _PENDING_PHOTOS.add(tx, {"read_id": read_id, "n": n, "jpeg": data})


def pending(tx: Any, read_id: str, *, lock: bool = False) -> tuple[dict, list[bytes]] | None:
    """`(body, photos)` of a read set aside, or None."""
    row = _PENDING.get(tx, read_id, lock=lock)     # a read-only transaction takes no row lock
    if row is None:
        return None
    photos = _PENDING_PHOTOS.rows(tx, {"read_id": read_id}, order=("n",))
    return row["body"], [bytes(p["jpeg"]) for p in photos]


def drop_pending(tx: Any, read_id: str) -> None:
    _PENDING.delete(tx, {"read_id": read_id})


def sweep_pending(tx: Any, cutoff: float) -> None:
    tx.cur.execute("DELETE FROM intake.pending_read WHERE created_at < to_timestamp(%s)", (cutoff,))


# ---------------------------------------------------------------- S15 history

def record(tx: Any, record_id: str) -> dict | None:
    row = _HISTORY.get(tx, record_id)
    return None if row is None else row["body"]


def publish(tx: Any, rec: dict, images: list[bytes], now: float) -> None:
    """A new record and its photos, listed from `now`. A record with its id already there is a ConstraintViolation."""
    _HISTORY.add(tx, {"record_id": rec["id"], "published_at": _time(tx, now), "save_key": rec.get("save"),
                      "version": rec.get("version", 0), "body": clean(rec)})
    for n, data in enumerate(images, 1):
        _HISTORY_PHOTOS.add(tx, {"record_id": rec["id"], "n": n, "jpeg": data})


def save_record(tx: Any, rec: dict, now: float) -> None:
    """Store a changed record; one pruned meanwhile is made again, without photos."""
    if not _HISTORY.change(tx, {"record_id": rec["id"]}, {"body": clean(rec), "version": rec["version"]}):
        publish(tx, rec, [], now)


def record_ids(tx: Any) -> list[str]:
    """Newest first."""
    tx.cur.execute("SELECT record_id FROM intake.history_record ORDER BY published_at DESC, record_id DESC")
    return [row[0] for row in tx.cur.fetchall()]


def delete_records(tx: Any, record_ids_gone: Iterable[str]) -> None:
    for rid in record_ids_gone:
        _HISTORY.delete(tx, {"record_id": rid})  # the photos go with it (cascade)


def photo_numbers(tx: Any, owner_id: str, *, set_aside: bool = False) -> list[int]:
    """The photo numbers of a record, or of a read set aside."""
    table, column = (_PENDING_PHOTOS, "read_id") if set_aside else (_HISTORY_PHOTOS, "record_id")
    return [row["n"] for row in table.rows(tx, {column: owner_id}, order=("n",))]


def photo(tx: Any, owner_id: str, n: int, *, set_aside: bool = False) -> bytes | None:
    table = _PENDING_PHOTOS if set_aside else _HISTORY_PHOTOS
    row = table.get(tx, owner_id, n)
    return None if row is None else bytes(row["jpeg"])


def photo_bytes(tx: Any) -> int:
    """The size of all history photos."""
    tx.cur.execute("SELECT coalesce(sum(octet_length(jpeg)), 0) FROM intake.history_photo")
    return int(tx.cur.fetchone()[0])
