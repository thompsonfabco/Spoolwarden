"""T06-8, D708 (A) and D713: a conversion passes exactly when the Hub's own verifier accepts the trail as the activation
leaves it, and a gap the file store's retention left is recorded and accepted only as recorded. Real events of both
writers on the two filled Hubs with a real PostgreSQL; the verifier's own rules on rows made here."""
from __future__ import annotations

import os
import random
import re
import stat
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from test_backup import native_inventory
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import Database, _dump, _interrupted, database  # noqa: F401 - database is a fixture
from test_w01_t06_8_chain import (RUN, History, _edit, chain_findings, connection, history, no_late_note,  # noqa: F401
                                  superuser)

from spoolwarden import alerts_api, backup, config, datastore_mode as dm, event_kinds, events, hostlayout, inventory_backends
from spoolwarden import enterprise, watch
from spoolwarden.enterprise import db_cli, policy, siem
from spoolwarden.enterprise import store
from spoolwarden.enterprise.siem import formatters
from spoolwarden.enterprise.store import activation, admin_ops, cluster, event_import, migrate
from spoolwarden.enterprise.store import conversion_files as files
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store.errors import RestorePendingError
from spoolwarden.enterprise.store.repos import events as repo
from spoolwarden.enterprise.store.repos.events import write_db_high_note
from spoolwarden.events import sqlite_backend
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.import_adapters import core, events as imports

NOW = datetime.now(timezone.utc).replace(microsecond=0)     # the time the histories are told from
FLUSH = repo.flush_db_high_note     # the real one, which `no_late_note` stands in for
ANCIENT, REMOVED, KEPT = (NOW - timedelta(days=d) for d in (900, 800, 200))    # database, removed files, kept files


def _keep(days: int) -> None:
    cfg = config.load()
    config.save({**cfg, "events": {**(cfg.get("events") or {}), "keep_days": days}})


def _stored(history: History, at: datetime = ANCIENT) -> int:
    """One event only the database wrote, told to be from `at`."""
    return history.connection.execute(
        "SELECT api.event_append(%s, 'device.paired', 'info', ARRAY['hub','x','X'], ARRAY['hub','',''], NULL,"
        " NULL, ARRAY['kind'], ARRAY['phone'], NULL)", (at,)).fetchone()[0]


def _long_off(history: History) -> tuple[list[int], list[int]]:
    """Enterprise on, off long enough that the files' retention removes months written since: (removed, kept) ids."""
    _keep(30)
    history.off()
    history.on()
    _stored(history)
    history.off()
    removed = [history.filed(now=REMOVED) for _ in range(3)]
    kept = [history.filed(now=KEPT) for _ in range(2)]
    events.EventStore(history.folder).prune(500)
    return removed, kept


def _verdict(history: History):
    return cv._verdict(history.connection)


def _activate(history: History) -> None:
    """The activation's own step on the waiting events."""
    with history.connection.transaction(), history.connection.cursor() as cur:
        activation._release_waiting(cur, RUN, "audit.")


def _holes(history: History) -> list[dict]:
    return [dict(zip(n, v)) for n, v in history.connection.execute(
        "SELECT value_names, value_values FROM audit.event WHERE kind = 'audit.pruned'").fetchall()
        if "events-hole" in v]


def test_a_switch_on_after_a_long_off_records_the_gap_and_verifies(history):
    removed, kept = _long_off(history)
    history.on()
    found = _verdict(history)
    assert found.ok, found
    (hole,) = _holes(history)
    assert (int(hole["below_id"]), int(hole["first_id"])) == (kept[0] - 1, removed[0])
    assert any(f"events {removed[0]} to {kept[0] - 1}" in note for note in found.notes)


def test_a_conversion_after_a_long_off_verifies_before_and_after(history):
    removed, kept = _long_off(history)
    assert _verdict(history).ok
    done, report = history.convert()
    assert report.ok, cv.describe(report)
    assert _holes(history) == [], "the trial is rolled back"
    assert any(f"events {removed[0]} to {kept[0] - 1}" in line for line in report.holes)
    _activate(history)
    assert _verdict(history).ok
    assert len(_holes(history)) == 1


def _lower_mark(history, removed, kept, superuser):
    (history.folder / "high-water").write_text(f"{removed[-1] - 1}\n")


def _no_note(history: History) -> None:
    """A Hub that pruned before the prune wrote its note."""
    (history.folder / "pruned.xml").unlink()


def _young_month(history, removed, kept, superuser):
    _no_note(history)
    _keep(400)


def _database_damaged(history, removed, kept, superuser):
    superuser.execute("UPDATE audit.event SET value_values = ARRAY['tablet'] WHERE kind = 'device.paired'")


def _unreadable_file_element(history, removed, kept, superuser):
    month = sorted(history.folder.glob("2*.xml"))[-1]
    text = month.read_text()
    at = text.rindex("</events>") if "</events>" in text else len(text)
    month.write_text(text[:at] + '<event id="999999"></event>\n' + text[at:])


def _changed_kept_event(history, removed, kept, superuser):
    _edit(history, kept[0], lambda block: block.replace("phone", "tablet"))


def _missing_kept_event(history, removed, kept, superuser):
    _edit(history, kept[1], lambda block: "")
    history.filed()


CONDITIONS = {      # each breaks one condition of the record alone, or the trail beside it
    "mark": _lower_mark, "keep_days": _young_month, "database": _database_damaged,
    "unreadable": _unreadable_file_element, "changed": _changed_kept_event, "missing": _missing_kept_event,
}


@pytest.mark.parametrize("broken", CONDITIONS)
def test_one_missing_condition_stops_the_conversion_with_the_event_named(history, superuser, broken):
    removed, kept = _long_off(history)
    CONDITIONS[broken](history, removed, kept, superuser)
    _done, report = history.convert()
    named = chain_findings(report)
    told = (report.findings, imports.file_trail(history.folder))      # what a failure under load has to show
    assert named and not any(line.endswith("chain ") for line in named), told
    recorded = history.connection.execute("SELECT domains->>'event_removal' FROM sw_meta.migration_run").fetchone()[0]
    assert (recorded is None) == (broken != "missing"), ("only a sound gap is recorded", told)    # `missing` lies beside it


def test_a_first_file_event_taken_out_is_not_taken_for_retention(history):
    """Nothing was removed by retention: the mark does not cover what is missing."""
    history.off()
    history.on()
    _stored(history)
    history.off()
    first, second = history.filed(), history.filed()
    _edit(history, first, lambda block: "")
    _done, report = history.convert()
    assert f"audit.event chain [{second}]" in chain_findings(report)


