"""D787: no stop of the check of the event trail comes without a list and a word, whatever the check finds. With a
real PostgreSQL."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from test_w01_t06_8_chain import RUN, History, _edit, connection, no_late_note, superuser  # noqa: F401 - fixtures
from test_w01_t06_8_trail import _activate, _ago, _keep, _new_database, _unchained, _verdict
from test_w01_t06_8_word import CODE, _notes, _stop, _upgraded_from_the_release, word_folder  # noqa: F401 - fixture

from spoolwarden.enterprise import db_cli
from spoolwarden.enterprise.siem import formatters
from spoolwarden.enterprise.store import admin_ops, conversion_recovery as recovery, conversion_validate as cv
from spoolwarden.enterprise.store import event_import, trail_word
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.import_adapters import events

PARTY = {"type": "hub", "id": "x", "name": "X"}     # a subject a file event takes


@pytest.fixture
def history(split_enterprise, connection) -> History:
    return History(split_enterprise, connection)


def _trail(history) -> int:
    """A trail the database holds, then off with one file event waiting; the id of a database event in it."""
    history.off()
    history.on()
    ident = history.stored()
    history.stored()
    history.off()
    history.filed()
    return ident


def _passes_with_the_word(history, kind: str) -> str:
    """The switch on stops with a list holding an entry of `kind`; its word lets it on, and the trail verifies from
    then on, after another switch off and on too. Answers the list."""
    words, code = _stop(history)
    assert f"; {kind}: {trail_word.KINDS[kind]}" in words, words
    assert "ask for support" not in words and "Do not change the event files." in words
    trail_word.give(code, "owner")
    history.on()
    trail_word.clear()
    assert "not explained" in _notes(history)
    history.stored()
    history.off()
    history.filed()
    history.on()
    assert "not explained" in _notes(history)
    return words


def _retype(superuser, ident: int, text: str) -> None:
    superuser.execute("UPDATE audit.event SET value_values = ARRAY[%s] WHERE id = %s", (text, ident))


def test_a_changed_database_event_is_listed_as_changed_and_stays_said(history, superuser):
    ident = _trail(history)
    _retype(superuser, ident, "tablet")
    _passes_with_the_word(history, "changed")
    assert f"events {ident} to {ident}: not explained; {trail_word.KINDS['changed']}" in _notes(history)
    _retype(superuser, ident, "watch")                  # changed once more: the old word does not cover it
    found = _verdict(history)
    assert not found.ok and [b["kind"] for b in found.breaks] == ["changed"]


def test_an_event_without_its_hash_is_listed(history, superuser):
    ident = _trail(history)
    superuser.execute("UPDATE audit.event SET hash = NULL, prev_hash = NULL, security = false WHERE id = %s", (ident,))
    _passes_with_the_word(history, "unhashed")


@pytest.mark.parametrize("damage", ["changed", "unhashed"])
def test_a_damaged_file_event_is_taken_as_it_is_and_listed(history, damage):
    _trail(history)
    ident = history.filed()
    history.filed()
    _edit(history, ident, lambda block: block.replace("phone", "tablet") if damage == "changed"
          else block.replace(' hash="', ' was="'))
    _passes_with_the_word(history, damage)


@pytest.mark.parametrize("where", ["name", "value"])
def test_an_event_too_long_for_its_column_is_named_with_what_is_kept(history, where):
    _trail(history)
    subject = {**PARTY, "name": "n" * 1001} if where == "name" else PARTY
    value = "v" * 4001 if where == "value" else "phone"
    ident = EventStore(history.folder).write("device.paired", subject, {"type": "hub"}, {"kind": value})["id"]
    history.filed()
    _passes_with_the_word(history, "too_long")
    column, limit = ("subject_name", 1000) if where == "name" else ("value_values[1]", 4000)
    kept = history.connection.execute(f"SELECT {column} FROM audit.event WHERE id = %s", (ident,)).fetchone()[0]
    assert len(kept) == limit and kept.endswith("...")


@pytest.mark.parametrize("kind", ["refused", "owner_kind"])
def test_a_file_event_the_database_cannot_take_is_named_and_the_conversion_agrees(history, kind):
    _trail(history)
    store = EventStore(history.folder)
    if kind == "refused":
        ident = history.filed()
        _edit(history, ident, lambda block: block.replace('name="kind"', 'name="Not A Name"'))
    else:
        ident = store.write("audit.pruned", PARTY, {"type": "hub"}, {"partition": "events-files"})["id"]
    history.filed()
    _passes_with_the_word(history, kind)
    assert not history.connection.execute("SELECT 1 FROM audit.event WHERE id = %s", (ident,)).fetchone()
    assert f"events {ident} are in the event files and were not taken" in _notes(history)


def test_a_chain_head_that_names_no_event_is_listed(history, superuser):
    history.off()
    history.on()
    history.stored()
    history.off()
    superuser.execute("UPDATE audit.chain_head SET chain_hash = decode(repeat('ab', 32), 'hex')")
    assert [b["kind"] for b in _verdict(history).breaks] == ["head"]
    _done, report = history.convert()
    assert f"; head: {trail_word.KINDS['head']}" in report.way_on, report.way_on
    trail_word.give(CODE.search(report.way_on)[1], "root")
    report = cv.validate(history.connection, RUN, history.source, events.ADAPTERS)
    assert not [f for f in report.findings if f.table.startswith("audit.")], report.findings
    assert any("not explained" in line for line in report.holes), report.holes


def test_a_prune_log_entry_no_record_shows_is_listed(history, superuser):
    _trail(history)
    superuser.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days)"
                      " VALUES ('audit.event_y2001m01', 1, decode(repeat('ab', 32), 'hex'), 1, 365)")
    _passes_with_the_word(history, "prune_log")


def test_a_prune_log_entry_whose_records_month_was_dropped_is_not_unmatched(history, superuser):
    """Finding 1: one old event moves the oldest date back; retention has removed the record since."""
    _keep(3650)
    history.off()
    history.on()
    history.off()
    history.filed(now=_ago(60))                      # the oldest date the trail shows
    history.on()
    insert = ("INSERT INTO audit.prune_log (at, partition_name, below_id, anchor_hash, removed, keep_days)"
              " VALUES (%s, %s, 1, decode(repeat('ab', 32), 'hex'), 1, 365)")
    superuser.execute(insert, (_ago(10), "audit.event_y2001m01"))
    dropped = _ago(10)
    superuser.execute(insert, (datetime.now(timezone.utc), f"audit.event_y{dropped.year}m{dropped.month:02d}"))
    found = _verdict(history)
    assert [b["detail"] for b in found.breaks if "y2001m01" in b["detail"]] == [], found.breaks


def test_a_named_gap_retention_has_widened_still_verifies(history, superuser):
    """Finding 2: the event beside a gap the word let pass has a wrong clock, and its month is dropped."""
    _keep(3650)
    history.off()
    history.on()
    history.off()
    history.filed(now=_ago(40))
    gone = history.filed(now=_ago(40))
    wrong = history.filed(now=_ago(2500))
    history.filed(now=_ago(40))
    _edit(history, gone, lambda block: "")
    trail_word.give(_stop(history)[1], "owner")
    history.on()
    trail_word.clear()
    history.retention()
    assert not history.connection.execute("SELECT 1 FROM audit.event WHERE id = %s", (wrong,)).fetchone()
    _notes(history)


def test_a_month_put_back_after_it_was_named_lost_converts(history, superuser):
    """Finding 3."""
    _keep(3650)
    history.off()
    history.on()
    history.stored()
    history.off()
    history.filed(now=_ago(70))
    history.filed(now=_ago(1))
    month = sorted(history.folder.glob("20*.xml"))[-1]
    aside = month.read_bytes()
    month.unlink()
    _new_database(superuser)
    history.on()
    history.stored()
    assert "are named by the event files" in _notes(history)
    month.write_bytes(aside)
    history.off()
    history.filed()
    words = ""
    try:
        history.on()
    except event_import.SwitchOnStopped as stopped:
        words = str(stopped)
        trail_word.give(CODE.search(words)[1], "owner")
        history.on()
        trail_word.clear()
    assert "are in the event files and were not taken" in _notes(history)
    history.off()
    history.filed()
    _done, report = history.convert()
    assert report.ok, report.findings


def test_a_file_event_at_an_id_retention_passed_is_named(history, superuser):
    """Finding 4: retention is not assumed for an event of a month it never dropped."""
    history.off()
    history.on()
    history.off()
    ids = [history.filed(), history.filed()]
    superuser.execute("UPDATE audit.chain_head SET last_id = last_id + 20000")
    superuser.execute("INSERT INTO audit.prune_log (at, partition_name, below_id, anchor_hash, removed, keep_days)"
                      " VALUES (%s, 'audit.event_y2001m01', 30000, decode(repeat('ab', 32), 'hex'), 1, 365)",
                      (_ago(2500),))                   # a busy database's retention: an old month, high ids
    history.on()
    assert f"events {ids[0]}-{ids[1]} are in the event files and were not taken" in _notes(history)


def test_an_unhashed_file_event_whose_id_another_event_holds_is_named(history, superuser):
    history.off()
    history.on()
    history.off()
    ident = _unchained(history, _ago(3))
    superuser.execute("UPDATE audit.chain_head SET last_id = %s", (ident - 1,))
    assert history.stored() == ident
    history.on()
    assert f"events {ident} are in the event files and were not taken" in _notes(history)


def test_a_gap_before_a_row_the_database_wrote_is_not_an_older_versions(history, superuser):
    """Finding 5: only a gap that what came from the files follows can be an import's."""
    history.off()
    history.on()
    ids = [history.stored() for _ in range(3)]
    superuser.execute("DELETE FROM audit.event WHERE id = %s", (ids[1],))
    _upgraded_from_the_release(superuser)
    history.off()
    history.filed()
    words, _code = _stop(history)
    assert f"events {ids[1]} to {ids[1]};" in words and "; link: " in words


