"""A refusal after linking a fresh debit must roll back the whole transaction."""

import json

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden.bridge import usage_ledger
from spoolwarden.enterprise.store.inventory_repo import usage
from spoolwarden.inventory_client import InventoryError
from test_w01_t03_4 import pg  # noqa: F401
from test_w01_t03_6 import SERIAL, _entry, service  # noqa: F401


pytestmark = pytest.mark.datastore_legacy_split  # these tests need the temporary LEGACY_SPLIT record


def _inventory(cursor):
    cursor.execute("SELECT id, payload_json FROM inventory.spool ORDER BY id")
    stock = cursor.fetchall()
    cursor.execute(
        "SELECT printer_id, id, spool_id, grams, state, attempt, undone_at, credit_state FROM inventory.usage_entry"
    )
    rows = cursor.fetchall()
    cursor.execute(
        "SELECT installation, producer, operation_id, operation_kind, ledger_printer_id, ledger_entry_id,"
        " reversed_operation_id, result_kind, result_id, response_status, response, completed_at, outcome,"
        " request_digest, created_at FROM inventory.receipt"
    )
    return stock, rows, cursor.fetchall()


def _committed(pg, stores):
    with pg.open() as repo, repo.connection.cursor() as cursor:
        stock, rows, receipts = _inventory(cursor)
    with stores["helper"].read.helper() as tx:
        tx.cur.execute(
            "SELECT id, kind, subject_type, subject_id, value_names, value_values"
            " FROM audit.event WHERE kind LIKE 'usage.%' ORDER BY id"
        )
        return stock, rows, receipts, tx.cur.fetchall()


def test_fresh_linked_debit_rolls_back_before_answer(service, pg, moved_pg, monkeypatch):  # noqa: F811
    entry = _entry(grams=3)
    eid = entry["id"]
    key, method, path, body = usage_ledger._debit(SERIAL, entry, None)
    headers = {"Idempotency-Key": key, "X-Spoolwarden-Producer": "hub"}

    def send():
        return service.keyed(method, path, body, headers)

    initial = _committed(pg, moved_pg)
    assert initial[1:] == ([], [], [])
    assert [(i, s["used_weight"], s["remaining_weight"]) for i, s in initial[0]] == [(1, 900, 100), (2, 900, 100)]
    link = ("cutover-test", "local:hub", key, "use", SERIAL, eid, None)

    def check_debit(stock, rows, receipts):
        target, peer = stock
        assert peer == initial[0][1]
        assert (target[0], target[1]["used_weight"], target[1]["remaining_weight"]) == (1, 903, 97)
        assert rows == [(SERIAL, eid, 1, 3, "confirmed", 1, None, None)]
        receipt, = receipts
        assert receipt[:7] == link
        return receipt

    real = usage.debited
    attempts = []

    def refuse_after_link(cursor, claim, row, grams):
        real(cursor, claim, row, grams)
        provisional = check_debit(*_inventory(cursor))
        assert provisional[7:12] == (None, None, None, None, None)
        attempts.append(claim.operation_id)
        raise InventoryError("after linked debit", 409, {"code": "linked_debit_fault"})

    with monkeypatch.context() as fault:
        fault.setattr(usage, "debited", refuse_after_link)
        with pytest.raises(InventoryError) as caught:
            send()
    assert caught.value.status == 409 and not caught.value.unsure
    assert caught.value.body["code"] == "linked_debit_fault"
    assert attempts == [key]
    assert _committed(pg, moved_pg) == initial

    answer = send()
    assert (answer["id"], answer["used_weight"], answer["remaining_weight"]) == (1, 903, 97)
    committed = _committed(pg, moved_pg)
    receipt = check_debit(*committed[:3])
    assert receipt[7:10] == ("spool", "1", 200)
    assert json.loads(receipt[10]) == answer == service.get("spool/1")
    assert receipt[11] is not None and receipt[12] == "committed"
    fact, = committed[3]
    assert fact[1:4] == ("usage.recorded", "printer", SERIAL)
    data = dict(zip(fact[4], fact[5], strict=True))
    assert (data["printer"], data["entry"], data["spool"], float(data["grams"])) == (SERIAL, eid, "1", 3)

    assert send() == answer
    assert _committed(pg, moved_pg) == committed