def test_the_activation_keeps_the_newer_head_of_the_two_trails(history):
    """Off and straight to the conversion: the newest chained event is the database's, not the files'."""
    history.off()
    history.on()
    history.off()
    history.filed()
    history.on()
    newest = _stored(history)
    history.off()
    done, report = history.convert()
    # no file event since the switch off: the carried chain head is the database's own, so nothing is asked
    assert not [r for r in done.refused if r.place == "chain-head.xml"], done.refused
    assert report.ok, cv.describe(report)
    _activate(history)
    assert _verdict(history).ok
    assert history.connection.execute("SELECT chain_id FROM audit.chain_head").fetchone()[0] == newest


# ---------------------------------------------------------------- the verifier's rules, on rows made here

def _row(ident: int, prev: str, kind: str = "auth.login", data: dict | None = None, version: int = 2) -> dict:
    ev = {"id": ident, "at": "2026-01-01T00:00:00Z", "kind": kind, "severity": "info",
          "subject": {"type": "hub", "id": "audit", "name": "audit"}, "actor": {"type": "hub", "id": "i", "name": "i"},
          "data": data or {}}
    if version == 2:
        payload = formatters.payload_v2(ev)
        entry, text = formatters.chain_hash_v2(prev, payload), payload.decode("utf-8")
    else:
        text = events.chain_payload(ev)
        entry = events.chain_hash(prev, text)
    return {"id": ident, "prev_hash": prev, "entry_hash": entry, "chain_version": version, "payload": text}


def _trail(record: dict | None = None, *, version: int = 2, records: int = 1) -> list[dict]:
    """Event 1, a gap (2 to 4) and events 5 and 6, then `records` records of the gap."""
    one = _row(1, events.ZERO_HASH)
    gone = "ab" * 32                    # the hash of the last removed event
    five = _row(5, gone, "device.paired", version=1)
    six = _row(6, five["entry_hash"], "device.paired", version=1)
    values = {"partition": "events-hole", "first_id": "2", "below_id": "4", "removed": "3", "keep_days": "30",
              "anchor_hash": gone, "before_hash": one["entry_hash"], **(record or {})}
    rows = [one, five, six]
    for _ in range(records):
        rows.append(_row(rows[-1]["id"] + 1, rows[-1]["entry_hash"], "audit.pruned", values, version=version))
    return rows


def test_the_verifier_accepts_exactly_the_recorded_gap():
    notes: list[str] = []
    assert siem.verify_chain(_trail(), whole=True, notes=notes)
    assert notes == [formatters.hole_note(2, 4, 7)]
    assert not siem.verify_chain(_trail(records=0), whole=True)     # as a verifier without the rule sees it


@pytest.mark.parametrize("record", [
    {"first_id": "3"}, {"below_id": "3"}, {"below_id": "5"}, {"removed": "2"}, {"keep_days": "29"},
    {"anchor_hash": "cd" * 32}, {"before_hash": "cd" * 32}, {"first_id": "1", "removed": "4"},
    {"below_id": "3", "removed": "2"}, {"first_id": "3", "removed": "2"}, {"unchained": "3"},
    {"unchained": "9", "removed": "2"}, {"unchained": "2-4", "removed": "0"}, {"unchained": "x"},
], ids=str)
def test_other_ids_or_hashes_fail(record):
    assert not siem.verify_chain(_trail(record), whole=True)


def test_a_second_record_or_one_the_database_did_not_write_fails():
    assert not siem.verify_chain(_trail(records=2), whole=True)
    assert not siem.verify_chain(_trail(version=1), whole=True)


def test_a_record_of_a_gap_the_trail_does_not_have_fails():
    one = _row(1, events.ZERO_HASH)
    two = _row(5, one["entry_hash"])
    values = {"partition": "events-hole", "first_id": "2", "below_id": "4", "removed": "3", "keep_days": "30",
              "anchor_hash": "ab" * 32, "before_hash": one["entry_hash"]}
    assert siem.verify_chain([one, two], whole=True)
    assert not siem.verify_chain([one, two, _row(6, two["entry_hash"], "audit.pruned", values)], whole=True)


def test_a_gap_at_a_database_head_needs_no_retention_rule_and_reads_as_a_gap():
    head = {"partition": "events-head", "keep_days": "0"}
    assert siem.verify_chain(_trail(head), whole=True)
    assert not siem.verify_chain(_trail({"keep_days": "0"}), whole=True)    # retention's record keeps its floor
    data = {"first_id": "2", "below_id": "4", "removed": "3"}
    assert (alerts_api.words({"kind": "audit.pruned", "data": {**data, **head}})
            == alerts_api.words({"kind": "audit.pruned", "data": {**data, "partition": "events-hole"}}))


def test_an_event_missing_beside_the_gap_fails():
    rows = _trail()
    del rows[2]
    broken: list[int] = []
    assert not siem.verify_chain(rows, whole=True, broken=broken) and broken == [7]


def test_the_gap_still_holds_once_retention_removed_what_came_before_it():
    rows = _trail()
    one = rows.pop(0)
    pruned = _row(8, rows[-1]["entry_hash"], "audit.pruned",
                  {"partition": "audit.event_y2020m01", "below_id": "1", "anchor_hash": one["entry_hash"],
                   "keep_days": "365", "removed": "1"})
    assert siem.verify_chain([*rows, pruned], whole=True)


def test_an_exported_trail_names_the_gap_in_its_shown_columns():
    record = _trail()[-1]
    body = formatters._parse_payload_v2_body(record["payload"].encode("utf-8"))
    cells = formatters.export_cells(body)
    assert "2 to 4" in cells["details"] and "3 ids" in cells["details"]
    assert siem.verify_chain([{**row} for row in _trail()], whole=True)


def test_unchained_events_inside_the_gap_are_named_and_not_counted():
    notes: list[str] = []
    assert siem.verify_chain(_trail({"unchained": "3", "removed": "2"}), whole=True, notes=notes)
    assert notes == [formatters.hole_note(2, 4, 7, "3")]
    assert "(2 ids) are missing; the file store's record accounts for them" in notes[0] and "ids 3" in notes[0]
    body = formatters._parse_payload_v2_body(_trail({"unchained": "3", "removed": "2"})[-1]["payload"].encode())
    details = formatters.export_cells(body)["details"]
    assert "(2 ids) are missing" in details and "ids 3 are there without a chain hash" in details


def test_an_event_without_a_hash_inside_the_gap_must_be_named_by_the_record():
    kind = sorted(event_kinds.LATE_SECURITY_KINDS)[0]
    bare = {**_row(3, events.ZERO_HASH, kind), "prev_hash": formatters.OUTSIDE_CHAIN, "entry_hash": "", "kind": kind}
    assert not siem.verify_chain(_trail() + [bare], whole=True)
    assert siem.verify_chain(_trail({"unchained": "3", "removed": "2"}) + [bare], whole=True)


