"""T03-6 (AT03-8): Hub and Klipper usage is recorded by the native service in one transaction with the debit, the
receipt, the ledger row and the audit row, so one use counts once; with its controls. Also the print-management usage
cutover in ENTERPRISE_PG (AT03-11's part of it)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import uuid

import pytest
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import datastore_mode, native_inventory_service as nis, status
from spoolwarden.bridge import settlement, usage, usage_ledger
from spoolwarden.bridge.klipper import usage as kusage
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory
from spoolwarden.plugins.print_management import usage_cutover
from test_w01_t03_4 import pg  # noqa: F401  (fixture)

DATASET = "a" * 64      # the inventory the Hub's kept requests are for
SERIAL = "01P00A000000001"     # a Bambu printer
AT = "2026-12-21T10:00:00Z"    # when the test's prints ended


class Bridge:
    """The native service as `outbox` and `usage_ledger` reach it, through the app instead of the loopback port.
    `lose`: how many of the next keyed answers are lost after the service has written."""

    def __init__(self, client, base):
        self.client, self.base, self.lose = client, base, 0     # the app, its API base, answers still to lose

    def _answer(self, response):
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise InventoryError(response.text, status=response.status_code, body=body if isinstance(body, dict) else {})
        return response.json()

    def keyed(self, method, path, body, headers):
        answer = self._answer(self.client.request(method, self.base + path, json=body, headers=headers))
        if self.lose:
            self.lose -= 1
            raise InventoryError("the answer was lost", status=None, unsure=True)
        return answer

    def get(self, path):
        return self._answer(self.client.get(self.base + path))


@pytest.fixture
def service(pg, moved_pg, tmp_path, monkeypatch, inventory_api):  # noqa: F811
    """The native service on PostgreSQL with spools 1 and 2 (100 g left, 1.75 mm PLA at 1.24 g/cm3), reached by the
    Hub's outbox and ledger reads; gives the bridge."""
    with pg.open() as repo:
        inventory = NativeInventory(repo)
        inventory.create_filament({"name": "PLA", "weight": 1000, "density": 1.24, "diameter": 1.75})
        for _ in range(2):
            inventory.create_spool({"filament_id": 1, "remaining_weight": 100})
    monkeypatch.setattr(nis, "_installation", lambda: "cutover-test")
    monkeypatch.setattr(usage_ledger, "_dataset", lambda: DATASET)
    monkeypatch.setattr(kusage.registry, "load", lambda: {})
    monkeypatch.setattr(kusage, "RETRY_S", 0.0)
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=pg), base_url="http://localhost") as client:
        bridge = Bridge(client, inventory_api)
        monkeypatch.setattr(outbox, "_service", lambda: bridge)
        monkeypatch.setattr(usage_ledger, "_client", lambda: bridge)
        yield bridge
    kusage._unsaved.clear()
    kusage._waiting.clear()


def _left(bridge, spool=1):
    return bridge.get(f"spool/{spool}")["remaining_weight"]


def _count(pg_role_conn, statement, *values):
    return pg_role_conn("postgres", autocommit=True).execute(statement, values).fetchone()[0]


def _entry(grams=3.0, spool=1, **more):
    return {"id": uuid.uuid4().hex, "at": AT, "job": "cube", "grams": grams, "spool_id": spool, "slot": "A1",
            "observe": False, "printer_name": "P1S", "outcome": "finished", **more}


def _restart():
    """What a stop of the Hub loses: every print it was settling, kept only in its memory."""
    settlement._active.clear()


# --------------------------------------------------------------------------------- Bambu settlement through the Hub

def test_a_debit_its_row_audit_and_receipt_are_one_and_a_repeat_bills_nothing(service, pg_role_conn):
    entry = _entry()
    for _ in range(3):      # the printer's event again, then the same request after a restart
        assert usage_ledger.debit(SERIAL, entry)["id"] == 1
    assert _left(service) == 97
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = %s AND state = 'confirmed'"
                  " AND grams = 3", entry["id"]) == 1
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.receipt WHERE operation_id = %s"
                  " AND ledger_entry_id = %s", usage_ledger.use_key(SERIAL, entry["id"]), entry["id"]) == 1
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.recorded'"
                  " AND %s = ANY(value_values)", entry["id"]) == 1


