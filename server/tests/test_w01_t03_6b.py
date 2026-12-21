"""T03-6 rework (D468.4, D470, D472): the Hub's usage state over a restart in ENTERPRISE_PG (migration 0071), a usage
entry's `why` and `earlier` (0069), a printer report counted once, the Klipper catch-up after a real outage, the owner's
word on an unclear debit, removed printers in the analytics, the activity-audit switch on the inventory service's
audit rows, and the built-in inventory's production enrolment and its renewal after a restore from PostgreSQL alone."""
from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import uuid

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import analytics, datastore_mode, native_inventory_service as nis
from spoolwarden.bridge import last_print, settlement, usage, usage_ledger, usage_state
from spoolwarden.bridge.klipper import usage as kusage
from spoolwarden.enterprise.store.inventory_repo import hub_state
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory
from spoolwarden.plugins.print_management import usage_cutover
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t03_6 import (AT, DATASET, SERIAL, History, _count, _entry, _job, _left, _plan, _restart,  # noqa: F401
                            service)

KLIPPER = "ender"       # a Klipper printer of the Hub


def _forget_process():
    """What a stop of the Hub loses besides `_restart`: the Klipper state this process held."""
    _restart()
    kusage._waiting.clear()
    kusage._unsaved.clear()
    last_print._notes.clear()


# --------------------------------------------------------------------------------- 0071: the Hub's state over a restart

def test_a_plan_is_in_the_hubs_table_from_begin_and_a_stop_before_its_amounts_is_reported(service, pg_role_conn,
                                                                                          monkeypatch):
    """H3: `begin` stores the ended print before anything is worked out; after a stop it is told as interrupted."""
    monkeypatch.setattr(settlement.registry, "load", lambda: {})
    plan = settlement.begin(SERIAL, {"subtask": "cube", "outcome": "finished"}, 100.0)
    assert _count(pg_role_conn, "SELECT count(*) FROM ops.hub_usage_state WHERE kind = 'plan' AND name = %s",
                  plan["print_id"]) == 1
    _forget_process()
    assert [p["print_id"] for _, p in settlement._all_plans()] == [plan["print_id"]]
    settlement.recover(None)
    assert _count(pg_role_conn, "SELECT count(*) FROM ops.hub_usage_state WHERE kind = 'plan'") == 0
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = %s AND error = %s",
                  plan["print_id"], usage.INTERRUPTED) == 1


def test_a_row_that_waits_for_the_owner_survives_a_restart(service):
    plan = _plan((3.0, True))
    plan["rows"][0].update(state=settlement.UNCERTAIN, why=settlement.OTHER_SPOOL)
    settlement._save(SERIAL, plan)
    settlement.finished(plan)
    _forget_process()
    shown = settlement.waiting(SERIAL)
    assert [e.get("why") for e in shown] == [settlement.OTHER_SPOOL] and shown[0]["attempt"] == 0


def test_the_last_print_note_survives_a_restart(service):
    """H3: a print reported again after a restart is known as the last one, not billed as a new print."""
    note = last_print.LastPrint(SERIAL)
    note._note({"job": "cube", "plate": 1, "task_id": "", "subtask_id": ""}, settled=True, print_id="p1")
    _forget_process()
    again = last_print.LastPrint(SERIAL)
    again.refresh()
    assert again._known["print_id"] == "p1" and again._known["settled"] is True


def test_an_unreadable_note_stays_unread_so_the_owner_is_asked(service, monkeypatch):
    def down(*a, **kw):
        raise OSError("the database does not answer")

    monkeypatch.setattr(usage_state, "get", down)
    note = last_print.LastPrint(SERIAL)
    note.refresh()
    assert note._is_read is False       # never "nothing known": `_again` answers UNSURE for an unread note


def test_klipper_counters_and_waiting_are_kept_for_a_restart_and_the_cli(service, monkeypatch):
    monkeypatch.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
    kusage.record(KLIPPER, _job("", 1_800_000_000), None)
    kusage.record(KLIPPER, _job("8", 1_800_000_100), None)
    _forget_process()
    assert kusage.counts() == (1, 0, 1) and kusage.is_waiting(KLIPPER)
    assert usage_state.klipper_counters()[KLIPPER]["start"] == {"job": "8", "started": 1_800_000_100}


def test_the_inventory_service_reads_only_the_addresses(service, pg_role_conn):
    usage_state.put(hub_state.PLAN, SERIAL, "p1", {"v": 1})
    usage_state.replace_addresses({"10.0.0.5": KLIPPER})
    with pg_role_conn("sw_inventory_w") as conn:
        kinds = {r[0] for r in conn.execute("SELECT kind FROM ops.hub_usage_state").fetchall()}
        assert kinds == {hub_state.ADDRESS}
        assert hub_state.printer_at(conn.cursor(), "10.0.0.5") == KLIPPER