# ---------------------------------------------------------------- the prune's note (D727)

MONTHS = [NOW - timedelta(days=d) for d in (800, 760, 720)]      # three month files the retention removes
LATER = NOW - timedelta(days=100)                               # a second kept month


def _unchained(history: History, at: datetime) -> int:
    """One file event of a kind that carries no hash."""
    return events.EventStore(history.folder).write("spool.moved", {"type": "spool", "id": "1"}, {"type": "hub"},
                                                   {"spool": "1"}, now=at)["id"]


def _table(history: History) -> dict:
    """The damage table's history: a database event long ago, three removed months, two kept ones."""
    history.off()
    history.on()
    _stored(history)
    history.off()
    removed = [history.filed(now=at) for at in MONTHS]
    ids = {"removed": removed, "first": history.filed(now=KEPT), "plain": _unchained(history, KEPT),
           "second": history.filed(now=KEPT), "later": history.filed(now=LATER)}
    _keep(30)
    return ids


def _passes(history: History) -> None:
    """The conversion, then the switch on, then the verifier."""
    _done, report = history.convert()
    assert report.ok, cv.describe(report)
    history.on()
    assert _verdict(history).ok


def _stops(history: History, at: int) -> str:
    """Both stop, name event `at` and change nothing; answers the switch on's words."""
    count = "SELECT count(*), max(id) FROM audit.event"
    before = history.connection.execute(count).fetchone()
    with pytest.raises(event_import.SwitchOnStopped) as told:
        history.on()
    assert history.connection.execute(count).fetchone() == before
    assert f"at event {at}:" in str(told.value) and "no event was imported" in str(told.value)
    _done, report = history.convert()
    assert f"audit.event chain [{at}]" in chain_findings(report) and f"at event {at}:" in report.way_on
    return str(told.value)


def _drop(history, *idents: int) -> None:
    for ident in idents:
        # the line break left behind keeps the size from matching an earlier one, which the month cache is keyed by
        _edit(history, ident, lambda block: "\n")


DAMAGE = {      # (what is deleted by hand, the event both then name)
    "the first chained event, the unchained one stays": (("first",), "second"),
    "the first two events of the kept months": (("first", "plain"), "second"),
    "the whole older kept month": (("first", "plain", "second"), "later"),
}


@pytest.mark.parametrize("case", DAMAGE)
def test_with_the_note_a_deletion_beside_the_pruned_months_stops_both(history, case):
    ids = _table(history)
    events.EventStore(history.folder).prune(500)
    gone, named = DAMAGE[case]
    _drop(history, *(ids[n] for n in gone))
    words = _stops(history, ids[named])
    assert "Do not change the event files." in words and "ask for support" not in words and "keep_days" not in words


def test_without_the_note_the_record_ends_at_the_first_chained_event_and_names_the_unchained(history):
    ids = _table(history)
    events.EventStore(history.folder).prune(500)
    _no_note(history)
    _drop(history, ids["first"])
    history.on()
    found = _verdict(history)
    assert found.ok, found
    (hole,) = _holes(history)
    assert int(hole["below_id"]) == ids["second"] - 1 and hole["unchained"] == str(ids["plain"])
    assert int(hole["removed"]) == len(ids["removed"]) + 1
    assert any(f"ids {ids['plain']}" in note for note in found.notes)


def test_without_the_note_an_unchained_event_does_not_lend_its_month(history):
    """The month comes from the first chained event, which its hash covers (D727 (2))."""
    ids = _table(history)
    events.EventStore(history.folder).prune(500)
    _no_note(history)
    _keep(150)                      # older than the unchained event's month, younger than the next chained one's
    _drop(history, ids["first"], ids["second"])
    _stops(history, ids["later"])


def test_a_real_prune_then_keep_days_raised_passes(history):
    _table(history)
    events.EventStore(history.folder).prune(500)
    _keep(3650)
    _passes(history)


def test_without_the_note_both_stop_with_a_date_and_pass_on_it(history, monkeypatch):
    ids = _table(history)
    events.EventStore(history.folder).prune(500)
    _no_note(history)
    _keep(400)
    words = _stops(history, ids["first"])
    month = KEPT.replace(day=1, hour=0, minute=0, second=0)
    day = month + timedelta(days=400)
    assert f"from {day:%Y-%m-%d} (UTC)" in words
    days = (datetime.now(timezone.utc) - month).days
    settings = config.paths().etc / "config.xml"
    assert f"In {settings}, set keep-days of the events element to {days} or less" in words
    raised = settings.read_text(encoding="utf-8")
    assert raised.count('keep-days="400"') == 1          # the way on, followed by hand
    settings.write_text(raised.replace('keep-days="400"', f'keep-days="{days}"'), encoding="utf-8")
    assert config.keep_days(config.load()) == days
    with history.connection.transaction() as trial:
        history.on()
        assert _verdict(history).ok
        raise psycopg.Rollback(trial)
    settings.write_text(raised, encoding="utf-8")

    def _at(moment):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment
        monkeypatch.setattr(event_import, "datetime", Clock)

    _at(day - timedelta(seconds=1))
    with pytest.raises(event_import.SwitchOnStopped):
        history.on()
    _at(day)
    report = cv.validate(history.connection, RUN, history.source, imports.ADAPTERS)
    assert report.ok, cv.describe(report)
    history.on()
    assert _verdict(history).ok


class _Killed(Exception):
    pass


def _killed_prune(history: History, monkeypatch, step: str, after: int = 0) -> None:
    """A prune that stops: before the note is written, or before the month file number `after` + 1 goes."""
    seen: list[str] = []
    with monkeypatch.context() as patch:
        if step == "note":
            def stop(*_args):
                raise _Killed

            patch.setattr(EventStore, "_note_removal", stop)
        else:
            real = sqlite_backend._Dir.unlink_name

            def unlink(folder, name):
                if len(seen) == after:
                    raise _Killed
                seen.append(name)
                real(folder, name)

            patch.setattr(sqlite_backend._Dir, "unlink_name", unlink)
        with pytest.raises(_Killed):
            EventStore(history.folder).prune(500)


@pytest.mark.parametrize("step", ["note", 0, 1, 2])
def test_a_prune_stopped_at_any_step_leaves_a_trail_that_passes(history, monkeypatch, step):
    _table(history)
    _killed_prune(history, monkeypatch, "note" if step == "note" else "unlink", 0 if step == "note" else step)
    _keep(3650)                     # only the note can account for what is gone
    _passes(history)


