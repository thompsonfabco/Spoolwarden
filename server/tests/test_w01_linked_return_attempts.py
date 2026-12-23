"""A linked return replays its own answer and excludes a second credit."""

import json
from urllib.parse import urlencode

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden.bridge import usage_ledger
from spoolwarden.enterprise.store.inventory_repo import receipts
from spoolwarden.inventory_client import InventoryError
from test_w01_t03_4 import pg  # noqa: F401
from test_w01_t03_6 import SERIAL, _entry, service  # noqa: F401


pytestmark = pytest.mark.datastore_legacy_split  # these tests need the temporary LEGACY_SPLIT record


def _snapshot(pg, stores):
    with pg.open() as repo, repo.connection.cursor() as cursor:
        cursor.execute("SELECT id, payload_json FROM inventory.spool ORDER BY id")
        stock = cursor.fetchall()
        cursor.execute(
            "SELECT source_kind, printer_id, id, spool_id, grams, state, attempt, undone_at, credit_state"
            " FROM inventory.usage_entry"
        )
        ledger = cursor.fetchall()
        cursor.execute(
            "SELECT installation, producer, operation_id, operation_kind, request_digest, reversed_operation_id,"
            " ledger_printer_id, ledger_entry_id, outcome, result_kind, result_id, response_status, response,"
            " created_at, completed_at, compacted_at, producer_binding, dataset_generation FROM inventory.receipt"
        )
        saved = {row[:3]: row[3:] for row in cursor.fetchall()}
    with stores["helper"].read.helper() as tx:
        tx.cur.execute(
            "SELECT id, kind, subject_type, subject_id, value_names, value_values"
            " FROM audit.event WHERE kind LIKE 'usage.%' ORDER BY id"
        )
        return stock, ledger, saved, tx.cur.fetchall()


def test_linked_return_replay_and_second_key(service, pg, moved_pg):  # noqa: F811
    entry = _entry(grams=3)
    eid = entry["id"]
    key, method, path, body = usage_ledger._debit(SERIAL, entry, None)
    reverse = path + "?" + urlencode({"reverses": key})
    credit = {"use_weight": -3}

    def send(operation, target, payload):
        return service.keyed(method, target, payload, {"Idempotency-Key": operation, "X-Spoolwarden-Producer": "hub"})

    def identity(operation):
        return "cutover-test", "local:hub", operation

    def check_receipt(row, kind, payload, original, answer):
        assert row[:9] == (kind, receipts.digest(path, payload, original), original, SERIAL, eid,
                           "committed", "spool", "1", 200)
        assert json.loads(row[9]) == answer
        created, completed, compacted, binding, generation = row[10:]
        assert created is not None and completed is not None
        assert (compacted, binding, generation) == (None, None, 0)

    initial, ledger, saved, facts = _snapshot(pg, moved_pg)
    assert not ledger and not saved and not facts
    assert [(i, s["used_weight"], s["remaining_weight"]) for i, s in initial] == [(1, 900, 100), (2, 900, 100)]

    def check_state(answer, remaining, kinds):
        snapshot = _snapshot(pg, moved_pg)
        stock, ledger, saved, facts = snapshot
        target, peer = stock
        assert peer == initial[1]
        assert (target[0], target[1]["used_weight"], target[1]["remaining_weight"]) == (1, 1000 - remaining, remaining)
        assert (answer["id"], answer["used_weight"], answer["remaining_weight"]) == (1, 1000 - remaining, remaining)
        row, = ledger
        assert row[:7] == ("bambu", SERIAL, eid, 1, 3, "confirmed", 1)
        assert [fact[1] for fact in facts] == kinds
        for _, _, subject, printer, names, values in facts:
            assert (subject, printer) == ("printer", SERIAL)
            data = dict(zip(names, values, strict=True))
            assert (data["printer"], data["entry"], data["spool"], float(data["grams"])) == (SERIAL, eid, "1", 3)
        return snapshot

    used = send(key, path, body)
    _, rows, debit, recorded = check_state(used, 97, ["usage.recorded"])
    assert rows[0][7:] == (None, None)
    assert set(debit) == {identity(key)}
    check_receipt(debit[identity(key)], "use", body, None, used)

    returned = send("U1", reverse, credit)
    committed = check_state(returned, 100, ["usage.recorded", "usage.undone"])
    _, rows, saved, facts = committed
    assert rows[0][7] is not None and rows[0][8] == "confirmed"
    assert facts[:1] == recorded
    assert set(saved) == {identity(key), identity("U1")}
    assert saved[identity(key)] == debit[identity(key)]
    check_receipt(saved[identity("U1")], "reversal", credit, key, returned)

    assert send("U1", reverse, credit) == returned
    assert _snapshot(pg, moved_pg) == committed
    # The return changed the spool since K1: a resend of K1 must answer as it did then, not with the spool as it is now.
    assert send(key, path, body) == used
    assert _snapshot(pg, moved_pg) == committed
    with pytest.raises(InventoryError) as refused:
        send("U2", reverse, credit)
    assert refused.value.status == 409 and not refused.value.unsure
    # The receipt's one-reversal-per-use key refuses first and sends no code; the row's `undone_at` check behind it
    # would answer `already_undone`.
    assert "code" not in refused.value.body
    assert _snapshot(pg, moved_pg) == committed