# --------------------------------------------------------------------------------- 0069: why and earlier

def test_why_and_earlier_go_to_the_ledger_and_come_back(service):
    entry = _entry(None, None, why=settlement.REPEATED, earlier=["p0", "p1"], error=settlement.REPEATED)
    usage_ledger.record(SERIAL, entry)
    row = usage_ledger.find(entry["id"])[0]
    record = usage_ledger.file_record(row)
    assert (record["why"], record["earlier"]) == (settlement.REPEATED, ["p0", "p1"])


# --------------------------------------------------------------------------------- printer report: one job, one counted entry

def _report(pg, producer="moonraker:10.0.0.5", key="report-1", grams=4):  # noqa: F811
    from spoolwarden.enterprise.store.inventory_repo.receipts import Claim

    claim = Claim("cutover-test", producer, key, "use", "spool/2/use", {"use_weight": grams})
    with pg.open() as repo:
        repo.receipted(claim, lambda: NativeInventory(repo).record_usage(2, grams))


def test_a_report_and_its_job_count_once_under_the_hubs_printer_id(service, pg, pg_role_conn):  # noqa: F811
    """H1, D470.2, (5): the report keeps its receipt and `usage.reported` under the Hub's printer id; the job's entry is
    the one counted entry and the one `usage.recorded`."""
    usage_state.replace_addresses({"10.0.0.5": KLIPPER})
    _report(pg)
    kusage.record(KLIPPER, _job("7", 1_800_000_000), None)
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.reported'"
                  " AND subject_id = %s", KLIPPER) == 1
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.recorded'") == 1
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE printer_id = %s", KLIPPER) == 1
    assert [e["id"] for e in kusage.entries(KLIPPER, 100000)] == ["k-7"]
    assert usage_ledger.marker(KLIPPER)["id"] == "k-7"


def test_a_long_report_key_is_never_cut(service, pg, pg_role_conn):  # noqa: F811
    """L3: two keys with the same first 100 characters are two reports."""
    _report(pg, key="r" * 150 + "a")
    _report(pg, key="r" * 150 + "b")
    assert _left(service, 2) == 92
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE kind = 'usage.reported'") == 2


def test_the_marker_never_is_a_report_row(service, pg_role_conn):
    """M4: an `r-` row of the same printer (planted by the owner) is in no Moonraker history."""
    kusage.record(KLIPPER, _job("7", 1_800_000_000), None)
    pg_role_conn("postgres", autocommit=True).execute(
        "INSERT INTO inventory.usage_entry (source_kind, printer_id, id, month, ended) VALUES"
        " ('moonraker', %s, 'r-x', '2027-01', '2027-01-02')", (KLIPPER,))
    assert usage_ledger.marker(KLIPPER)["id"] == "k-7"
    assert [e["id"] for e in kusage.entries(KLIPPER, 100000)] == ["k-7"]


# --------------------------------------------------------------------------------- the Klipper catch-up

def test_a_catch_up_sends_what_was_kept_for_the_key(service, pg_role_conn, monkeypatch):
    """H2: the job's end kept its request, which never arrived; the catch-up rebuilds the job with less evidence (no
    origin, the spool as the inventory has it now), and must send the kept request, not refuse itself with a 409."""
    first, second, third = (_job("7", 1_800_000_000), _job("8", 1_800_000_100), _job("9", 1_800_000_200))
    kusage.record(KLIPPER, first, None)
    lost = _LostOnTheWay(outbox._deliver)
    monkeypatch.setattr(outbox, "_deliver", lost)
    assert kusage.record(KLIPPER, second, 2, spool={"filament": {"name": "Kept name"}}) is None
    lost.on = False
    _forget_process()
    assert kusage.is_waiting(KLIPPER)
    assert kusage.catch_up(KLIPPER, History(first, second, third)) is True
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE printer_id = %s", KLIPPER) == 3
    assert _count(pg_role_conn, "SELECT name FROM inventory.usage_entry WHERE id = 'k-8'") == "Kept name"
    assert not kusage.is_waiting(KLIPPER)


