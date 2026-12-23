"""T06-8, D708 (A) and D713: a conversion passes exactly when the Hub's own verifier accepts the trail as the activation
leaves it, and a gap the file store's retention left is recorded and accepted only as recorded. Real events of both
writers on the two filled Hubs with a real PostgreSQL; the verifier's own rules on rows made here."""
from __future__ import annotations

import os
import stat
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import Database, _dump, _interrupted, database  # noqa: F401 - database is a fixture
from test_w01_t06_8_chain import RUN, History, _edit, chain_findings, connection, history, superuser  # noqa: F401

from spoolwarden import config, datastore_mode as dm, event_kinds, events, hostlayout
from spoolwarden.enterprise import db_cli, siem
from spoolwarden.enterprise.siem import formatters
from spoolwarden.enterprise.store import activation, admin_ops, cluster, event_import, migrate
from spoolwarden.enterprise.store import conversion_files as files
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.events import sqlite_backend
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.import_adapters import events as imports

NOW = datetime.now(timezone.utc).replace(microsecond=0)     # the time the histories are told from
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
    assert named and not any(line.endswith("chain ") for line in named), report.findings
    recorded = history.connection.execute("SELECT domains->>'event_removal' FROM sw_meta.migration_run").fetchone()[0]
    assert (recorded is None) == (broken != "missing"), "only a sound gap is recorded"     # `missing` lies beside it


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
        _edit(history, ident, lambda block: "")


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
    assert "ask for support" in words and "keep_days" not in words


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
    assert f"events.keep_days to {(datetime.now(timezone.utc) - month).days} or less" in words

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