def test_a_lost_answer_is_resent_at_the_next_start_and_bills_once(service, pg_role_conn):
    entry = _entry()
    service.lose = 1
    with pytest.raises(InventoryError):
        usage_ledger.debit(SERIAL, entry)
    assert outbox.resend_pending(DATASET) == 1 and outbox.resend_pending(DATASET) == 0
    assert _left(service) == 97
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = %s", entry["id"]) == 1


def test_two_workers_with_one_row_bill_once(service, pg_role_conn):
    entry = _entry()
    with ThreadPoolExecutor(max_workers=4) as pool:
        answers = list(pool.map(lambda _: usage_ledger.debit(SERIAL, entry), range(4)))
    assert all(a == answers[0] for a in answers) and _left(service) == 97
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.recorded'"
                  " AND %s = ANY(value_values)", entry["id"]) == 1


def _plan(*rows):
    plan = {"v": settlement.VERSION, "print_id": uuid.uuid4().hex, "serial": SERIAL, "job": "cube",
            "outcome": "finished", "pct": 100.0, "at": AT, "run": None, "printer_name": "P1S"}
    settlement.working(plan)
    for grams, send in rows:
        entry = _entry(grams) if send else _entry(None, None)
        del entry["id"]     # as the Hub's own rows (usage.py): `make_row` gives the entry its row's id
        settlement.make_row(plan, entry, send=send, used_before=0, material="PLA")
    return plan


def test_a_settlement_interrupted_between_allocations_resumes_once(service, pg_role_conn, monkeypatch):
    plan = _plan((3.0, True), (2.0, True), (None, False))
    real = usage_ledger.debit
    calls = []      # the debits sent before the stop

    def stop_after_first(printer, entry, **kw):
        calls.append(entry["id"])
        if len(calls) == 2:
            raise InventoryError("the Hub stopped", status=None, unsure=True)     # never sent
        return real(printer, entry, **kw)

    monkeypatch.setattr(usage_ledger, "debit", stop_after_first)
    try:
        settlement.run_plan(SERIAL, plan, None)
    finally:
        settlement.finished(plan)
    monkeypatch.setattr(usage_ledger, "debit", real)
    _restart()
    assert outbox.resend_pending(DATASET) == 1       # only the unfinished allocation goes, once
    assert outbox.resend_pending(DATASET) == 0
    assert _left(service) == 95
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE print_id = %s",
                  plan["print_id"]) == 3
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.recorded'"
                  " AND %s = ANY(value_values)", SERIAL) == 2


def test_a_stop_before_any_send_leaves_the_kept_rows_to_the_next_start(service, pg_role_conn):
    plan = _plan((3.0, True), (None, False))
    settlement._store(SERIAL, plan)     # kept, then the Hub stops
    settlement.finished(plan)
    _restart()
    assert outbox.resend_pending(DATASET) == 2
    assert _left(service) == 97
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE print_id = %s",
                  plan["print_id"]) == 2


def test_the_hub_lists_and_undoes_through_the_service(service, pg_role_conn, monkeypatch):
    entry = _entry(at=usage._iso(usage._now()))
    usage_ledger.debit(SERIAL, entry)
    listed = usage.entries(SERIAL, 7)
    assert [e["id"] for e in listed] == [entry["id"]] and not listed[0]["undone"]
    assert usage.undo(entry["id"], None)["undone"] is True
    assert _left(service) == 100
    with pytest.raises(usage.AlreadyUndone):
        usage.undo(entry["id"], None)
    assert _left(service) == 100 and usage.known_entry(entry["id"])