def test_a_first_catch_up_starts_at_the_first_missed_job(service, pg_role_conn, monkeypatch):
    """M3: no recorded job yet: the history before the missed job (before the printer was added) is never recorded."""
    old, missed, later = (_job("1", 1_700_000_000), _job("8", 1_800_000_100), _job("9", 1_800_000_200))
    real = kusage._send
    monkeypatch.setattr(kusage, "_send", lambda pid, entry: (_ for _ in ()).throw(InventoryError("away", status=503)))
    kusage.record(KLIPPER, missed, None)
    monkeypatch.setattr(kusage, "_send", real)
    assert kusage.catch_up(KLIPPER, History(old, missed, later)) is True
    ids = {r[0] for r in pg_role_conn("postgres", autocommit=True).execute(
        "SELECT id FROM inventory.usage_entry WHERE printer_id = %s", (KLIPPER,)).fetchall()}
    assert ids == {"k-8", "k-9"}


def test_a_refused_job_is_counted_and_the_catch_up_goes_on(service, pg_role_conn, monkeypatch):
    """L1: a refusal is counted in Checks, at the job's end and in a catch-up, and never stops the printer for good."""
    first, bad, later = (_job("7", 1_800_000_000), _job("8", 1_800_000_100), _job("9", 1_800_000_200))
    kusage.record(KLIPPER, first, None)
    real = kusage._send

    def refuse_eight(pid, entry):
        if entry["id"] == "k-8":
            raise InventoryError("no", status=422)
        return real(pid, entry)

    monkeypatch.setattr(kusage, "_send", refuse_eight)
    assert kusage.record(KLIPPER, bad, None) is None
    kusage._set_waiting(KLIPPER, True, {"job": "8", "started": 1_800_000_100})
    assert kusage.catch_up(KLIPPER, History(first, bad, later)) is True
    assert kusage.counts()[1] == 2
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = 'k-9'") == 1


# --------------------------------------------------------------------------------- the owner's word on an unclear debit

class _LostOnTheWay:
    """`outbox._deliver` while `on`: the request never reaches the service, and nobody can tell."""

    def __init__(self, real):
        self.real, self.on = real, True      # the real deliverer; whether requests are lost now

    def __call__(self, *a, **kw):
        if self.on:
            raise InventoryError("lost on the way", status=None, unsure=True)
        return self.real(*a, **kw)


def _unclear(service, monkeypatch, *, arrives: bool):
    """A plan whose one debit went out with no clear answer; `arrives`: the service wrote it."""
    plan = _plan((3.0, True))
    lost = _LostOnTheWay(outbox._deliver)
    lost.on = not arrives
    monkeypatch.setattr(outbox, "_deliver", lost)
    if arrives:
        service.lose = 1
    try:
        settlement.run_plan(SERIAL, plan, None)
    finally:
        settlement.finished(plan)
    lost.on = False
    row = plan["rows"][0]
    assert row["state"] == settlement.UNCERTAIN and row["attempt"] == 1
    return row


def test_taken_off_after_a_debit_that_never_arrived_sends_nothing(service, pg_role_conn, monkeypatch):
    """M1: the owner corrected the spool by hand; "taken off" withdraws the kept debit and records the row only."""
    row = _unclear(service, monkeypatch, arrives=False)
    settlement.resolve(row["id"], True, row["attempt"], None)
    assert outbox.resend_pending(DATASET) == 0 and _left(service) == 100
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = %s AND state = 'confirmed'",
                  row["id"]) == 1


def test_taken_off_after_a_debit_that_arrived_takes_nothing_more(service, pg_role_conn, monkeypatch):
    row = _unclear(service, monkeypatch, arrives=True)
    settlement.resolve(row["id"], True, row["attempt"], None)
    assert _left(service) == 97
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = %s", row["id"]) == 1


def test_a_withdrawn_debit_kept_again_is_due_again(service):
    """L2: withdrawn, then wanted after all: an unclear answer leaves it pending for the next start."""
    entry = _entry()
    usage_ledger.keep_debit(SERIAL, entry)
    assert usage_ledger.withdraw_debit(SERIAL, entry["id"])
    usage_ledger.keep_debit(SERIAL, entry)
    assert outbox.resend_pending(DATASET) == 1 and _left(service) == 97


# --------------------------------------------------------------------------------- analytics, audit switch

def test_a_removed_printers_usage_stays_in_the_totals(service, monkeypatch):
    """M2: the ledger names the printers it has rows of; one no longer set up is counted as removed."""
    usage_ledger.debit(SERIAL, _entry(at=usage._iso(usage._now())))
    monkeypatch.setattr(analytics.registry, "load", lambda: {})
    found = analytics._collect_entries(30, None)
    assert [(gid, e["grams"]) for gid, _, e in found] == [(analytics.REMOVED_PRINTER_ID, 3.0)]


