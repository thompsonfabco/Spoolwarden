"""ENTERPRISE_PG: the Hub's keyed writes to the native service. Each is kept before it is sent; one with no answer
stays pending and is sent again under the same key, which the service's receipt answers without a second effect."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from .. import moved_store
from ..inventory_client import InventoryClient, InventoryError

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