def test_several_prunes_one_after_another_pass(history, monkeypatch):
    _table(history)
    EventStore(history.folder).prune(780)       # the oldest month
    _killed_prune(history, monkeypatch, "unlink", 0)
    EventStore(history.folder).prune(740)
    EventStore(history.folder).prune(500)
    _keep(3650)
    _passes(history)


def test_a_later_prune_stopped_before_any_file_goes_keeps_what_the_note_said(history, monkeypatch):
    _table(history)
    EventStore(history.folder).prune(780)
    _killed_prune(history, monkeypatch, "unlink", 0)
    _keep(3650)
    _passes(history)


def test_a_pruned_hub_whose_next_prune_stops_before_any_file_goes_still_passes(history, monkeypatch):
    """No note from before: the new note speaks only of files still there, so the old conditions decide."""
    _table(history)
    EventStore(history.folder).prune(780)
    _no_note(history)
    _killed_prune(history, monkeypatch, "unlink", 0)
    _passes(history)


def test_quiet_months_between_the_pruned_and_the_kept_pass_with_the_note(history):
    """The first kept event is new, so its month says nothing about when the removed ones ended."""
    history.off()
    history.on()
    _stored(history)
    history.off()
    for at in MONTHS:
        history.filed(now=at)
    history.filed(now=NOW)
    _keep(30)
    events.EventStore(history.folder).prune(500)
    _keep(400)
    _passes(history)


def test_a_note_that_cannot_be_read_stops_the_conversion_by_name(history):
    _table(history)
    events.EventStore(history.folder).prune(500)
    (history.folder / "pruned.xml").write_text("<pruned", encoding="utf-8")
    done, _report = history.convert()
    assert [r for r in done.refused if (r.code, r.place) == ("M11", "pruned.xml")], done.refused
    with pytest.raises(event_import.SwitchOnStopped):     # and it does not count as no note
        history.on()


def test_the_switch_on_stops_before_the_sessions_end(history, monkeypatch, connection):
    ids = _table(history)
    events.EventStore(history.folder).prune(500)
    _drop(history, ids["first"])
    ended: list[int] = []
    monkeypatch.setattr(cluster, "_owner_connect_kwargs",
                        lambda cfg: {"conninfo": connection.info.dsn, "password": connection.info.password})
    monkeypatch.setattr(migrate, "run_migrations", lambda conn: 0)
    monkeypatch.setattr(cluster, "end_all_sessions", lambda conn: ended.append(1))
    with pytest.raises(event_import.SwitchOnStopped):
        cluster.migrate_and_import_events(events_dir=history.folder, end_sessions=True, run_self_check=False)
    assert ended == []


def test_the_command_that_stops_the_conversion_says_the_way_on(tmp_path, monkeypatch):
    report = cv.Report(findings=[cv.Finding("", "audit.event", "[9]", "chain")], way_on="the way on for event 9")
    monkeypatch.setattr(cv, "validate_frozen", lambda owner, run: report)
    run = SimpleNamespace(source=SimpleNamespace(state=tmp_path / "state"))
    with pytest.raises(recovery.freezer.FreezeRefused) as told:
        recovery._validate(None, run)
    assert "the way on for event 9" in str(told.value) and "--abandon`, then start" in str(told.value)


def test_audit_verify_names_the_event_it_fails_at(monkeypatch):
    result = admin_ops.AuditVerifyResult(ok=False, count=3, first_id=1, last_id=9, anchors=0, pruned_below=0,
                                         prune_log_unmatched=0, broken_id=9)
    monkeypatch.setattr(admin_ops, "audit_verify", lambda anchors=(): result)
    said: list[str] = []
    assert db_cli._cmd_audit_verify(SimpleNamespace(anchors=None), err_line=said.append) == 1
    assert "The trail does not verify at event 9: an event before it is missing" in said[0]


# ---------------------------------------------------------------- the small findings

@posix_only
def test_a_refused_folder_call_names_the_whole_path(hub):
    with pytest.raises(FileNotFoundError) as told:
        with files.folder(hub, hub.state) as dfd:
            os.open("nothing.xml", os.O_RDONLY, dir_fd=dfd)
    assert told.value.filename == str(hub.state / "nothing.xml")


@posix_only
def test_abandon_removes_only_the_pending_copies_a_run_writes(hub, tmp_path):
    (hub.state / "a.xml").write_text("<a/>")
    ours = hub.state / files.pending_name("a.xml")
    foreign = hub.state / files.pending_name("nothing-here.xml")
    link = hub.state / files.pending_name("b.xml")
    (hub.state / "b.xml").write_text("<b/>")
    for path in (ours, foreign):
        path.write_text("part")
    link.symlink_to(foreign)
    assert recovery._drop_pending(tmp_path / "no-run", hub) == []
    assert not ours.exists() and foreign.exists() and stat.S_ISLNK(link.lstat().st_mode)


@posix_only
def test_the_boot_check_works_the_advice_out_again(hub, database, tmp_path, monkeypatch):
    units = Units(hostlayout.HUB_UNIT)
    _interrupted(hub, tmp_path, units)
    database.answer = dm.DB_ROW           # past the point of no return: the record stays frozen
    monkeypatch.setattr(recovery, "way_out", lambda probe=None: "abandon")
    dm.check_start()
    assert dm.read_mode().action == dm.WAY_OUT_ACTIONS["abandon"]
    monkeypatch.setattr(recovery, "way_out", lambda probe=None: "resume")
    dm.check_start()
    assert dm.read_mode().action == dm.WAY_OUT_ACTIONS["resume"]


def _ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


def _new_database(superuser) -> None:
    """The Hub's database made anew: it holds no trail."""
    for table in ("event", "prune_log", "condition", "chain_start"):
        superuser.execute(f"DELETE FROM audit.{table}")
    superuser.execute("UPDATE audit.chain_head SET last_id = 0, chain_id = 0, chain_hash = decode(repeat('00', 32), 'hex'),"
                      " pruned_below = 0, pruned_anchor_hash = NULL")


def _arrives(history: History, route: str) -> None:
    """By the switch on or by the conversion, the trail is taken and verifies."""
    if route == "on":
        history.on()
    else:
        _done, report = history.convert()
        assert report.ok, (cv.describe(report), imports.file_trail(history.folder))
        _activate(history)
    found = _verdict(history)
    assert found.ok, (found, imports.file_trail(history.folder))


def _db_high(history: History) -> None:
    """What the database writes of itself into the file store while Enterprise is on."""
    last, chain, hashed = history.connection.execute(
        "SELECT last_id, chain_id, encode(chain_hash, 'hex') FROM audit.chain_head").fetchone()
    assert write_db_high_note(last, chain_id=chain, chain_hash_hex=hashed, force=True)