def test_usage_audit_rows_follow_the_activity_audit_switch(service, pg_role_conn, monkeypatch):
    """(4): off, the inventory service writes the ledger row and no audit row, as the Hub's own sink does."""
    from spoolwarden.enterprise.store.inventory_repo import usage as ledger

    with pg_role_conn("sw_inventory_w") as conn:
        assert conn.execute("SELECT api.usage_audit_on()").fetchone()[0] is True
    monkeypatch.setattr(ledger, "audit_on", lambda cursor: False)
    entry = _entry()
    usage_ledger.debit(SERIAL, entry)
    assert _count(pg_role_conn, "SELECT count(*) FROM inventory.usage_entry WHERE id = %s", entry["id"]) == 1
    assert _count(pg_role_conn, "SELECT count(*) FROM audit.event WHERE %s = ANY(value_values)", entry["id"]) == 0


# --------------------------------------------------------------------------------- D472: production enrolment

@pytest.fixture
def enrolment(service, pg, pg_role_conn, monkeypatch, tmp_path):  # noqa: F811
    """`inventory-authority` as root on the built-in inventory in ENTERPRISE_PG, with every file path forbidden."""
    with pg.open() as repo:
        inv = NativeInventory(repo)
        capture = {"vendors": inv.list_vendors(), "filaments": inv.list_filaments(), "spools": inv.list_spools(archived=True)}
    snapshot = tmp_path / "capture.json"
    snapshot.write_text(json.dumps(capture))
    ca = tmp_path / "ca.pem"
    cfg = dict(usage_cutover.config.DEFAULTS, inventory_backend="native")
    monkeypatch.setattr(usage_cutover.context, "_require_root", lambda: True)
    monkeypatch.setattr(usage_cutover.service, "require_capability", lambda *a, **kw: cfg)
    monkeypatch.setattr(usage_cutover.service, "capability_enabled", lambda *a, **kw: True)
    monkeypatch.setattr(usage_cutover.config, "load", lambda: cfg)
    monkeypatch.setattr(usage_cutover.ssl, "create_default_context", lambda **kw: None)
    monkeypatch.setattr(usage_cutover.ssl, "PEM_cert_to_DER_cert", lambda pem: b"ca")
    ca.write_text("-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\n", encoding="ascii")
    fingerprint = __import__("hashlib").sha256(b"ca").hexdigest()

    class Client:
        def get(self, path):
            if path == "info?writer_authority=true":
                return {"store": usage_cutover._writer_store(None), "writer_cas": [fingerprint]}
            return service.get(path)

    monkeypatch.setattr(usage_cutover, "configured_client", lambda cfg: Client())
    monkeypatch.setattr(usage_cutover.inventory_identity, "authority_id", lambda cfg: "origin-1")
    monkeypatch.setattr(usage_cutover.inventory_identity, "observation", lambda s: {"inventory_authority": "origin-1"})

    @contextlib.contextmanager
    def owner():
        with pg_role_conn("sw_owner") as conn:
            yield conn

    monkeypatch.setattr(usage_cutover.admin_ops, "open_owner_connection", owner)
    guarded = []        # the file guards called
    monkeypatch.setattr(datastore_mode, "guard_store", lambda code, *a, **kw: guarded.append(code))
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("a SQLite file was opened"))
    monkeypatch.setattr(usage_cutover, "native_db", lambda: pytest.fail("the sealed inventory file was named"))

    def run(expected):
        return usage_cutover.command(argparse.Namespace(
            snapshot=str(snapshot), expected_generation=expected, writers_quiesced=True, accept_all_spool_ca=True,
            client_ca=str(ca), custody_reference="safe 1"))

    yield run, guarded


def _authority(pg_role_conn):
    return pg_role_conn("postgres", autocommit=True).execute(
        "SELECT generation, verified FROM production.inventory_authority WHERE singleton").fetchone()


def test_the_built_in_inventory_is_enrolled_from_postgresql_alone(enrolment, pg_role_conn):
    run, guarded = enrolment
    assert run(0) == 0
    assert _authority(pg_role_conn) == (1, True)
    assert "I01" not in guarded


def test_an_enrolment_a_restore_left_unverified_is_renewed(enrolment, pg_role_conn):
    run, guarded = enrolment
    assert run(0) == 0
    pg_role_conn("postgres", autocommit=True).execute(       # what restore step 2 does (restore/steps.py:979)
        "UPDATE production.inventory_authority SET verified = false, generation = generation + 1")
    assert _authority(pg_role_conn) == (2, False)
    assert run(2) == 0
    assert _authority(pg_role_conn) == (3, True)
    assert "I01" not in guarded