def test_a_switch_on_with_nothing_to_import_lists_what_does_not_verify(history, superuser):
    history.off()
    history.on()
    ids = [history.stored() for _ in range(3)]
    superuser.execute("DELETE FROM audit.event WHERE id = %s", (ids[1],))
    words, code = _stop(history)
    assert f"events {ids[1]} to {ids[1]};" in words
    trail_word.give(code, "owner")
    history.on()
    assert "not explained" in _notes(history)


def test_a_dropped_month_takes_no_event_above_the_id_it_was_dropped_below(history, superuser):
    history.off()
    history.on()
    at = _ago(10)
    superuser.execute("INSERT INTO audit.prune_log (partition_name, below_id, anchor_hash, removed, keep_days)"
                      " VALUES (%s, 5000, decode(repeat('ab', 32), 'hex'), 1, 365)",
                      (f"audit.event_y{at.year}m{at.month:02d}",))
    files = [(ident, None, "device.paired", at.strftime("%Y-%m-%dT%H:%M:%SZ")) for ident in (4000, 6000)]
    with history.connection.cursor() as cur:
        records = trail_word.named_records(cur, files, [], 10_000)
    assert [r["ids"] for r in records if r["partition"] == trail_word.PASSED] == ["6000"]


def test_every_failure_of_the_conversions_check_has_its_line_and_the_word(history, superuser):
    """Finding 6."""
    ident = _trail(history)
    _retype(superuser, ident, "tablet")
    _done, report = history.convert()
    assert not report.ok and "; changed: " in report.way_on and "ask for support" not in report.way_on
    trail_word.give(CODE.search(report.way_on)[1], "root")
    report = cv.validate(history.connection, RUN, history.source, events.ADAPTERS)
    assert report.ok, report.findings
    assert any("not explained" in line for line in report.holes), report.holes
    _activate(history)
    assert "not explained" in _notes(history)


