"""The receipts of keyed inventory writes (inventory.receipt): a request sent again under its key gives the first answer
and writes nothing. Claim, effect and receipt are one transaction, so a committed effect always has its receipt."""
from __future__ import annotations

import hashlib
import json
import time
from typing import NamedTuple

from spoolwarden.inventory_client import InventoryError

from . import usage


REPORT_KEEP_DAYS = 30      # a keyless printer report keeps its answer this long; its key stays
REPORT_KEY = "^report-[0-9a-f]{32}$"   # the key the listener makes for a report that sends none
COMPACT_EVERY = 3600.0     # seconds between two compactions by one process
COMPACT_BATCH = 500        # rows one compaction changes, so a report's transaction stays short
_compacted_at = [None]     # when this process last compacted (time.monotonic), None before the first


class Claim(NamedTuple):
    """One keyed request."""

    installation: str           # the cutover the receipt belongs to
    producer: str               # who asked, as <namespace>:<principal>
    operation_id: str           # the producer's key
    kind: str                   # "use", "reversal", "create_spool" and so on
    target: str                 # the path asked for
    body: object                # the request's JSON body
    reverses: str | None = None     # the operation id this one gives back


def _number(value):
    """3 and 3.0 are one quantity."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {name: _number(item) for name, item in value.items()}
    return [_number(item) for item in value] if isinstance(value, list) else value


def digest(target: str, body, reverses: str | None = None) -> str:
    text = json.dumps([target, _number(body), reverses], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _check_reversal(cursor, claim: Claim) -> None:
    """A credit gives back exactly one committed debit of the same spool by the same producer. A use with a ledger row is
    checked against that row by the route (`usage.check_reversal`): its digest also covers the row's fields."""
    from .usage import reversed_row

    if reversed_row(cursor, claim) is not None:
        return
    cursor.execute("SELECT request_digest FROM inventory.receipt WHERE installation = %s AND producer = %s"
                   " AND operation_id = %s AND operation_kind = 'use'",
                   (claim.installation, claim.producer, claim.reverses))
    row = cursor.fetchone()
    body = claim.body if isinstance(claim.body, dict) else {}
    debit = {name: -value for name, value in body.items() if type(value) in (int, float)}
    if row is None or len(debit) != len(body) or row[0] != digest(claim.target, debit):
        raise InventoryError("this reversal does not match a recorded use", status=409)


def compact_reports(cursor, installation: str) -> int:
    """Drop the stored answer of keyless printer reports older than REPORT_KEEP_DAYS (D470.4). The receipt and its key
    stay, so the report is never applied twice. The number of rows changed, at most COMPACT_BATCH."""
    cursor.execute(
        "UPDATE inventory.receipt SET response = '', compacted_at = clock_timestamp() WHERE ctid = ANY(ARRAY("
        "SELECT ctid FROM inventory.receipt WHERE installation = %s AND compacted_at IS NULL AND operation_id ~ %s"
        " AND created_at < clock_timestamp() - make_interval(days => %s) LIMIT %s FOR UPDATE SKIP LOCKED))",
        (installation, REPORT_KEY, REPORT_KEEP_DAYS, COMPACT_BATCH))
    return cursor.rowcount


def _compact_now_and_then(cursor, installation: str) -> None:
    now = time.monotonic()
    if _compacted_at[0] is None or now - _compacted_at[0] >= COMPACT_EVERY:
        if compact_reports(cursor, installation) < COMPACT_BATCH:    # a full batch: the next report goes on
            _compacted_at[0] = now


def once(cursor, claim: Claim, apply):
    """`apply()` under the key, or the recorded answer of the first time. The caller holds the write transaction."""
    key = (claim.installation, claim.producer, claim.operation_id)
    asked = digest(claim.target, claim.body, claim.reverses)
    # The key is taken first: a second writer of it waits here for the first to end and then reads its row.
    cursor.execute(
        "INSERT INTO inventory.receipt (installation, producer, operation_id, operation_kind, request_digest,"
        " dataset_generation, outcome, reversed_operation_id) VALUES (%s, %s, %s, %s, %s, 0, 'committed', %s)"
        " ON CONFLICT DO NOTHING", (*key, claim.kind, asked, claim.reverses))
    if cursor.rowcount != 1:
        cursor.execute("SELECT request_digest, response FROM inventory.receipt"
                       " WHERE installation = %s AND producer = %s AND operation_id = %s", key)
        row = cursor.fetchone()
        if row is None:         # the key is free, so it is the debit that has its reversal already
            raise InventoryError("this use was given back already", status=409)
        if row[0] != asked:
            raise InventoryError("this key was another request", status=409)
        if not row[1]:
            raise InventoryError("this request was done; its answer is no longer kept", status=410,
                                 body={"code": "receipt_answer_gone"})
        return json.loads(row[1])
    if claim.reverses is not None:
        _check_reversal(cursor, claim)     # a refusal rolls the key back with the transaction
    if claim.producer.startswith("moonraker:"):     # reports are what makes the table grow
        _compact_now_and_then(cursor, claim.installation)
    use = claim.kind == "use"   # a debit: its ledger and audit rows follow in this transaction (`usage.after_use`)
    before = usage.used_before(cursor, claim) if use else None
    answer = apply()
    if use:
        usage.after_use(cursor, claim, before, answer)
    cursor.execute(
        "UPDATE inventory.receipt SET result_kind = %s, result_id = %s, response_status = 200, response = %s,"
        " completed_at = clock_timestamp() WHERE installation = %s AND producer = %s AND operation_id = %s",
        (claim.target.split("/")[0], str(answer.get("id", "")), json.dumps(answer, allow_nan=False), *key))
    return answer
