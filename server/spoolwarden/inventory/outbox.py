"""ENTERPRISE_PG: the Hub's keyed writes to the native service. Each is kept before it is sent; one with no answer
stays pending and is sent again under the same key, which the service's receipt answers without a second effect."""
from __future__ import annotations

import json
import logging
from urllib.parse import urlencode

from .. import moved_store
from ..inventory_client import InventoryClient, InventoryError

log = logging.getLogger(__name__)    # the outbox's logger
PRODUCER = "hub"                        # the producer name of the Hub's own requests
_REFUSALS = (400, 404, 409, 422)        # answers that prove nothing was written


def _service() -> InventoryClient:
    from ..inventory_backends import NATIVE_URL

    return InventoryClient(NATIVE_URL)


def _settle(producer: str, operation_id: str, state: str) -> None:
    from ..enterprise.store.inventory_repo import outbox

    with moved_store.write() as tx:
        outbox.settle(tx.cur, producer, operation_id, state)


def _deliver(producer: str, operation_id: str, method: str, path: str, body):
    headers = {"Idempotency-Key": operation_id, "X-Spoolwarden-Producer": producer}
    try:
        answer = _service().keyed(method, path, body, headers)
    except InventoryError as exc:
        if exc.status in _REFUSALS:
            _settle(producer, operation_id, "refused")
        raise
    _settle(producer, operation_id, "confirmed")
    return answer


def send(operation_id: str, method: str, path: str, body: dict, *, dataset_id: str, reverses: str | None = None):
    """Keep the request, then send it. The answer of the first time when it was done before."""
    from ..enterprise.store.inventory_repo import outbox, receipts

    if reverses is not None:
        path = f"{path}?{urlencode({'reverses': reverses})}"
    row = {"operation_id": operation_id, "producer": PRODUCER, "method": method, "path": path,
           "request_body": json.dumps(body, allow_nan=False), "dataset_id": dataset_id,
           "request_digest": receipts.digest(f"{method} {path}", body)}
    with moved_store.write() as tx:
        kept = outbox.add(tx.cur, row)
    if kept != row["request_digest"]:
        raise InventoryError("this key was another request", status=409)
    return _deliver(PRODUCER, operation_id, method, path, body)


def not_sent_count() -> int:
    """How many requests were not sent because the inventory was restored, and are not marked as seen. 0 where the
    Hub keeps no requests."""
    if not moved_store.in_database("I01"):
        return 0
    from ..enterprise.store.inventory_repo import outbox

    with moved_store.read() as tx:
        return outbox.not_sent_count(tx.cur)


def mark_seen() -> None:
    from ..enterprise.store.inventory_repo import outbox

    if moved_store.in_database("I01"):
        with moved_store.write() as tx:
            outbox.mark_seen(tx.cur)


def at_start(cfg: dict) -> None:
    """At the Hub's start: set aside what was kept for another inventory, then send what has no answer. A database or
    service that is away leaves everything as it is, for the next start."""
    try:
        if cfg.get("inventory_backend") != "native" or not moved_store.in_database("I01"):
            return
        from ..enterprise.store.inventory_repo import outbox
        from ..inventory_identity import authority_id

        current = authority_id(cfg)
        with moved_store.write() as tx:
            outbox.set_aside(tx.cur, current)
        resend_pending(current)
    except Exception as exc:    # the Hub starts whatever this finds
        log.warning("kept inventory requests were not looked at (%s)", type(exc).__name__)


def resend_pending(dataset_id: str) -> int:
    """Send again what has no answer, for this inventory only: a request for another one stays pending, unsent.
    The number answered now."""
    from ..enterprise.store.inventory_repo import outbox

    with moved_store.read() as tx:
        rows = outbox.pending(tx.cur, dataset_id)
    done = 0
    for producer, operation_id, method, path, body in rows:
        try:
            _deliver(producer, operation_id, method, path, json.loads(body))
        except InventoryError as exc:
            if exc.status not in _REFUSALS:
                break       # the service cannot answer now: keep the order
        done += 1
    return done