def test_the_mark_is_compared_with_the_highest_id_really_missing():
    assert imports.mark_covers(5, 7, [6]) and imports.mark_covers(5, 6, [])
    assert not imports.mark_covers(4, 7, [6]) and not imports.mark_covers(4, 6, [])
    assert not imports.mark_covers(9, 4, [1, 2, 3]), "nothing is missing that could account for the start"
    assert imports.mark_covers(0, 1, [])


@pytest.mark.parametrize("route", ["on", "convert"])
@pytest.mark.parametrize("trail", ["database trail", "new database"])
@pytest.mark.parametrize("note", ["note", "no note"])
def test_a_hub_silent_longer_than_keep_days_passes(history, superuser, route, trail, note):
    """Everything is removed, then the first event back is one without a hash."""
    _keep(100)
    history.off()
    history.on()
    _stored(history, _ago(900))
    history.off()
    for _ in range(3):
        history.filed(now=_ago(300))
    events.EventStore(history.folder).prune(100, now=_ago(109))
    _unchained(history, _ago(108))
    history.filed(now=_ago(108))
    history.filed(now=_ago(1))
    events.EventStore(history.folder).prune(100)
    if note == "no note":
        (history.folder / "pruned.xml").unlink()
    if trail == "new database":
        _new_database(superuser)
    _arrives(history, route)


def _forget_heads(history: History) -> None:
    """The note and `db-high.xml` as the version before the database heads left them."""
    note = history.folder / "pruned.xml"
    assert "<database " in note.read_text(encoding="utf-8")
    _strip_heads(history)


def _strip_heads(history: History) -> None:
    note = history.folder / "pruned.xml"
    if note.exists():
        text = re.sub(r"<database [^>]*></database>", "", note.read_text(encoding="utf-8"))
        note.write_text(text, encoding="utf-8") if "<removal " in text else note.unlink()
    high = history.folder / "db-high.xml"
    if high.exists():
        high.write_text(high.read_text(encoding="utf-8").replace(' heads="1"', ""), encoding="utf-8")


def _first_on(history: History) -> None:
    """A database that holds a trail, then Enterprise off."""
    history.off()
    history.on()
    _stored(history, _ago(900))
    history.off()


def _switched_off(history: History, how: str = "reachable") -> list[int]:
    """File events before Enterprise in two months, a database event, the switch off, two file events. Answers the ids
    of the last two."""
    _keep(3650)
    _first_on(history)
    history.filed(now=_ago(300))
    history.filed(now=_ago(200))
    history.on()
    _stored(history, _ago(150))
    _db_high(history)
    if how == "reachable":
        history.off()
    else:
        event_import.carry_to_files(conn=None, events_dir=history.folder)
    assert "<database " in (history.folder / "pruned.xml").read_text(encoding="utf-8")    # before any file event
    return [history.filed(now=_ago(60)), history.filed(now=_ago(60))]


def _retention_takes_both_older_months(history: History) -> None:
    for days in (250, 100):       # the database's head stays in the note while older months are still there
        assert events.EventStore(history.folder).prune(days)
        assert "<database " in (history.folder / "pruned.xml").read_text(encoding="utf-8")


def _new_installation(history: History, tmp_path, monkeypatch) -> None:
    """A backup of the switched-off Hub, restored by the product on an installation of its own."""
    native_inventory(tmp_path, monkeypatch)
    cfg = config.load()
    cfg.update(inventory_url=inventory_backends.NATIVE_URL)     # the address this test's ports were given
    config.save(cfg)
    cfg = config.load()
    config.save({**cfg, "modules": {**cfg.get("modules", {}), "enterprise": False}})
    archive = backup.create(dest=tmp_path / "carried")
    for name in ("etc", "state", "opt"):
        (tmp_path / "new" / name).mkdir(parents=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / "new" / name))
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / "new" / name))
    for name, folder in (("BACKUPS", "backups"), ("WEB_STATE", "web")):
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / "new" / folder))
        monkeypatch.setenv(f"FK_{name}", str(tmp_path / "new" / folder))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    said: list[str] = []
    assert backup.restore(archive, yes=True, run=lambda cmd: 0, out=said.append) == 0, said
    paths = config.paths()
    history.folder = paths.state / "events"
    history.source = core.Source(paths.etc, paths.state, paths.web, history.source.inventory, paths.backups)


@pytest.mark.parametrize("route", ["on", "convert"])
@pytest.mark.parametrize("database_", ["made anew", "still there"])
def test_a_backup_of_a_switched_off_hub_moves_to_a_new_installation(history, superuser, tmp_path, monkeypatch,
                                                                   route, database_):
    _switched_off(history)
    _new_installation(history, tmp_path, monkeypatch)
    _retention_takes_both_older_months(history)
    if database_ == "made anew":
        _new_database(superuser)
    _arrives(history, route)


@pytest.mark.parametrize("route", ["on", "convert"])
def test_after_an_unreachable_switch_off_a_new_database_takes_the_trail(history, superuser, route):
    _switched_off(history, "unreachable")
    _retention_takes_both_older_months(history)
    _new_database(superuser)
    _arrives(history, route)


@pytest.mark.parametrize("route", ["on", "convert"])
def test_a_hub_switched_off_without_the_head_in_its_note_is_named_not_stopped(history, superuser, route):
    _switched_off(history)
    _retention_takes_both_older_months(history)
    _forget_heads(history)
    _new_database(superuser)
    _arrives(history, route)
    notes = _verdict(history).notes
    assert any("starts at the imported file-store history" in n for n in notes), notes


@pytest.mark.parametrize("head", ["head in the note", "never Enterprise"])
def test_a_new_database_does_not_take_a_deletion_at_the_start(history, superuser, head):
    """The note speaks: neither a removal nor a database head in it is what the first kept event follows."""
    kept = _switched_off(history)
    _retention_takes_both_older_months(history)
    if head == "never Enterprise":
        _forget_heads(history)
        (history.folder / "db-high.xml").unlink()
    _drop(history, kept[0])
    _new_database(superuser)
    _done, report = history.convert()
    assert f"audit.event chain [{kept[1]}]" in chain_findings(report), report.findings


def test_every_head_stays_in_the_note_through_prunes(history):
    _switched_off(history)
    history.filed(now=_ago(1))
    assert events.EventStore(history.folder).prune(30)
    assert "<database " in (history.folder / "pruned.xml").read_text(encoding="utf-8")


def _both_sides(history: History, older: str = "all kept") -> tuple[list[int], list[int]]:
    """Kept file events from before and after the database's time, then the database made anew: (before, after) ids."""
    _keep(100)
    _first_on(history)
    if older == "an older month pruned":
        history.filed(now=_ago(300))
    before = [history.filed(now=_ago(80)) for _ in range(2)]
    history.on()
    _stored(history, _ago(50))
    _db_high(history)
    history.off()
    after = [history.filed(now=_ago(5)) for _ in range(2)]
    if older == "an older month pruned":
        assert events.EventStore(history.folder).prune(100)
    return before, after


