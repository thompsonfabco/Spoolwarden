"""ENTERPRISE_PG: the Hub's keyed writes to the native service. Each is kept before it is sent; one with no answer
stays pending and is sent again under the same key, which the service's receipt answers without a second effect."""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlencode

from .. import demo, moved_store
from ..enterprise.store.errors import StoreUnavailable
from ..inventory_client import InventoryClient, InventoryError

PRODUCER = "hub"                        # the producer name of the Hub's own requests
_REFUSALS = (400, 403, 404, 405, 409, 413, 415, 422)    # answers that prove nothing was written
_KEY = re.compile(r"[!-~]{1,200}")      # a key that can be sent in a header as it is
_GONE = 410                             # done before; the answer is no longer kept
log = logging.getLogger(__name__)       # the outbox's logger


def _service() -> InventoryClient:
    from ..inventory_backends import NATIVE_URL

    return InventoryClient(NATIVE_URL)


def _settle(producer: str, operation_id: str, state: str) -> None:
    from ..enterprise.store.inventory_repo import outbox

    with moved_store.write() as tx:
        outbox.settle(tx.cur, producer, operation_id, state)


def _target(path: str) -> str:
    """What a request's order matters within: its spool."""
    parts = path.split("?")[0].split("/")
    return "/".join(parts[:2]) if parts[0] == "spool" and len(parts) > 1 else path


def _queue(dataset_id: str) -> list[tuple]:
    """The unanswered requests, oldest first (a write transaction: only the writer's role reads the outbox)."""
    from ..enterprise.store.inventory_repo import outbox

    with moved_store.write() as tx:
        return outbox.pending(tx.cur, dataset_id)


def _refuse_demo(*, kept: bool = False) -> None:
    """Nothing is sent or marked while the demo answers. Once the request is `kept` this is no refusal: it stays
    pending and may have been written, so it must not read as "nothing was done"."""
    if demo.is_on():
        raise InventoryError("the demo keeps no inventory requests", status=503 if kept else 409, unsure=kept)


def _deliver(producer: str, operation_id: str, method: str, path: str, body):
    _refuse_demo(kept=True)     # here too: the demo may be switched on while older requests are being sent
    headers = {"Idempotency-Key": operation_id, "X-Spoolwarden-Producer": producer}
    try:
        answer = _service().keyed(method, path, body, headers)
    except InventoryError as exc:
        _refuse_demo(kept=True)     # a refusal the demo gave says nothing about the real spool
        if exc.status in _REFUSALS or exc.status == _GONE:
            _settle(producer, operation_id, "confirmed" if exc.status == _GONE else "refused")
        raise
    _refuse_demo(kept=True)     # an answer the demo gave confirms nothing
    try:
        _settle(producer, operation_id, "confirmed")
    except StoreUnavailable:        # the write is done: it stays pending, and the same key answers it again
        log.warning("an answered inventory request could not be marked as done")
    return answer


def send(operation_id: str, method: str, path: str, body: dict, *, dataset_id: str, reverses: str | None = None):
    """Keep the request, then send it after the older unanswered ones of its spool. The answer of the first time when
    it was done before."""
    from ..enterprise.store.inventory_repo import outbox, receipts

    _refuse_demo()
    if not _KEY.fullmatch(operation_id):
        raise InventoryError("invalid idempotency key", status=422)
    if reverses is not None:
        path = f"{path}?{urlencode({'reverses': reverses})}"
    row = {"operation_id": operation_id, "producer": PRODUCER, "method": method, "path": path,
           "request_body": json.dumps(body, allow_nan=False), "dataset_id": dataset_id,
           "request_digest": receipts.digest(f"{method} {path}", body)}
    with moved_store.write() as tx:
        kept = outbox.add(tx.cur, row)
    if kept[0] != row["request_digest"]:
        raise InventoryError("this key was another request", status=409)
    if kept[1] != dataset_id:       # the same request, kept before the inventory was restored or replaced
        raise InventoryError("this request was kept for another inventory and is not sent", status=409,
                             body={"code": "outbox_other_dataset"})
    for producer, older, verb, where, text in _queue(dataset_id):
        if (producer, older) == (PRODUCER, operation_id):
            break
        if _target(where) != _target(path):
            continue
        try:
            _deliver(producer, older, verb, where, json.loads(text))
        except InventoryError as exc:
            if exc.status not in _REFUSALS and exc.status != _GONE:
                raise InventoryError("an earlier request for this spool has no answer yet", status=503,
                                     unsure=True) from exc
    return _deliver(PRODUCER, operation_id, method, path, body)


def resend_pending(dataset_id: str) -> int:
    """Send again what has no answer, oldest first, for this inventory only: a request for another one stays pending,
    unsent. One that gets no clear answer holds back the later ones of its spool. The number answered now."""
    if demo.is_on():
        return 0
    done = 0
    held: set[str] = set()      # the spools with an older request still open
    for producer, operation_id, method, path, body in _queue(dataset_id):
        if _target(path) in held:
            continue
        try:
            _deliver(producer, operation_id, method, path, json.loads(body))
        except InventoryError as exc:
            if exc.status in (None, 503):
                break       # the service cannot answer now
            if exc.status not in _REFUSALS and exc.status != _GONE:
                held.add(_target(path))
                continue
        done += 1
    return done
