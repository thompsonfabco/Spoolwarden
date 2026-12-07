"""Scoped, read-only production storage. Call with an existing sealed ReadHandle.user transaction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class PrivateEvent:
    event_id: UUID  # Immutable domain identity.
    event_epoch: UUID  # Restore-aware stream identity.
    stream_sequence: int  # Position inside this epoch.
    kind: str  # Reviewed private event kind.
    occurred_at: datetime  # Time the reported fact occurred.
    payload: dict  # Already filtered by the caller's sealed database context.


class EventCursorResetRequired(ValueError):
    """The authorized reader must take a new snapshot before resuming the stream."""


class PrivateEventPage(list[PrivateEvent]):
    """A bounded read; even an empty page has a continuation for the next poll."""

    def __init__(self, events, cursor):
        super().__init__(events)
        self.cursor = cursor


def _private_event_page(tx, cursor, limit, epoch=None):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("invalid production event page size")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 140):
        raise EventCursorResetRequired("invalid production event cursor")
    tx.cur.execute("SELECT v_self.production_event_page(%s,%s,%s)", (cursor, limit, epoch))
    result = tx.cur.fetchone()[0]
    if result["outcome"] == "reset":
        raise EventCursorResetRequired("production event scope changed; take a new snapshot")
    return result


def events_after(tx, epoch: UUID, sequence: int | str, limit: int = 100) -> PrivateEventPage:
    """Resume with the returned page.cursor, including after an empty scan window."""
    if not isinstance(epoch, UUID) or type(sequence) not in (int, str):
        raise ValueError("invalid production event cursor")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("invalid production event page size")
    cursor = sequence if isinstance(sequence, str) else None
    if type(sequence) is int and sequence < 0:
        raise ValueError("invalid production event cursor")
    if type(sequence) is int and sequence > 0:
        # A historical dense position has no private index key. Resolve only a bounded first page.
        if sequence > 200:
            raise EventCursorResetRequired("take a new snapshot for this legacy position")
        prefix = _private_event_page(tx, None, sequence, epoch)
        if prefix["outcome"] == "denied":
            return PrivateEventPage([], None)
        if len(prefix["events"]) != sequence:
            raise EventCursorResetRequired("take a new snapshot for this legacy position")
        cursor = prefix["cursor"]
    result = _private_event_page(tx, cursor, limit, epoch)
    if result["outcome"] == "denied":
        return PrivateEventPage([], None)
    previous = int(cursor.split(".", 1)[0]) if cursor else 0
    return PrivateEventPage([
        PrivateEvent(UUID(item["id"]), epoch, previous + index, item["kind"],
                     datetime.fromisoformat(item["at"]), item["data"])
        for index, item in enumerate(result["events"], 1)
    ], result["cursor"])


def _job(row):
    return {"id": str(row[0]), "artifact_id": str(row[1]), "created_at": row[2].isoformat()}


def jobs_page(tx, offset=0, limit=50, *, status=None):
    if status is not None:
        tx.cur.execute("SELECT ctx.production_jobs_queue(%s,%s,%s)", (status, offset, limit))
        return tx.cur.fetchone()[0]
    tx.cur.execute("SELECT count(*) FROM v_self.production_job")
    total = tx.cur.fetchone()[0]
    tx.cur.execute("SELECT job_id,artifact_id,created_at FROM v_self.production_job "
                   "ORDER BY created_at,job_id LIMIT %s OFFSET %s", (limit, offset))
    return {"jobs": [_job(row) for row in tx.cur.fetchall()], "count": total}


def job_metadata(tx, job_id):
    tx.cur.execute("SELECT job_id,artifact_id,created_at FROM v_self.production_job WHERE job_id=%s", (job_id,))
    row = tx.cur.fetchone()
    return _job(row) if row else None


def artifact_metadata(tx, artifact_id):
    tx.cur.execute("SELECT artifact_id,byte_length,created_at FROM v_self.production_artifact WHERE artifact_id=%s",
                   (artifact_id,))
    row = tx.cur.fetchone()
    return {"id": str(row[0]), "bytes": row[1], "created_at": row[2].isoformat()} if row else None


def artifact_blob_status(tx, artifact_id) -> str | None:
    tx.cur.execute("SELECT ctx.production_artifact_blob_status(%s)", (artifact_id,))
    return tx.cur.fetchone()[0]


def can_download(tx, artifact_id):
    tx.cur.execute("SELECT ctx.production_may_download(%s)", (artifact_id,))
    return tx.cur.fetchone()[0]


def open_artifact(tx, artifact_id):
    tx.cur.execute("SELECT digest,byte_length FROM api.production_open_artifact(%s)", (artifact_id,))
    return tx.cur.fetchone()


def event_page(tx, cursor, limit):
    from ..errors import PermissionDenied

    result = _private_event_page(tx, cursor, limit)
    if result["outcome"] == "denied":
        raise PermissionDenied("production event access denied")
    if result["outcome"] != "ok":
        raise EventCursorResetRequired("production event scope changed")
    return {"cursor": result["cursor"], "events": result["events"]}