@pytest.mark.parametrize("route", ["on", "convert"])
@pytest.mark.parametrize("older", ["all kept", "an older month pruned"])
def test_a_break_at_a_head_is_accepted_and_named(history, superuser, route, older):
    before, after = _both_sides(history, older)
    _new_database(superuser)
    event_import.check_switch_on(history.connection, events_dir=history.folder)
    gap = f"events {before[-1] + 1} to {after[0] - 1} "
    if route == "convert":
        _done, report = history.convert()
        assert report.ok and any(gap in line for line in report.holes), (report.holes, cv.describe(report))
        _activate(history)
    else:
        history.on()
    found = _verdict(history)
    assert found.ok and any(gap in note for note in found.notes), found


def test_a_break_no_head_explains_stops_before_the_sessions_end(history, superuser):
    _before, after = _both_sides(history)
    _drop(history, after[0])            # the event that followed the head
    _new_database(superuser)
    with pytest.raises(event_import.SwitchOnStopped, match=f"File event {after[1]} "):
        event_import.check_switch_on(history.connection, events_dir=history.folder)
    _done, report = history.convert()
    assert f"audit.event chain [{after[1]}]" in chain_findings(report), report.findings


@pytest.mark.parametrize("route", ["on", "convert"])
def test_a_hub_whose_first_switch_off_left_no_head_is_named_not_stopped(history, superuser, route):
    _keep(3650)
    _first_on(history)
    history.filed(now=_ago(300))
    history.on()
    _stored(history, _ago(250))
    _db_high(history)
    history.off()
    _strip_heads(history)               # that switch off was the older version's
    history.filed(now=_ago(60))
    assert events.EventStore(history.folder).prune(100)
    history.on()
    _stored(history, _ago(30))
    _db_high(history)
    history.off()
    history.filed(now=_ago(5))          # else chain-head.xml names an event only the lost database held
    assert "<database " in (history.folder / "pruned.xml").read_text(encoding="utf-8")
    _new_database(superuser)
    _arrives(history, route)
    assert any("starts at the imported file-store history" in n for n in _verdict(history).notes)


def _old_break(history: History) -> tuple[int, int]:
    """A switch off of the version before the heads: file events on both sides of the database's time, so the chain
    breaks in the middle. Answers the ids of the file events (before, after) the break."""
    _keep(3650)
    _first_on(history)
    before = history.filed(now=_ago(300))
    history.on()
    _stored(history, _ago(250))
    _db_high(history)
    history.off()
    _strip_heads(history)
    return before, history.filed(now=_ago(200))


@pytest.mark.parametrize("route", ["on", "convert"])
@pytest.mark.parametrize("head", ["no head yet", "a later head"])
def test_a_break_older_than_the_first_head_is_named_not_stopped(history, superuser, route, head):
    before, after = _old_break(history)
    if head == "a later head":
        history.on()
        _stored(history, _ago(30))
        _db_high(history)
        history.off()
        history.filed(now=_ago(5))
        assert "<database " in (history.folder / "pruned.xml").read_text(encoding="utf-8")
    _new_database(superuser)
    event_import.check_switch_on(history.connection, events_dir=history.folder)
    gap = f"events {before + 1} to {after - 1} "
    if route == "convert":
        _done, report = history.convert()
        assert report.ok and any(gap in line and "looks the same here" in line for line in report.holes), (report.holes, cv.describe(report))
        _activate(history)
    else:
        history.on()
    found = _verdict(history)
    assert found.ok and any(gap in note and "a removal looks the same here" in note for note in found.notes), found
    assert history.connection.execute("SELECT count(*) FROM audit.event WHERE kind = 'audit.pruned'"
                                      " AND 'events-old' = ANY(value_values)").fetchone()[0]


@pytest.mark.parametrize("database_note", ["marked", "none"])
def test_a_middle_break_without_a_head_stops_on_a_hub_that_never_ran_the_older_version(history, superuser, database_note):
    _before, after = _old_break(history)
    note = history.folder / "db-high.xml"
    if database_note == "none":
        note.unlink()
    else:
        note.write_text(note.read_text(encoding="utf-8").replace("<db-high ", '<db-high heads="1" '), encoding="utf-8")
    _new_database(superuser)
    with pytest.raises(event_import.SwitchOnStopped, match=f"File event {after} "):
        event_import.check_switch_on(history.connection, events_dir=history.folder)
    _done, report = history.convert()
    assert f"audit.event chain [{after}]" in chain_findings(report), report.findings


def test_the_older_break_rule_reaches_only_breaks_inside_the_files_up_to_the_first_head():
    one, two, three = "1" * 64, "2" * 64, "3" * 64
    chain = [(5, "0" * 64, one), (9, two, three)]
    records, broken = imports.chain_gaps(chain, frozenset(), old_until=9)
    assert not broken and [r["partition"] for r in records] == ["events-old"]
    assert imports.chain_gaps(chain, frozenset(), old_until=8) == ([], 9)
    assert imports.chain_gaps(chain[1:], frozenset(), before=(5, one), old_until=9) == ([], 9)


def test_the_first_head_is_the_smallest_id_in_the_note(tmp_path):
    (tmp_path / "pruned.xml").write_text(
        f'<pruned version="1"><database id="40" hash="{"a" * 64}" /><database id="12" hash="{"b" * 64}" /></pruned>',
        encoding="utf-8")
    assert imports.old_break_until(tmp_path) == 12
    (tmp_path / "pruned.xml").write_text("<pruned", encoding="utf-8")
    (tmp_path / "db-high.xml").write_text('<db-high version="1" id="3" />', encoding="utf-8")
    assert imports.old_break_until(tmp_path) == 0
    (tmp_path / "pruned.xml").unlink()
    assert imports.old_break_until(tmp_path) == imports.MAX_BIGINT


@pytest.mark.parametrize("kept", ["", "7"])
def test_the_alert_of_an_older_break_says_that_a_removal_looks_the_same(kept):
    data = {"partition": "events-old", "first_id": "6", "below_id": "8", "removed": "2", "unchained": kept}
    title = alerts_api.words({"kind": "audit.pruned", "data": data})[0]
    assert "a removal looks the same here" in title and ("ids 7 " in title) == bool(kept)


def test_a_database_note_older_than_the_heads_stays_marked_so(history):
    history.off()
    history.on()
    _stored(history)
    _db_high(history)
    note = history.folder / "db-high.xml"
    assert 'heads="1"' in note.read_text(encoding="utf-8")
    _strip_heads(history)
    _stored(history)
    _db_high(history)
    assert "heads=" not in note.read_text(encoding="utf-8")