def test_a_length_is_given_back_with_the_grams_its_row_recorded(service, pg):  # noqa: F811
    key = usage_ledger.use_key(SERIAL, "l" * 32)
    row = {"source_kind": "bambu", "printer_id": SERIAL, "id": "l" * 32, "at": AT, "spool_id": 1}
    headers = {"Idempotency-Key": key, "X-Spoolwarden-Producer": "hub"}
    used = service.keyed("PUT", "spool/1/use", {"use_length": 1000, "usage": row}, headers)
    taken = 100 - used["remaining_weight"]
    with pg.open() as repo:             # the density changes after the use
        NativeInventory(repo).update_filament(1, {"density": 2.5})
    back = service.keyed("PUT", f"spool/1/use?reverses={key}", {"use_length": -1000},
                         {**headers, "Idempotency-Key": usage_ledger.undo_key(SERIAL, "l" * 32)})
    assert taken > 0 and back["remaining_weight"] == pytest.approx(100)


# --------------------------------------------------------------------------------- Klipper job log

def _job(job_id, start, status="completed"):
    return {"job_id": job_id, "filename": f"part-{job_id}.gcode", "status": status, "start_time": start,
            "end_time": start + 60, "filament_used": 500.0, "metadata": {"filament_total": 500.0,
                                                                       "filament_weight_total": 1.5}}


class History:
    """A printer's Moonraker history."""

    def __init__(self, *jobs):
        self.jobs = list(jobs)      # oldest first

    def history_since(self, since, limit=100):
        return [j for j in self.jobs if j["start_time"] >= since][:limit]


def test_a_refused_klipper_job_is_taken_up_from_the_marker_once_and_never_billed(service, pg_role_conn, monkeypatch):
    first, second = _job("7", 1_800_000_000), _job("8", 1_800_000_100)
    assert kusage.record("ender", first, None, client=History(first))["id"] == "k-7"
    real = kusage._send
    monkeypatch.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
    assert kusage.record("ender", second, None, client=History(first, second)) is None
    assert kusage.is_waiting("ender") and kusage.counts() == (0, 0, 1)
    monkeypatch.setattr(kusage, "_send", real)
    assert usage_ledger.marker("ender")["id"] == "k-7"
    assert kusage.catch_up("ender", History(first, second)) is True
    assert kusage.catch_up("ender", History(first, second)) is True     # again: nothing new
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE printer_id = 'ender'") == 2
    assert usage_ledger.marker("ender")["id"] == "k-8"
    assert (_left(service), _left(service, 2)) == (100, 100)     # Moonraker deducted; the Hub never bills


def test_a_history_that_does_not_reach_the_marker_leaves_the_printer_waiting(service, pg_role_conn):
    kusage.record("ender", _job("7", 1_800_000_000), None)
    kusage._waiting.add("ender")
    assert kusage.catch_up("ender", History(_job("9", 1_800_000_200))) is False      # a gap: job 8 is gone
    assert kusage.is_waiting("ender")
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE printer_id = 'ender'") == 1


def test_printers_with_the_same_job_id_do_not_collide(service, pg_role_conn):
    for printer in ("ender", "voron"):
        kusage.record(printer, _job("7", 1_800_000_000), None)
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = 'k-7'") == 2


def test_a_job_without_an_id_is_counted_in_checks_and_not_recorded(service, pg_role_conn):
    assert kusage.record("ender", _job("", 1_800_000_000), None) is None
    assert kusage.counts() == (1, 0, 0)
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry") == 0
    keys = {row.key for row in status.klipper_usage_rows()}
    assert keys == {status.KLIPPER_USAGE_KEY}


