"""AT03-8: a fault after booking Undo rolls back stock, row, receipt and audit row together."""
from urllib.parse import urlencode

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden.bridge import usage_ledger
from spoolwarden.enterprise.store.inventory_repo import usage
from spoolwarden.inventory_client import InventoryError
from test_w01_t03_4 import pg  # noqa: F401
from test_w01_t03_6 import SERIAL, _entry, service  # noqa: F401


pytestmark = pytest.mark.datastore_legacy_split  # these tests need the temporary LEGACY_SPLIT record


def test_undo_fault_before_receipt_commit(service, pg, moved_pg, monkeypatch):  # noqa: F811
    entry = _entry(grams=3)
    eid = entry["id"]
    debit = usage_ledger.use_key(SERIAL, eid)
    undo = usage_ledger.undo_key(SERIAL, eid)
    path = "spool/1/use?" + urlencode({"reverses": debit})

    def reverse():
        return service.keyed("PUT", path, {"use_weight": -3},
                             {"Idempotency-Key": undo, "X-Spoolwarden-Producer": "hub"})

    def evidence(cursor):
        cursor.execute(
            "SELECT state, grams, undone_at, credit_state FROM inventory.usage_entry"
            " WHERE printer_id = %s AND id = %s", (SERIAL, eid),
        )
        [row] = cursor.fetchall()
        cursor.execute(
            "SELECT operation_id, operation_kind, reversed_operation_id, ledger_printer_id, ledger_entry_id"
            " FROM inventory.receipt WHERE installation = %s AND producer = %s"
            " AND (operation_id IN (%s, %s) OR reversed_operation_id = %s) ORDER BY operation_kind",
            ("cutover-test", "local:hub", debit, undo, debit),
        )
        return row, cursor.fetchall()

    def committed():
        with pg.open() as repo, repo.connection.cursor() as cursor:
            return evidence(cursor)

    def audited():
        with moved_pg["helper"].read.helper() as tx:
            tx.cur.execute("SELECT id, kind FROM audit.event WHERE kind LIKE 'usage.%' ORDER BY id")
            return tx.cur.fetchall()

    opening = service.get("spool/1")
    peer = service.get("spool/2")
    assert opening["remaining_weight"] == peer["remaining_weight"] == 100
    assert usage_ledger.debit(SERIAL, entry)["remaining_weight"] == 97
    spent = service.get("spool/1")
    assert (spent["used_weight"], spent["remaining_weight"]) == (903, 97)
    [original] = usage_ledger.find(eid)
    use_link = (debit, "use", None, SERIAL, eid)
    links = [(undo, "reversal", debit, SERIAL, eid), use_link]
    before = committed()
    assert before == (("confirmed", 3, None, None), [use_link])
    recorded = audited()
    assert [kind for _, kind in recorded] == ["usage.recorded"]
    real = usage.given_back
    attempts = []

    def fail_once(cursor, claim, row):
        real(cursor, claim, row)
        (state, grams, when, credit), receipts = evidence(cursor)
        assert (state, grams, credit) == ("confirmed", 3, "confirmed")
        assert when is not None and receipts == links
        attempts.append(when)
        if len(attempts) == 1:
            raise InventoryError("after given_back", 409, {"code": "undo_commit_fault"})

    monkeypatch.setattr(usage, "given_back", fail_once)
    with pytest.raises(InventoryError) as caught:
        reverse()
    assert caught.value.status == 409 and caught.value.body["code"] == "undo_commit_fault"
    assert len(attempts) == 1
    assert committed() == before
    assert audited() == recorded
    assert usage_ledger.find(eid) == [original]
    assert service.get("spool/1") == spent and service.get("spool/2") == peer

    answer = reverse()
    assert len(attempts) == 2
    restored = service.get("spool/1")
    assert (answer["id"], answer["used_weight"], answer["remaining_weight"]) == (1, 900, 100)
    assert restored == answer and service.get("spool/2") == peer
    after = committed()
    assert after == (("confirmed", 3, attempts[1], "confirmed"), links)
    undone = audited()
    assert undone[:1] == recorded and [kind for _, kind in undone] == ["usage.recorded", "usage.undone"]
    [credited] = usage_ledger.find(eid)
    assert credited["undone_at"] is not None and credited["credit_state"] == "confirmed"

    assert reverse() == answer
    assert len(attempts) == 2 and committed() == after
    assert audited() == undone
    assert usage_ledger.find(eid) == [credited]
    assert service.get("spool/1") == restored and service.get("spool/2") == peer