@pytest.mark.parametrize("route", ["on", "convert"])
def test_an_unreachable_switch_off_with_a_note_behind_the_database_passes(history, route):
    _keep(400)
    history.off()
    history.on()
    _stored(history, _ago(90))
    _db_high(history)
    _stored(history, _ago(80))          # not in the note
    event_import.carry_to_files(conn=None, events_dir=history.folder)
    for _ in range(2):
        history.filed(now=_ago(60))
    _arrives(history, route)


@pytest.mark.parametrize("route", ["on", "convert"])
@pytest.mark.parametrize("lost", ["the newest database event", "all since the first switch off"])
def test_a_database_older_than_the_last_switch_off_takes_the_file_events(history, superuser, route, lost):
    """A head in the note that the database (restored from before it) does not hold."""
    _keep(3650)
    _first_on(history)
    head = history.connection.execute("SELECT chain_id, chain_hash FROM audit.chain_head").fetchone()
    first = history.filed(now=_ago(300))
    history.on()
    if lost == "the newest database event":
        head = history.connection.execute("SELECT id, hash FROM audit.event WHERE id = %s", (first,)).fetchone()
    _stored(history, _ago(200))
    _db_high(history)
    history.off()
    history.filed(now=_ago(100))
    superuser.execute("DELETE FROM audit.event WHERE id > %s", (head[0],))
    superuser.execute("UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s", (head[0], *head))
    _arrives(history, route)
    assert any("the file store's record accounts for them" in n for n in _verdict(history).notes)


def test_a_note_held_back_is_written_when_the_interval_ends(history, monkeypatch):
    repo.reset_high_note_throttle()
    monkeypatch.setattr(repo, "_HIGH_NOTE_INTERVAL_S", 3.0)    # longer than a forced write takes on a busy disk
    monkeypatch.setattr(repo, "flush_db_high_note", FLUSH)
    note = history.folder / "db-high.xml"
    assert write_db_high_note(700, force=True)
    assert not write_db_high_note(900)
    until = time.monotonic() + 20
    while 'id="900"' not in note.read_text(encoding="utf-8") and time.monotonic() < until:
        time.sleep(0.05)
    assert 'id="900"' in note.read_text(encoding="utf-8")
    repo.reset_high_note_throttle()


@pytest.fixture
def split_history(split_enterprise, connection) -> History:
    """One of the two filled Hubs, for the rows and histories that are many."""
    return History(split_enterprise, connection)


def _month(history: History, days: int):
    return history.folder / (_ago(days).strftime("%Y-%m") + ".xml")


@pytest.mark.parametrize("route", ["on", "convert"])
@pytest.mark.parametrize("damage", ["none", "oldest kept month", "first chained event", "two oldest months"])
@pytest.mark.parametrize("hub_was", ["never Enterprise, database anew", "switched off, database anew",
                                     "switched off, database still there"])
def test_damage_at_the_start_after_a_switch_off(split_history, superuser, route, damage, hub_was):
    """Retention with the note, passing the switch off's head, then a deletion at the start of the kept months."""
    history = split_history
    _keep(100)
    if hub_was.startswith("never"):
        _new_database(superuser)
        for _ in range(3):
            history.filed(now=_ago(300))
    else:
        history.off()
        history.on()
        history.filed(now=_ago(400))
        history.on()
        _stored(history, _ago(350))
        _db_high(history)
        history.off()
        history.filed(now=_ago(300))
    oldest = [history.filed(now=_ago(108)) for _ in range(3)]
    for days in (70, 40, 5):
        history.filed(now=_ago(days))
    assert events.EventStore(history.folder).prune(100)
    if damage == "oldest kept month":
        _month(history, 108).unlink()
    elif damage == "first chained event":
        _drop(history, oldest[0])
    elif damage == "two oldest months":
        _month(history, 108).unlink()
        _month(history, 70).unlink()
    if hub_was.endswith("anew"):
        _new_database(superuser)
    if damage == "none":
        _arrives(history, route)
    elif route == "convert":
        _done, report = history.convert()
        assert chain_findings(report), report.findings
    else:
        try:
            history.on()
        except event_import.SwitchOnStopped:
            return
        assert not _verdict(history).ok


@pytest.mark.parametrize("route", ["on", "convert"])
def test_the_month_before_a_head_cannot_be_told_from_a_sound_hub(split_history, superuser, route):
    history = split_history
    _keep(3650)
    history.off()
    history.on()
    history.filed(now=_ago(300))
    history.filed(now=_ago(60))
    history.on()
    _stored(history, _ago(30))
    _db_high(history)
    history.off()
    history.filed(now=_ago(5))
    assert events.EventStore(history.folder).prune(100)
    _month(history, 60).unlink()
    _new_database(superuser)
    _arrives(history, route)


class _Dead(BaseException):
    """The process is gone: nothing catches it."""


@pytest.mark.parametrize("database_", ["made anew", "still there"])
@pytest.mark.parametrize("step", ["carry", "note_database_head", "_put_chain_head_raw"])
def test_a_switch_off_killed_at_any_step_leaves_a_trail_that_passes(history, superuser, monkeypatch, step, database_):
    _keep(3650)
    _first_on(history)
    history.filed(now=_ago(300))
    history.filed(now=_ago(200))
    history.on()
    _stored(history, _ago(150))
    _db_high(history)

    def killed(*_args, **_kwargs):
        raise _Dead

    with monkeypatch.context() as patched:
        patched.setattr(EventStore, step, killed)
        with pytest.raises(_Dead):
            history.off()
    history.off()                       # the switch off is run again
    history.filed(now=_ago(60))
    history.filed(now=_ago(60))
    _retention_takes_both_older_months(history)
    if database_ == "made anew":
        _new_database(superuser)
    _arrives(history, "on")


def _tried(history: History) -> tuple[bool, str]:
    """A switch on and the verifier, rolled back."""
    found = (True, "")
    with history.connection.transaction() as trial:
        try:
            history.on()
        except event_import.SwitchOnStopped as e:
            found = (False, str(e))
        else:
            found = (bool(_verdict(history).ok), "the trail does not verify")
        raise psycopg.Rollback(trial)
    return found