def test_the_checks_texts_are_on_every_interface():
    """The row's texts in the three languages, the web strings and the Android strings (the phone shows the row from
    GET /api/hub, the Setup console and the CLI from the same status rows)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    keys = ("check_klipper_unidentified", "check_klipper_unidentified_fix", "check_klipper_waiting",
            "check_klipper_waiting_fix")
    for language in ("en", "de", "ru"):
        texts = json.loads((root / "strings" / f"{language}.json").read_text(encoding="utf-8"))
        assert all(texts.get(key) for key in keys)
    for path in ("strings/strings.js", "server/spoolwarden/shared_static/strings.js",
                 "android/app/src/main/res/values/strings.xml"):
        text = (root / path).read_text(encoding="utf-8")
        assert all(key in text for key in keys)


# --------------------------------------------------------------------------------- the printer report, and controls

def test_a_printers_keyed_use_keeps_its_receipt_and_an_uncounted_audit_fact(service, pg, pg_role_conn):  # noqa: F811
    """D470.2: a printer report is no counted entry (no ledger row, no usage.recorded); its receipt and `usage.reported`
    stay, under the address while the Hub has not named the printer at it."""
    from spoolwarden.enterprise.store.inventory_repo.receipts import Claim

    claim = Claim("cutover-test", "moonraker:10.0.0.5", "report-1", "use", "spool/2/use", {"use_weight": 4})
    with pg.open() as repo:
        repo.receipted(claim, lambda: NativeInventory(repo).record_usage(2, 4))
    assert _left(service, 2) == 96
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry") == 0
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.recorded'") == 0
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.reported'"
                  " AND 'r-report-1' = ANY(value_values) AND subject_id = '10.0.0.5'") == 1
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.receipt WHERE operation_id = 'report-1'") == 1


def test_a_plain_keyed_use_keeps_no_row(service, pg_role_conn):
    """Control: a keyed use of the Hub without a ledger row is served as before (T03-3), with no row and no audit."""
    service.keyed("PUT", "spool/1/use", {"use_weight": 2}, {"Idempotency-Key": "K1", "X-Spoolwarden-Producer": "hub"})
    assert _left(service) == 98
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry") == 0


def test_the_hub_writes_nothing_in_the_inventory_schema(pg_role_conn):
    import psycopg

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        pg_role_conn("sw_service_w", autocommit=True).execute(
            "INSERT INTO inventory.usage_entry (source_kind, printer_id, id, month) VALUES ('moonraker', 'p', 'k-1', '2026-12')")


def test_the_file_modes_keep_the_files(monkeypatch):
    """Control: HOME and LEGACY_SPLIT keep the usage files; nothing goes to the ledger."""
    for mode in (datastore_mode.HOME, datastore_mode.LEGACY_SPLIT):
        monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None, mode=mode: datastore_mode.ModeState(mode))
        assert not usage_ledger.active()


# --------------------------------------------------------------------------------- usage cutover (AT03-11)

def _capture(inventory):
    """(the lists the inventory gives, the quiesced capture of it). A capture holds the stored records, as
    `import_inventory` took them in; a list adds the lengths it works out from the weights (inventory_database
    `_document`), which a native write never stores."""
    lists = {"vendors": inventory.list_vendors(), "filaments": inventory.list_filaments(),
             "spools": inventory.list_spools(archived=True)}
    capture = json.loads(json.dumps(lists))
    for spool in capture["spools"]:
        spool.pop("used_length", None)
        spool.pop("remaining_length", None)
    return lists, capture


def test_the_usage_cutover_reads_postgresql_and_guards_no_file(service, pg, monkeypatch):  # noqa: F811
    with pg.open() as repo:
        lists, capture = _capture(NativeInventory(repo))
    guarded = []        # the guard calls made
    monkeypatch.setattr(datastore_mode, "guard_store", lambda code, *a, **kw: (
        guarded.append(code), datastore_mode.ModeState(datastore_mode.LEGACY_SPLIT))[1])
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("a SQLite file was opened"))
    assert usage_cutover._database_lists(capture) == lists
    planted = json.loads(json.dumps(capture))
    planted["spools"][0]["remaining_weight"] = 1
    with pytest.raises(ValueError):
        usage_cutover._database_lists(planted)
    assert usage_cutover._writer_store(None) == nis._database_identity()
    assert "I01" not in guarded