@pytest.mark.parametrize("kind", ["chain", "collision"])
def test_the_collision_line_is_shown_only_for_a_collision(tmp_path, monkeypatch, kind):
    report = cv.Report(findings=[cv.Finding("", "audit.event", "[9]", kind)], way_on="")
    monkeypatch.setattr(cv, "validate_frozen", lambda owner, run: report)
    run = SimpleNamespace(source=SimpleNamespace(state=tmp_path / "state"))
    (tmp_path / "state").mkdir()
    with pytest.raises(recovery.freezer.FreezeRefused) as told:
        recovery._validate(None, run)
    assert ("For a collision" in str(told.value)) == (kind == "collision")


@pytest.mark.parametrize("where", ["in the whole check", "at one event"])
def test_a_failure_nobody_foresaw_is_listed_with_its_text_and_has_a_word(history, monkeypatch, where):
    ident = _trail(history)
    if where == "in the whole check":
        def broken(*_args, **_kw):
            raise RuntimeError("no such thing")
        monkeypatch.setattr(formatters, "usable_anchor_times", broken)
    else:
        real = formatters._verify_one_row

        def broken(row):
            if int(row["id"]) == ident:
                raise RuntimeError("no such thing")
            return real(row)
        monkeypatch.setattr(formatters, "_verify_one_row", broken)
    words, code = _stop(history)
    assert f"; other: {trail_word.KINDS['other']}: RuntimeError: no such thing" in words, words
    if where == "at one event":         # named at that event, so the rest of the trail is still checked
        assert any(f"events {ident} to {ident};" in line and "RuntimeError" in line for line in words.splitlines()), words
    trail_word.give(code, "owner")
    history.on()
    assert "not explained" in _notes(history)


def test_audit_verify_prints_every_entry(monkeypatch):
    found = trail_word.entry("changed", 4, 4, mark="m")
    result = admin_ops.AuditVerifyResult(ok=False, count=3, first_id=1, last_id=9, anchors=0, pruned_below=0,
                                         prune_log_unmatched=0, broken_id=4, breaks=(found,))
    monkeypatch.setattr(admin_ops, "audit_verify", lambda anchors=(): result)
    said: list[str] = []
    assert db_cli._cmd_audit_verify(SimpleNamespace(anchors=None), err_line=said.append) == 1
    assert f"  {trail_word.line_of(found)}" in said