def _switch_off(history: History, drawn, how: str, monkeypatch) -> None:
    """A switch off; "killed": cut off before or after one of its writes, then run again."""
    conn = None if how == "unreachable" else history.connection
    if how == "killed":
        step = drawn.choice(["carry", "note_database_head", "_put_chain_head_raw"])
        real, after = getattr(EventStore, step), drawn.random() < .5

        def killed(*args, **kwargs):
            if after:
                real(*args, **kwargs)
            raise _Dead

        with monkeypatch.context() as patched:
            patched.setattr(EventStore, step, killed)
            with pytest.raises(_Dead):
                event_import.carry_to_files(conn=conn, events_dir=history.folder)
    event_import.carry_to_files(conn=conn, events_dir=history.folder)


def _note_of_the_database(history: History) -> None:
    if history.connection.execute("SELECT chain_id FROM audit.chain_head").fetchone()[0]:
        _db_high(history)


def _chained_files(history: History) -> bool:
    return any(e.get("entry_hash") for e in event_import._read_all_file_events(EventStore(history.folder)))


# the first seed of each of the four parts of the random histories, and how many of each run here
SEEDS = [first + n for first in (5000, 6000, 7000, 8000) for n in range(5)]


@pytest.mark.parametrize("seed", SEEDS)
def test_random_sound_histories_pass(split_history, superuser, monkeypatch, seed):
    """Months of events of both kinds, Enterprise on and off several times, the database kept, lost while on or made
    anew, its note behind, switch offs and prunes cut off, `keep_days` raised and lowered, Hubs from before the note or
    the heads. Nothing is deleted by hand, so the only stop is the one with a date, where there is no note."""
    history, drawn = split_history, random.Random(seed)
    store = EventStore(history.folder)
    unlink = sqlite_backend._Dir.unlink_name
    if drawn.random() < .5:
        _new_database(superuser)        # a home Hub at the start
    else:
        history.off()
        history.on()
        _stored(history, _ago(2300))
        _note_of_the_database(history)
        _switch_off(history, drawn, "reachable", monkeypatch)
    on, day, keep_days = False, 2200, drawn.choice([60, 200, 400])
    headless_until = drawn.randint(300, 1800) if drawn.random() < .35 else 9999
    noteless_until = (drawn.randint(headless_until, 2000)
                      if headless_until < 1800 and drawn.random() < .5 else 9999)

    def upgrade() -> None:
        """What the older versions did not keep, until the Hub was updated."""
        if noteless_until != 9999 and day > noteless_until:
            (history.folder / "pruned.xml").unlink(missing_ok=True)
        elif headless_until != 9999 and day > headless_until:
            _strip_heads(history)

    def ask() -> None:
        if not _chained_files(history):
            return
        _keep(keep_days)
        ok, words = _tried(history)
        dated = not (history.folder / "pruned.xml").exists() and "It passes from" in words
        assert ok or dated, (day, keep_days, words, imports.file_trail(history.folder))

    while day > 1:
        for _ in range(drawn.choice([0, 1, 1, 2, 4])):
            chained = drawn.random() < .6
            if on:
                _stored(history, _ago(day))
                if drawn.random() < .8:             # else the note stays behind, as its 10 s limit allows
                    _note_of_the_database(history)
            elif chained:
                history.filed(now=_ago(day))
            else:
                _unchained(history, _ago(day))
        day -= drawn.choice([3, 9, 20, 40, 40, 95, 200, 450])
        if day < 1:
            break
        if drawn.random() < .25:
            keep_days = drawn.choice([30, 60, 120, 400, 1000])
        what = drawn.random()
        if on:
            if what < .5:
                lost = drawn.random() < .3
                how = "unreachable" if lost else drawn.choice(["reachable", "reachable", "unreachable", "killed"])
                _switch_off(history, drawn, how, monkeypatch)
                on = False
                upgrade()
                if lost:
                    _new_database(superuser)
            continue
        if what < .55:
            left = drawn.randint(0, 3) if drawn.random() < .3 else None      # month files gone before the prune stops
            with monkeypatch.context() as patched:
                if left is not None:
                    gone: list[str] = []

                    def stopping(folder, name, left=left, gone=gone):
                        if name.endswith(".xml") and len(gone) == left:
                            raise _Killed()
                        gone.append(name)
                        unlink(folder, name)

                    patched.setattr(sqlite_backend._Dir, "unlink_name", stopping)
                try:
                    store.prune(keep_days, now=_ago(day))
                except _Killed:
                    pass
            upgrade()
        elif what < .65:
            _new_database(superuser)
        if drawn.random() < .3:
            ask()
            if drawn.random() < .7 and _tried(history)[0]:
                history.on()
                _stored(history, _ago(day))
                _note_of_the_database(history)
                on = True
    if on:
        _switch_off(history, drawn, "reachable", monkeypatch)
        history.filed(now=_ago(1))
    if not _chained_files(history):
        return
    ask()
    if not _tried(history)[0]:
        return                          # the dated stop
    done, report = history.convert()
    if done.refused:
        report = cv.validate(history.connection, RUN, history.source, imports.ADAPTERS,
                             accepted=tuple(cv.line_digest(cv.refusal_line(x)) for x in done.refused))
    assert report.ok, cv.describe(report)


def _held(monkeypatch) -> None:
    """The database as a move holds it: every guarded store is refused."""
    def refuse(code, *args, **kwargs):
        raise dm.DatastoreRefused("migrating", code, mode=dm.MIGRATING)

    store.reset_for_tests()
    monkeypatch.setattr(dm, "guard_store", refuse)


def test_a_move_reads_the_audit_retention_over_its_own_connection(history, monkeypatch, caplog):
    removed, kept = _long_off(history)
    _keep(3000)
    saved = policy.load_policy()
    saved["siem"]["retention_days"] = 365
    policy.save_policy(saved)
    assert watch.keep_days_now(config.load()) == 365
    _held(monkeypatch)
    with history.connection.cursor() as cur:
        assert watch.keep_days_now(config.load(), cur) == 365
    with pytest.raises(dm.DatastoreRefused):        # anybody else is refused, never answered with events.keep_days
        watch.keep_days_now(config.load())
    done, report = history.convert()
    assert report.ok, cv.describe(report)
    assert "retention could not be read" not in caplog.text


@pytest.mark.parametrize("refusal", [dm.DatastoreRefused("migrating", mode=dm.MIGRATING), RestorePendingError()],
                         ids=["a move", "a restore"])
def test_the_watcher_deletes_no_event_while_the_database_is_held(monkeypatch, caplog, refusal):
    def refuse(**kwargs):
        raise refusal

    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg: True)
    monkeypatch.setattr(policy, "load_policy", refuse)
    pruned: list[int] = []
    monkeypatch.setattr(events, "prune", pruned.append)
    loop = watch.Loop()
    for _ in range(2):
        watch._attempt(loop._paused, "prune", loop._prune)
    assert pruned == [] and loop._last_prune is None
    told = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(told) == 1 and "paused" in told[0].getMessage() and told[0].exc_info is None
