"""What `spoolwarden status` and `web status` check, as data: rows the CLI prints and the setup console's Overview
shows. `rows()` yields as it goes, so the terminal shows each line when its check ends; `collect()` is the list.

A row's text may hold addresses (the station's, the public URL). The console's Overview answers without
the setup code, so it shows them through `redact.text` unless the code was given.
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import contextlib
import contextvars
import json
import os
import re
import stat
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Iterable, Iterator

from . import address_texts, cli_credentials, config, database_ask, datastore_mode, datastore_status, demo, hostlayout, iso_time, modules, moved_store, output, pairing, remote, setting_keys
from .station.page import catalogue_text

OK, FAIL, INFO, DETAIL = "ok", "fail", "info", "detail"     # the states a Row can have
BACKUP_STALE = timedelta(days=2)     # a converted Hub shows a nightly that has finished nothing for this long
BACKUP_EVENTS = 50                   # how many backup results the Checks row looks through
_RESTORED_KINDS = ("hub.restored", "audit.restored")  # a restore of files, and of a moved Hub's database
BACKUP_FIRST_DAY = timedelta(days=1)  # after the database is bound, no backup result yet is a note, not a fault
_MARKS = {"OK": OK, "--": INFO}         # a printed mark -> its state, for marks other than the state words


BUILD_UNIT = "filament-kit-build.service"  # the preset build's unit, asked how its last run ended
LIBRARY_UNIT = "filament-kit-library.service"  # the catalog update's unit, asked the same
LIBRARY_TIMER = "filament-kit-library.timer"   # its timer: when the next try is
# uninstall.sh's mark of a full removal under way; its folder is TRUST_DIR of enterprise/store/reverse_export.py
_REMOVAL_MARK = Path("/etc/spoolwarden-export-trust/database-removed")
_REMOVAL_MARK_LIMIT = 64 * 1024  # a mark above this is not read
_ROOT_UID = 0                    # whose mark names a command; tests stand in for root
# unit -> what systemd said of it, held while one `collect` runs
_ASKED_UNITS: contextvars.ContextVar[dict[str, dict[str, str]] | None] = contextvars.ContextVar("asked_units", default=None)
UNITS_KEEP_S = 15.0    # how long the Hub keeps the job units' answer that holds no failed unit
_KEEP_UNITS: contextvars.ContextVar[bool] = contextvars.ContextVar("keep_units", default=False)    # set in kept_unit_answers
_REPORT_PROPERTIES = ("ActiveState", "Result", "ExecMainStatus", "ExecMainStartTimestampMonotonic",  # asked of the
                      "InactiveEnterTimestampMonotonic")                  # backup unit and the job units
# (units asked, properties) -> (when asked, on time.monotonic(); the answer of each unit)
_unit_answers: dict[tuple[frozenset[str], tuple[str, ...]], tuple[float, dict[str, dict[str, str]]]] = {}


@dataclass(frozen=True)
class Row:
    state: str              # ok, fail, info (a note, not a check), detail (a line under the row before)
    text: str               # what was found
    fix: str = ""           # what the owner does about it ("" = nothing to do)
    action: str = ""        # what the console can do about it, by its own name ("" = nothing)
    group: str = ""         # the heading the Overview files it under; `print_rows` does not print it
    key: str = ""           # who the row is, the same whether it is OK or needs a look: `<group>.<name>`, unique in a run


class UnreadRow(Row):
    """A row made while something it is made from could not be read: the watcher neither raises nor clears its alert.
    The fields are a Row's, so it reads and prints as one."""

    unread = True      # what the watcher asks a row; not a field, so the status JSON is unchanged


class SyncWaitRow(Row):
    """The Slicer presets row of a wait for a silent sync PC. Its words name no PC, so shared status, reports and alert
    history keep the name back; `named_sync_wait` has the row with it."""


def _unread(row: Row) -> Row:
    return UnreadRow(**vars(row)) if type(row) is Row else row


def _marked(source: Iterable[Row], settings: bool = False) -> Iterator[Row]:
    """The rows of one source, each marked unread when a read failed while it was made, or when the source depends on
    the settings (`settings`) and they could not be read."""
    before = database_ask.misses()
    for r in source:
        r = _ended_move(r)
        yield _unread(r) if database_ask.misses() != before or settings and database_ask.short() else r
        before = database_ask.misses()


def _ended_move(row: Row) -> Row:
    """`row`, or, when it tells of a move that runs although the move has stopped, the row with the stopped run's words.
    Some rows get their words from a module's own answer, past `datastore_status.refusal_fields`."""
    running, wait = datastore_mode.REASONS["migrating"], datastore_mode.ACTIONS["migrating"]
    said = datastore_status.stopped_move("migrating") if running in row.text or row.fix == wait else None
    if not said:
        return row
    return replace(row, text=row.text.replace(running, said[0]), fix=said[1])


def _in(group: str, source: Iterable[Row]) -> Iterator[Row]:
    """The rows of `source` filed under `group`; a row that already has a group keeps it."""
    for r in source:
        yield r if r.group else replace(r, group=group)


# The headings of the Hub page's Overview, in its order; a row's group is one of these
GROUPS = ("Hub", "Label Reader", "Weigh Station", "Devices", "Printers", "Slicer presets", "Filament Catalog")   # the Overview headings, in order
_WORDS = {OK: "OK", FAIL: "needs a look", INFO: "note"}      # the design, command line: the code's values as the words people read


def _grouped(rows: list[Row]) -> list[tuple[str, list[Row]]]:
    """The rows under their headings, the groups in the Overview's order and the rows of each in the order they came.
    Rows with no group (`web status`) come last, with no heading."""
    known = {g: [r for r in rows if r.group == g] for g in GROUPS}
    other = [r for r in rows if r.group not in known]
    return [(g, rs) for g, rs in known.items() if rs] + ([("", other)] if other else [])


def _fours(text: str) -> str:
    """A long run of hex digits (a certificate fingerprint) in groups of four, which can be read aloud and wrapped
    (CLI-9, the design, command line); nothing else is touched."""
    return re.sub(r"[0-9A-Fa-f]{32,}", lambda m: " ".join(m[0][i:i + 4] for i in range(0, len(m[0]), 4)), text)


def checks_settings() -> tuple[dict, bool]:
    """The settings the Checks are read with, and whether the database did not answer (a missing database.xml
    included): then these are the settings a service starts on over the defaults, so that the rows still come. The scope
    keeps that too, so every row made from them is marked unread."""
    try:
        return config.load(), False
    except moved_store.Unreachable:     # no default name: an unknown one stays unknown
        database_ask.settings_short()
        defaults = {k: v for k, v in config.DEFAULTS.items() if k != "server_name"}
        return config._merge(defaults, config.load_short()), True


def _switching_row(key: str, group: str) -> Row | None:
    """While a switch-on runs, what the page says, in the place of anything about a database that is not there."""
    if not datastore_mode.switching_on():
        return None
    fields = datastore_mode.refusal_fields(datastore_mode.switch_on_refusal())
    return UnreadRow(FAIL, fields["message"], fields["action"] or "", group=group, key=key)


def _unread_row(what: str, key: str, group: str) -> Row:
    if (switching := _switching_row(key, group)) is not None:
        return switching
    why, fix = database_ask.say_unread()
    return UnreadRow(FAIL, f"{what} could not be read ({why}).", fix, group=group, key=key)


def header_line(cfg: dict | None = None) -> str:
    """`Spoolwarden 0.5.2 · Workshop hub · server`: the version, the Hub's display name and the setup."""
    from . import updates
    cfg = cfg if cfg is not None else checks_settings()[0]
    sep = output.sym("sep")
    return sep.join([f"Spoolwarden {updates.current_version()}", str(cfg.get("server_name") or "Hub"),
                     modules.mode_of(modules.enabled(cfg))])


def summary_line(rows: Iterable[Row]) -> str:
    """`2 need a look · 9 OK · 3 notes`: the rows counted by their word, none left out that has a count."""
    n = {w: 0 for w in _WORDS.values()}
    for r in rows:
        if r.state in _WORDS:
            n[_WORDS[r.state]] += 1
    parts = [f"{n['needs a look']} need{'s' if n['needs a look'] == 1 else ''} a look" if n["needs a look"] else "",
             f"{n['OK']} OK" if n["OK"] else "",
             f"{n['note']} note{'' if n['note'] == 1 else 's'}" if n["note"] else ""]
    return output.sym("sep").join(p for p in parts if p) or "No rows"


def row_dicts(rows: Iterable[Row]) -> list[dict]:
    """The rows as the Overview's reply holds them (`GET /setup/api/overview`): state, text, fix, action, group."""
    return [asdict(r) for r in rows]


def summary_counts(rows: Iterable[Row]) -> dict:
    """The summary line's counts, for `--json`: rows that need a look, rows that are fine, notes."""
    n = {w: 0 for w in _WORDS}
    for r in rows:
        if r.state in n:
            n[r.state] += 1
    return {"needs_a_look": n[FAIL], "ok": n[OK], "notes": n[INFO]}


def _needing_a_look(rows: list[Row]) -> list[Row]:
    """`--quiet`: the rows that need a look, each with the detail lines under it."""
    keep, on = [], False
    for r in rows:
        if r.state != DETAIL:
            on = r.state == FAIL
        if on:
            keep.append(r)
    return keep


def print_rows(rows: Iterable[Row], *, summary: bool = False, extra: dict | None = None) -> bool:
    """The rows as the command line shows them: a heading per group, then a glyph, the state word and the text
    of each row, a needs-a-look row followed by its `Fix:` line. Detail rows are aligned with the text. True when none
    needs a look. `--json`: the document `{"rows": [...], "summary": {...}}` instead; `--quiet`: only the rows that need
    a look, and no summary line."""
    rows = list(rows)
    if output.json_mode():
        output.emit({"rows": row_dicts(rows), "summary": summary_counts(rows), **(extra or {})})
        return not any(r.state == FAIL for r in rows)
    ok = not any(r.state == FAIL for r in rows)
    if output.quiet():
        rows, summary = _needing_a_look(rows), False
    lines: list[str] = []
    for group, members in _grouped(rows):
        if group:
            lines.append(output.paint(group, "bold", sys.stdout))
        for r in members:
            if r.state == DETAIL:
                text = r.text.strip()
                if text[:5].lower() == "fix: ":      # a fix that is its own line: the same word as the others
                    text = "Fix: " + text[5:]
                lines += output.status_row("", text)
            else:
                lines += output.status_row(_WORDS[r.state], _fours(r.text), r.fix if r.state == FAIL else "")
    if summary:
        lines += ["", summary_line(rows)]
    output.out_lines(lines)
    return ok


def station_rows(url: str) -> Iterator[Row]:
    yield from _in("Weigh Station", _station_rows(url))


def _station_rows(url: str) -> Iterator[Row]:
    from . import cli
    try:
        state = cli.StationClient(url, backoff=0).state()
    except moved_store.Unreachable:    # its pairing is in the database: not asked, so nothing is said of the station
        yield _unread_row("The Weigh Station", "weigh-station.answering", "Weigh Station")
        return
    except cli.StationUnreachable:
        yield Row(FAIL, f"Weigh Station not answering at {url}",
                  "check the Weigh Station machine: sudo systemctl status filament-kit-station"
                  + f"  (url {url})", key="weigh-station.answering")
        return
    yield Row(OK, f"Weigh Station answering at {url}", key="weigh-station.answering")
    # a fresh station has seen neither the reader nor the scale: informational, not a failure.
    # "tag" is always an object; its nfc_id stays null until the reader has read a tag.
    if not (state.get("tag") or {}).get("nfc_id"):
        yield Row(INFO, "Weigh Station reader not seen", key="weigh-station.reader")
    if not state.get("scale") and not state.get("last_weight"):
        yield Row(INFO, "Weigh Station scale not seen", key="weigh-station.scale")
    from .station import panel_setup      # how the panel is connected (Devices), a panel that is not there (Weigh Station)
    yield from panel_setup.panel_rows(checks_settings()[0], state, has_station=True)      # these rows carry their own groups


def satellite_rows(cfg: dict | None = None) -> Iterator[Row]:
    """The rows about the satellites' HTTPS (the design, command line), filed under Devices: a Weigh Station
    that is not on HTTPS or whose certificate is not the pinned one, and a tag source that answers only on plain HTTP or
    whose certificate changed. None of the calls raises."""
    yield from _in("Devices", _satellite_rows(cfg if cfg is not None else config.load()))


def _loopback(url: str) -> bool:
    from ipaddress import ip_address
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _address_of(url: str) -> str:
    from urllib.parse import urlsplit
    u = urlsplit(url)
    return f"{u.hostname}:{u.port}" if u.port else str(u.hostname)


def _satellite_rows(cfg: dict) -> Iterator[Row]:
    from . import station_client, tagsources
    addr_say = address_texts.say
    url = (cfg.get("station") or {}).get("url")
    try:
        seen = station_client.station_https(url) if url else None
    except moved_store.Unreachable:
        seen = None
        yield _unread_row("The Weigh Station's certificate", "devices.station-https", "Devices")
    # a station on this machine is called as it answers (pinned HTTPS once it has given its
    # fingerprint, plain HTTP before) and the not-on-HTTPS row is never shown for it; the changed-certificate row is
    if seen == "plain" and not _loopback(url):
        address = _address_of(url)
        reason = _plain_reason()
        if reason:
            text = addr_say("check_station_not_https_why", address=address, reason=reason)
            fix = addr_say("check_station_not_https_why_fix")
        else:
            text = addr_say("check_station_not_https_at", address=address)
            fix = addr_say("check_station_not_https_fix")
        yield Row(FAIL, address_texts.clean_line(text), fix, key="devices.station-https")
    elif seen == "changed":
        yield Row(FAIL, station_client.TEXT_STATION_CERT_CHANGED, station_client.TEXT_STATION_CERT_FIX,
                  key="devices.station-certificate")
    try:
        issues = tagsources.issues(cfg)
    except moved_store.Unreachable:    # the kept certificates are in the database
        issues = []
        yield _unread_row("The tag sources' certificates", "devices.tag-source-certificate", "Devices")
    for n, issue in enumerate(issues, 1):
        if issue["kind"] == "plain":      # the texts are tagsources' constants: the design's words, the catalogue's keys
            yield Row(FAIL, issue["text"], issue["fix"] or "", key=f"devices.tag-source-https-{n}")
        else:
            yield Row(FAIL, issue["text"], issue["fix"] or "", key=f"devices.tag-source-certificate-{n}")


def _plain_reason() -> str | None:
    """Why the Weigh Station that said hello last has no certificate, as one clean line (the hello route cleans it; a
    store written by hand or by an older Hub is cleaned again here)."""
    try:
        why = pairing.station_plain_reason()
    except (OSError, ValueError):
        return None
    return address_texts.clean_line(why) or None


def hardware_rows() -> Iterator[Row]:
    yield from _in("Printers", _hardware_rows())


def _hardware_rows() -> Iterator[Row]:
    """The printer hardware data (`bambu_hardware.xml`, `klipper_hardware.xml`; bundled + optional override): a failure
    per error (a refused override: the last good data stays in use), a note per warning (ignored unknown parts). The
    Klipper file only speaks when it has something to say."""
    from .bridge import hardware
    from .bridge.klipper import hardware as klipper_hardware
    yield from _klipper_hardware_rows(klipper_hardware)
    try:
        hw = hardware.load()
    except Exception as e:  # noqa: BLE001 - status reports, it does not crash
        if (refused := datastore_mode.refusal_from(e)) is not None:
            yield _refusal_row(refused, "printers.hardware-data")
            return
        yield Row(FAIL, f"printer hardware data could not be loaded ({type(e).__name__}: {e})",
                  key="printers.hardware-data")
        return
    if hw.errors:
        for n, e in enumerate(hw.errors, 1):
            yield Row(FAIL, f"printer hardware data: {e}",
                      f"fix or remove {hardware.override_path()} (the last good data is in use)",
                      key="printers.hardware-data" if n == 1 else f"printers.hardware-data.{n}")
    else:
        yield Row(OK, "printer hardware data loaded", key="printers.hardware-data")
    for n, w in enumerate(hw.warnings, 1):
        yield Row(INFO, f"printer hardware data: {w}", key=f"printers.hardware-data.note-{n}")


def rename_rows() -> Iterator[Row]:
    """A location or printer rename that stopped half-way, with the button that gives it up. Nothing when there is none,
    and no button while the inventory is being changed."""
    from . import rename_discard
    try:
        if _converted():    # ask first: unanswered, the plan reads as damaged and the check takes the inventory lock
            with moved_store.read():
                pass
        found = rename_discard.unfinished()
        busy = bool(found) and rename_discard.running()
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "hub.renames", "Hub")
        return
    except moved_store.Unreachable:
        yield _unread_row("Unfinished renames", "hub.renames", "Hub")
        return
    except Exception as e:  # noqa: BLE001 - the check says it could not look
        yield Row(FAIL, f"unfinished renames could not be read ({type(e).__name__}: {e})", group="Hub", key="hub.renames")
        return
    for item in [] if busy else found:
        yield Row(FAIL, catalogue_text("check_rename_unfinished", "Unfinished {what}", what=item.text),
                  catalogue_text("check_rename_unfinished_fix", "run the rename again to finish it, or discard it: the spools stay where they are"),
                  action=f"rename_discard:{item.kind}:{item.token}", group="Hub", key=f"hub.rename.{item.kind}")
        for number, line in enumerate((*item.left, *item.moved)[:20]):
            yield Row(DETAIL, line, group="Hub", key=f"hub.rename.{item.kind}.{number}")


def _not_changed(plans) -> str:
    """Each store of `plans` with what keeps it from being looked into or used."""
    from .enterprise.store.damaged_discard import _safe
    return "; ".join(f"{p.shown_path}: {' '.join([*map(_safe, p.blocked), p.advice])}" for p in plans)


def damaged_rows() -> Iterator[Row]:
    """D519: records a conversion would stop on (the preflight's own rule), with the command that removes them. Nothing
    when there are none, on PostgreSQL or while a conversion is unfinished; a store that cannot be read says so."""
    from .enterprise.store import damaged_discard
    try:
        plans = damaged_discard.check_plans()
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "hub.damaged-records", "Hub")
        return
    except Exception as e:  # noqa: BLE001 - the check says it could not look
        yield Row(FAIL, catalogue_text("check_damaged_unread", "Damaged records could not be looked for ({reason})",
                                       reason=damaged_discard._safe(f"{type(e).__name__}: {e}")), group="Hub",
                  key="hub.damaged-records")
        return
    plans = plans or []
    unread = [p for p in plans if p.unread]                 # stores that could not be looked into
    unused = [p for p in plans if not (p.unread or p.records or p.blocked)]     # sound, but the Hub cannot use them
    plans = [p for p in plans if not p.unread and (p.records or p.blocked)]
    used = bool(plans)                                      # the main row has the key `hub.damaged-records`
    if unread:
        yield Row(FAIL, catalogue_text("check_damaged_unread", "Damaged records could not be looked for ({reason})",
                                       reason=_not_changed(unread)), group="Hub",
                  key="hub.damaged-records.unread" if used else "hub.damaged-records")
    if unused:
        yield Row(FAIL, catalogue_text("check_damaged_unused", "The Hub cannot use a store a conversion reads ({reason})",
                                       reason=_not_changed(unused)), group="Hub",
                  key="hub.damaged-records.unused" if used or unread else "hub.damaged-records")
    if not plans:
        return
    count = sum(len(p.records) + len(p.blocked) for p in plans)
    fix = catalogue_text("check_damaged_records_fix", "run: sudo {command} datastore discard-damaged. It lists them, "
                         "keeps a copy of each file and removes only them; a file it cannot read as a whole it leaves "
                         "for a restore from a backup")
    if any(p.code == damaged_discard.SLOT_MAP and not p.fix for p in plans):     # mapping again cannot mend the folder
        fix = catalogue_text("check_damaged_records_slot_map", "for a slot map, mapping that printer's slots again in "
                             "the Hub is enough. Otherwise {fix}", fix=fix)
    waiting = [p.shown_path for p in plans if p.unfinished]     # a journal a power cut left: SQLite settles it
    if waiting:
        fix = catalogue_text("check_damaged_records_unfinished", "a write to {path} was left unfinished, for example "
                             "by a power cut, and the Hub finishes or undoes it by itself at its next save: open the "
                             "Hub's page or try again in a moment, and restore that file from a backup only if this "
                             "stays. Otherwise {fix}", path=", ".join(waiting), fix=fix)
    yield Row(FAIL, catalogue_text("check_damaged_records", "{count} damaged records would stop a conversion to "
                                   "PostgreSQL", count=str(count)), fix, group="Hub", key="hub.damaged-records")
    lines = [f"{p.shown_path}: {damaged_discard._safe(line)}" for p in plans
             for line in (*(r.line for r in p.records), *p.blocked, *([p.fix] if p.fix else []))]
    for number, line in enumerate(lines[:20]):
        yield Row(DETAIL, line, group="Hub", key=f"hub.damaged-records.{number}")


def settlement_rows() -> Iterator[Row]:
    """The ended prints whose filament the Hub cannot settle: a damaged record that was set aside, and prints that cannot
    be saved (known only to the Hub process: `status` does not see them). Nothing when all is well."""
    from .bridge import settlement
    try:
        damaged, kept = settlement.damaged(), settlement.kept_count()
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "printers.settlement", "Printers")
        return
    except moved_store.Unreachable:
        yield _unread_row("Print records", "printers.settlement", "Printers")
        return
    except OSError as e:
        yield Row(FAIL, f"print records could not be read ({type(e).__name__}: {e})", group="Printers", key="printers.settlement")
        return
    if damaged:
        yield Row(FAIL, catalogue_text("check_settlement_damaged", "{count} damaged print records are set aside; nothing is taken off a spool for them", count=str(len(damaged))),
                  catalogue_text("check_settlement_damaged_fix", "check the weights of the spools that were printing, then remove the files"),
                  group="Printers", key="printers.settlement-damaged")
        for i, path in enumerate(damaged[:5]):
            yield Row(DETAIL, str(path), group="Printers", key=f"printers.settlement-damaged.{i}")
    if kept:
        yield Row(FAIL, catalogue_text("check_settlement_unsaved", "{count} ended prints cannot be saved; nothing is taken off a spool for them yet", count=str(kept)),
                  catalogue_text("check_settlement_unsaved_fix", "free disk space or make the Hub's state folder writable; until then do not stop the Hub, which has them only in memory"),
                  group="Printers", key="printers.settlement-unsaved")


KLIPPER_USAGE_KEY = "printers.klipper-usage"     # the row of Klipper jobs the ledger does not have (TF-15)


def klipper_usage_rows() -> Iterator[Row]:
    """ENTERPRISE_PG: Klipper jobs without a job id, which are not recorded, and printers whose jobs wait to be taken up
    from the ledger's marker, and jobs the inventory refused. Read from the Hub's table (0071), so the CLI's `status`
    shows them too; nothing when all is well."""
    from .bridge.klipper import usage as kusage
    try:
        unidentified, refused, waiting = kusage.counts()
    except Exception:  # noqa: BLE001 - the Checks list goes on; the counts are shown when they can be read
        return
    if unidentified:
        yield Row(FAIL, catalogue_text("check_klipper_unidentified", "{count} Klipper jobs had no job id and are not in the usage history", count=str(unidentified)),
                  catalogue_text("check_klipper_unidentified_fix", "Moonraker took the filament off; check those spools' weights, and that Moonraker's [history] is on. Then mark them as seen: Mark as seen, in Checks on the Hub page, or: sudo {command} inventory klipper-jobs seen", command=address_texts.COMMAND),
                  action="klipper_jobs_seen", group="Printers", key=KLIPPER_USAGE_KEY)
    if waiting:
        yield Row(FAIL, catalogue_text("check_klipper_waiting", "{count} Klipper printers have jobs waiting to be recorded in the usage history", count=str(waiting)),
                  catalogue_text("check_klipper_waiting_fix", "they are recorded from the last recorded job when the inventory answers again; nothing is taken off twice. If they stay, Moonraker may no longer hold that job: choose Record what is left, in Checks on the Hub page, or: sudo {command} inventory klipper-jobs go-on", command=address_texts.COMMAND),
                  action="klipper_jobs_go_on", group="Printers", key=KLIPPER_USAGE_KEY + "-waiting")
    if refused:
        yield Row(FAIL, catalogue_text("check_klipper_refused", "{count} Klipper jobs were refused by the inventory and are not in the usage history", count=str(refused)),
                  catalogue_text("check_klipper_refused_fix", "Moonraker took the filament off; check those spools' weights; the Hub's log names each job. Then mark them as seen: Mark as seen, in Checks on the Hub page, or: sudo {command} inventory klipper-jobs seen", command=address_texts.COMMAND),
                  action="klipper_jobs_seen", group="Printers", key=KLIPPER_USAGE_KEY + "-refused")


def save_rows() -> Iterator[Row]:
    """The saves of new spools the Hub cannot judge, cannot store or cannot finish: damaged records, records of a newer
    release, saves that only the Hub process has in memory, and saves that go on failing. Nothing when all is well."""
    from .inventory import save_records
    try:
        damaged, newer, kept, waiting = save_records.problems()
        rows = save_records.in_database()
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "hub.saves", "Hub")
        return
    except moved_store.Unreachable:
        yield _unread_row("Records of saved spools", "hub.saves", "Hub")
        return
    except OSError as e:
        yield Row(FAIL, f"records of saved spools could not be read ({type(e).__name__}: {e})", group="Hub", key="hub.saves")
        return
    if damaged:
        yield Row(FAIL, catalogue_text("check_saves_damaged", "{count} damaged records of saved spools are set aside; the Hub does nothing for them", count=str(len(damaged))),
                  catalogue_text("check_saves_damaged_fix_db", "check that the spools you added last are in the list once and have their tags, then remove the rows named below from the database table intake.save_record") if rows
                  else catalogue_text("check_saves_damaged_fix", "check that the spools you added last are in the list once and have their tags, then remove the files"),
                  group="Hub", key="hub.saves-damaged")
    if newer:
        yield Row(FAIL, catalogue_text("check_saves_newer", "{count} records of saved spools are from a newer release; the Hub does nothing for them", count=str(len(newer))),
                  catalogue_text("check_saves_newer_fix", "update the Hub to the release that wrote them"), group="Hub", key="hub.saves-newer")
    for i, path in enumerate([*damaged, *newer][:5]):
        yield Row(DETAIL, str(path), group="Hub", key=f"hub.saves-file.{i}")
    if kept:
        yield Row(FAIL, catalogue_text("check_saves_unsaved", "{count} saves of new spools cannot be recorded; their spools are in the inventory", count=str(kept)),
                  catalogue_text("check_saves_unsaved_fix_db", "check that the database answers and has free space; until then do not stop the Hub, which has them only in memory") if rows
                  else catalogue_text("check_saves_unsaved_fix", "free disk space or make the Hub's state folder writable; the Hub then finishes them by itself"),
                  group="Hub", key="hub.saves-unsaved")
    for rec in waiting:
        number, made, total = rec["key"][:save_records.SHOWN], str(len(rec["rows"])), str(rec["total"])
        yield Row(FAIL, catalogue_text("check_saves_waiting", "The spools added on {at} are not finished: {made} of {total} are in the inventory. {reason}",
                                       at=rec["at"], made=made, total=total, reason=rec["why"]),
                  catalogue_text("check_saves_waiting_fix", "the Hub tries again every minute. Give up, in Checks on the Hub page, leaves the spools as they are and frees the tag"),
                  action=f"save_give_up:{number}", group="Hub", key=f"hub.saves-waiting.{number}")
        if rec["tag"] == save_records.RESERVED:
            yield Row(DETAIL, catalogue_text("check_saves_waiting_tag", "Tag {tag} is reserved for them", tag=rec["uid"]), group="Hub",
                      key=f"hub.saves-waiting.{number}.tag")


def _klipper_hardware_rows(module) -> Iterator[Row]:
    try:
        hw = module.load()
    except Exception as e:  # noqa: BLE001 - status reports, it does not crash
        if (refused := datastore_mode.refusal_from(e)) is not None:
            yield _refusal_row(refused, "printers.klipper-hardware-data")
            return
        yield Row(FAIL, f"Klipper hardware data could not be loaded ({type(e).__name__}: {e})",
                  key="printers.klipper-hardware-data")
        return
    for n, e in enumerate(hw.errors, 1):
        yield Row(FAIL, f"Klipper hardware data: {e}",
                  f"fix or remove {module.override_path()} (the last good data is in use)",
                  key="printers.klipper-hardware-data" if n == 1 else f"printers.klipper-hardware-data.{n}")
    for n, w in enumerate(hw.warnings, 1):
        yield Row(INFO, f"Klipper hardware data: {w}", key=f"printers.klipper-hardware-data.note-{n}")


def library_rows() -> Iterator[Row]:
    yield from _in("Filament Catalog", _library_rows())


def _library_rows() -> Iterator[Row]:
    from . import cli, library
    with moved_store.shared():    # the day of the update and the status
        current = library._pointer("current.json")
        st = cli.library.status()
    source = st["source"]
    if source == "updated":
        at = (current or {}).get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            source = f"updated {time.strftime('%Y-%m-%d', time.localtime(at))}"
    n = st["local"]
    if source == "none":
        yield Row(INFO, "Filament Catalog not downloaded (spoolwarden catalog update"
                  + f"), {n} local addition{'' if n == 1 else 's'}", key="filament-catalog.version")
    else:
        yield Row(INFO, f"Filament Catalog version {st['version']} ({source}), {n} local addition{'' if n == 1 else 's'}",
                  key="filament-catalog.version")
    yield from _catalog_update_rows(st["last_check"])
    if st.get("skipped"):          # .get: the CLI snapshot tests' fake status has no such key
        yield Row(INFO, f"Filament Catalog: {st['skipped']}", key="filament-catalog.skipped")


def _library_safe() -> Iterator[Row]:
    from . import datastore_mode
    try:
        yield from library_rows()
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        yield Row(FAIL, f"Filament Catalog: {fields['message']} ({exc.reason})", fields["action"],
                  group="Filament Catalog", key="filament-catalog.unreadable")
    except moved_store.Unreachable:
        yield _unread_row("The Filament Catalog", "filament-catalog.unreadable", "Filament Catalog")
    except Exception as e:  # noqa: BLE001 - status reports, it does not crash
        yield Row(INFO, f"Filament Catalog: could not be read ({e.__class__.__name__}: {e})", group="Filament Catalog",
                  key="filament-catalog.unreadable")


def _catalog_update_rows(lc: dict | None) -> Iterator[Row]:
    """The last catalog run when it failed: what, when and the next try. A run that could not record its own failure is
    told from its unit, until a later good check."""
    from . import cli
    at = _when(lc.get("at")) if lc else 0.0
    unit = None if cli._no_systemd() else _unit_failure(LIBRARY_UNIT)
    if unit is not None and not (lc and lc["ok"] and unit[1] and at > unit[1]):
        if lc is None or lc["ok"] or at < unit[0]:      # no record of the failed run's own
            yield Row(FAIL, " ".join(["Filament Catalog update: " + catalogue_text(
                          "check_catalog_unit_failed", "the update service stopped with an error") + ".",
                          *_failed_at(unit[1]), _next_catalog_try()]),
                      "sudo journalctl -u filament-kit-library -n 50", key="filament-catalog.update")
            return
    if lc is not None and not lc["ok"]:
        # a warning, not a failure: the last good version (or none) stays in use
        yield Row(INFO, " ".join([f"Filament Catalog update: {str(lc['error']).rstrip('.')}.", *_failed_at(at),
                                  _next_catalog_try()]), key="filament-catalog.update")


def _next_catalog_try() -> str:
    """What happens after a failed catalog run."""
    from . import cli, library
    try:
        off = library.schedule(config.load()) == "off"
    except Exception:  # noqa: BLE001 - settings that cannot be read say nothing of the schedule
        off = False
    if off:
        return catalogue_text("check_catalog_next_off", "Scheduled updates are off; to try again: sudo {command} "
                                                        "catalog update")
    when = "" if cli._no_systemd() else _unit_values(LIBRARY_TIMER, "NextElapseUSecRealtime").get(
        "NextElapseUSecRealtime", "")
    if not when:
        return catalogue_text("check_catalog_next_none", "No next try is planned (the update timer is not running); "
                                                         "now: sudo {command} catalog update")
    return catalogue_text("check_catalog_next", "Next try by the daily timer: {time}; now: sudo {command} catalog update",
                          time=when)


def _when(at) -> float:
    """A recorded time in epoch seconds, 0.0 when none is recorded."""
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0


def _failed_at(at: float) -> list[str]:
    """The sentence that says when a run failed; none when the time is not known."""
    from . import cli
    return [catalogue_text("check_failed_at", "Failed {time}.", time=cli._fmt_time(at))] if at else []


def _unit_values(unit: str, *names: str) -> dict[str, str]:
    """`systemctl show` of those properties; {} when systemd cannot be asked."""
    return _show((unit,), names)[0]


def _show(units: tuple[str, ...], names: tuple[str, ...]) -> list[dict[str, str]]:
    """The properties of each of `units`, from one `systemctl show`: it gives one block of lines per unit, in order, with
    an empty line between them. {} for each when systemd cannot be asked or answers in another shape."""
    try:
        r = subprocess.run(["systemctl", "show", *units, "--property=" + ",".join(names)], capture_output=True, text=True,
                           timeout=15)
    except (OSError, subprocess.SubprocessError):
        return [{} for _ in units]
    blocks = [str(r.stdout)] if len(units) == 1 else str(r.stdout).strip().split("\n\n")
    if len(blocks) != len(units):
        return [{} for _ in units]
    return [dict(line.split("=", 1) for line in block.splitlines() if "=" in line) for block in blocks]


@contextlib.contextmanager
def kept_unit_answers() -> Iterator[None]:
    """For the Hub's requests: a `systemctl show` answer of the job units with none failed serves for UNITS_KEEP_S."""
    token = _KEEP_UNITS.set(True)
    try:
        yield
    finally:
        _KEEP_UNITS.reset(token)


def _job_units(units: tuple[str, ...], names: tuple[str, ...]) -> list[dict[str, str]]:
    """`_show`, or inside kept_unit_answers the kept answer. A failed unit, and no answer, is never kept."""
    if not _KEEP_UNITS.get():
        return _show(units, names)
    key, now = (frozenset(units), names), time.monotonic()
    held = _unit_answers.get(key)
    if held is not None and now - held[0] < UNITS_KEEP_S:
        return [held[1][unit] for unit in units]
    answers = _show(units, names)
    if all(a.get("ActiveState") not in (None, "failed") for a in answers):
        _unit_answers[key] = now, dict(zip(units, answers))
    else:
        _unit_answers.pop(key, None)
    return answers


def _report_unit(unit: str) -> dict[str, str]:
    """What systemd holds of the backup unit or of a job unit. Inside one report (`collect`) all of them come from one
    `systemctl show`."""
    asked = _ASKED_UNITS.get()
    if asked is None:
        return _unit_values(unit, *_REPORT_PROPERTIES)
    if unit not in asked:
        units = tuple(dict.fromkeys((unit, LIBRARY_UNIT, BUILD_UNIT, hostlayout.BACKUP_UNIT)))
        asked.update(zip(units, _job_units(units, _REPORT_PROPERTIES)))
    return asked[unit]


def _unit_failure(unit: str) -> tuple[float, float] | None:
    """When systemd holds `unit` as failed (its last run ended with an error): when that run started and when it failed,
    in epoch seconds (0.0: systemd does not say). None when it is not failed."""
    values = _report_unit(unit)
    if values.get("ActiveState") != "failed":
        return None

    failed = _unit_epoch(values, "InactiveEnterTimestampMonotonic")
    return _unit_epoch(values, "ExecMainStartTimestampMonotonic") or failed, failed


def _unit_epoch(values: dict[str, str], name: str) -> float:
    """A `systemctl show` monotonic time in epoch seconds, 0.0 when systemd does not say."""
    micro = values.get(name, "")    # since boot, on the clock of time.monotonic()
    return time.time() - time.monotonic() + int(micro) / 1e6 if micro.isdigit() and int(micro) else 0.0


def profile_rows(*, names: bool = False) -> Iterator[Row]:
    yield from _in("Slicer presets", _profile_rows(names=names))


def _sync_wait_row(last: dict, b: dict | None, *, named: bool) -> Row:
    from .profiles import builds
    return SyncWaitRow(INFO, f"Slicer presets: {builds.stale_wait_text(last, named=named)}."
                       + (f" Using build {b['stamp']}." if b else ""), group="Slicer presets", key="slicer-presets.build")


def named_sync_wait() -> Row | None:
    """The row of a wait for a silent sync PC with that PC's name; None when there is no such wait."""
    from .profiles import builds
    st = builds.status()
    last = st.get("last_attempt") or {}
    return _sync_wait_row(last, st.get("build"), named=True) if last.get("wait") == builds.WAIT_STALE_KEY else None


def _profile_rows(*, names: bool = False) -> Iterator[Row]:
    from . import cli, datastore_mode
    from .profiles import builds
    yield from _library_safe()
    try:
        st = builds.status()
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        yield Row(FAIL, f"Slicer presets: {fields['message']} ({exc.reason})", fields["action"],
                  key="slicer-presets.build")
        return
    except moved_store.Unreachable:
        yield _unread_row("The slicer presets' status", "slicer-presets.build", "")
        return
    except Exception as e:  # noqa: BLE001
        yield Row(FAIL, f"Slicer presets: status could not be read ({e.__class__.__name__}: {e})",
                  "sudo journalctl -u filament-kit-build -n 50", key="slicer-presets.build")
        return
    b = st.get("build")
    error = cli._attempt_failed(st)
    last = st.get("last_attempt") or {}
    at = _when(last.get("at"))
    unit = None if cli._no_systemd() else _unit_failure(BUILD_UNIT)
    if unit is not None and last.get("ok") is True and unit[1] and at > unit[1]:
        unit = None             # a good build since, by the command: systemd still holds the unit as failed
    if unit is not None and (error is None or at < unit[0]):    # it could not record the failure itself (F100)
        error = catalogue_text("check_build_unit_failed", "the build service stopped with an error")
        at = unit[1]
    if error is not None:
        yield Row(FAIL, " ".join([f"Slicer presets: last build failed: {error}; "
                                  + (f"using build {b['stamp']}." if b else "no good build yet."),
                                  *_failed_at(at), _next_build_try()]),
                  "sudo journalctl -u filament-kit-build -n 50", key="slicer-presets.build")
    elif last.get("wait") == builds.WAIT_STALE_KEY:
        yield _sync_wait_row(last, b, named=names)
    elif last.get("wait") == builds.WAIT_PC_BUILT_KEY:
        yield Row(INFO, f"Slicer presets: {builds._words(builds.WAIT_PC_BUILT_KEY)}." + (f" Using build {b['stamp']}." if b else ""),
                  key="slicer-presets.build")
    elif b:
        yield Row(OK, f"Slicer presets: build {b['stamp']}, {st.get('presets', 0)} Slicer presets for "
                      f"{st.get('lines', 0)} lines ({b.get('problems', 0)} problems)", key="slicer-presets.build")
    else:
        yield Row(INFO, "Slicer presets: no build yet (waiting for Slicer Sync)", key="slicer-presets.build")
    pc = st.get("pc")
    if pc:
        inst = st.get("installed")
        yield Row(INFO, f"Slicer Sync: last upload {cli._fmt_time(pc.get('last_upload'))}, "
                        + (f"installed build {inst['stamp']}" if inst else "no build installed yet"),
                  key="slicer-presets.sync")
        wait = builds.pc_waiting_text(pc)
        if wait:
            yield Row(INFO, wait, key="slicer-presets.sync-waiting")
        if pc.get("failure"):
            f = pc["failure"]   # `at` is None for the Hub's own flag (RTA-X0158): no run time to name
            when = f" at {cli._fmt_time(f['at'])}" if f.get("at") is not None else ""
            yield Row(INFO, f"Slicer Sync{when}: {f['text']}", key="slicer-presets.sync-failure")
    else:
        yield Row(INFO, "Slicer Sync: not set up (see README: Pair your PC)", key="slicer-presets.sync")


def _next_build_try() -> str:
    """What happens after a failed build."""
    from .profiles import builds
    try:
        waiting = builds.request_waiting()
    except Exception:  # noqa: BLE001 - status reports, it does not crash
        waiting = False
    if waiting:
        return catalogue_text("check_build_next_waiting", "The Hub tries it again when the database is back or when the "
                                                          "Hub restarts; now: {build_command}",
                              build_command=setting_keys.BUILD_COMMAND)
    return catalogue_text("check_build_next_asked", "The next change from Slicer Sync or the Filament Catalog tries it "
                                                    "again; now: {build_command}",
                          build_command=setting_keys.BUILD_COMMAND)


def _station_pairing_rows(state: str | None = None) -> Iterator[Row]:
    yield from _in("Weigh Station", _station_pairing_lines(state))


def _station_pairing_lines(state: str | None = None) -> Iterator[Row]:
    """server_api.pairing_lines() (also the install's finish, as text) as rows."""
    from .station import server_api
    fixes, n = [], 0
    for line in server_api.pairing_lines(state):
        mark, text = line[:2], line[5:]
        if mark in _MARKS:
            n += 1
            yield Row(_MARKS[mark], text, key=f"weigh-station.pairing-{n}")
        else:
            fixes.append(line.strip())
    for n, line in enumerate(fixes, 1):
        yield Row(DETAIL, line, key=f"weigh-station.pairing-fix-{n}")


def _key_rows(client_factory, live_key: bool) -> Iterator[Row]:
    yield from _in("Label Reader", _key_lines(client_factory, live_key))


class RefusalRow(Row):
    """Distinguish unavailable checks without adding public status fields."""


def _refusal_row(exc, key: str, group: str = "") -> Row:
    fields = datastore_status.refusal_fields(exc)
    return RefusalRow(FAIL, f"{fields['message']} ({exc.reason})", fields["action"], group=group, key=key)


def _key_lines(client_factory, live_key: bool) -> Iterator[Row]:
    try:
        yield from _key_check(client_factory, live_key)
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "label-reader.anthropic-key")
    except moved_store.Unreachable:
        yield _unread_row("The Anthropic key", "label-reader.anthropic-key", "")


def _key_check(client_factory, live_key: bool) -> Iterator[Row]:
    from . import cli
    from .cli import context
    if not live_key or not demo.is_on():
        in_db = context._key_in_database()
    if not live_key:        # a look at the page spends no call: the Check button in Settings does that
        key = config.paths().etc / cli.KEY_FILE
        try:
            if context.key_stored() if in_db else key.stat().st_size > 0:
                yield Row(OK, "Anthropic key set (Check it under Settings)", key="label-reader.anthropic-key")
                return
        except moved_store.Unreachable:
            why, fix = database_ask.say_unread()
            yield UnreadRow(FAIL, f"Anthropic key not read: {why}", fix, key="label-reader.anthropic-key")
            return
        except OSError:
            pass
        yield Row(FAIL, "Anthropic key missing", "enter it under Settings", key="label-reader.anthropic-key")
        return
    if demo.is_on():        # the cloud is not asked in the demo
        yield Row(INFO, demo.NOT_IN_DEMO, key="label-reader.anthropic-key")
        return
    ok, text = cli.check_key(client_factory)
    if ok:
        yield Row(OK, text, key="label-reader.anthropic-key")
    elif text.startswith("Anthropic key missing"):
        yield Row(FAIL, text, "run: sudo spoolwarden config  (option 4)", key="label-reader.anthropic-key")
    else:
        yield Row(FAIL, text, "run: sudo spoolwarden config"
                  + "  (option 4) or check internet access", key="label-reader.anthropic-key")


def guard_device_warning() -> None:
    from . import reader_tokens
    reader_tokens.guard_tokens()
    reader_tokens.guard_seen()


def _outdated_rows() -> list[dict]:
    try:
        from .setup_console import device_tab
        guard_device_warning()
        return [r for r in device_tab.rows() if r.get("out_of_date")]
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001
        return []


def _outdated_devices() -> int:
    return len(_outdated_rows())


class DeviceWarning(Row):
    """Overview uses the original values. Keep them out of the status JSON fields."""

    def __init__(self, count: int, names: tuple[str, ...]):
        self.count = count
        self.names = names
        if names:
            text = address_texts.say("check_devices_out_of_date_named", count=count, names=", ".join(names))
        else:
            text = address_texts.say("check_devices_out_of_date", count=count)
        super().__init__(FAIL, text, address_texts.say("check_devices_out_of_date_fix"),
                         group="Devices", key="devices.out-of-date")


def device_warning(*, paired: bool = False, readers: bool = False) -> Row | None:
    """Keep names out of shared status, reports and alert history by default."""
    outdated = _outdated_rows()
    if not outdated:
        return None
    names = []
    for device in outdated:
        allowed = readers if device.get("kind") == "reader" else paired
        if allowed and (name := address_texts.clean_line(device.get("name") or "")):
            names.append(name)
    return DeviceWarning(len(outdated), tuple(names))


def _update_rows() -> Iterator[Row]:
    """An update that was cut once the new program was in place, with the one command that ends it."""
    from . import updates

    if updates.cut_short() and not updates.under_way() and not updates.half_install():    # half installed: the wrapper says
        yield Row(FAIL, catalogue_text("check_update_unfinished", "the update to {version} did not finish",
                                       version=updates.current_version()),
                  catalogue_text("check_update_unfinished_fix", "finish it: sudo {command} update"),
                  group="Hub", key="hub.update-unfinished")


def _cut_apply_rows() -> Iterator[Row]:
    """A setup run that ended without finishing may have left package files empty: the command that looks and mends."""
    from . import updates
    from .apply import packages

    # a cut update is named by its own row, and `update` ends both: one command, not two
    if (packages.left_open(packages.mark_path()) and not updates.under_way() and not updates.half_install()
            and not updates.cut_short()):
        yield Row(FAIL, catalogue_text("check_apply_cut", "the last setup run did not finish"),
                  catalogue_text("check_apply_cut_fix", "finish it: sudo {command} features apply"),
                  group="Hub", key="hub.apply-cut")


def _removal_rows() -> Iterator[Row]:
    """A full removal that was cut off, by the mark it keeps. The command is named only from a mark that is root's
    own plain file."""
    try:
        seen = os.lstat(_REMOVAL_MARK)
    except OSError:     # no mark
        return
    command = ""
    if stat.S_ISREG(seen.st_mode) and seen.st_uid == _ROOT_UID and seen.st_size <= _REMOVAL_MARK_LIMIT:
        try:
            fd = os.open(_REMOVAL_MARK, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as mark:
                lines = mark.read(_REMOVAL_MARK_LIMIT).decode("utf-8").split("\n")
            named = [line.removeprefix("finish with: ") for line in lines if line.startswith("finish with: ")]
            if named and named[-1].isprintable():
                command = named[-1]
        except (OSError, UnicodeDecodeError):
            pass
    yield Row(FAIL, catalogue_text("check_removal_unfinished", "A full removal of {product} did not finish"),
              command, group="Hub", key="hub.removal-unfinished")


_STOPPED_BY_A_RUN = ("hub.service.", "hub.api", "hub.inventory", "hub.apply-cut")  # rows a run's stops turn red
_STARTS = tuple(" ".join(words) for words in (("systemctl", "start"), ("systemctl", "restart"),
                                              ("features", "apply"), ("modules", "apply")))    # in a fix that starts services
_RESTORE_OWN = ("restore --resume", "restore --abandon")    # an unfinished restore's own commands


_AS_FOUND = "SPOOLWARDEN_STATUS_AS_FOUND"    # set by as_found: in the environment, so that a `status` run by the holder sees it too


@contextlib.contextmanager
def as_found() -> Iterator[None]:
    """`rows` as each part finds them, whatever runs: for the run that has to know whether its own restart worked."""
    was = os.environ.get(_AS_FOUND)
    os.environ[_AS_FOUND] = "1"
    try:
        yield
    finally:
        if was is None:
            os.environ.pop(_AS_FOUND, None)
        else:
            os.environ[_AS_FOUND] = was


def _restoring() -> bool:
    """A restore holds one of its locks."""
    from .enterprise.store import audit_spool

    return audit_spool.restore_running()


def _busy() -> str:
    """What is stopping and starting the Hub's services just now, as the words to say ("" = nothing is)."""
    from . import cli, updates
    from .enterprise.store import admin_ops, audit_spool

    if cli._no_systemd():
        return ""
    if audit_spool.restore_running():
        return catalogue_text("check_busy_restore", "A restore is running on this Hub. Wait for it to end, then look "
                              "again.")
    if updates.install_lock_held():
        return catalogue_text("check_busy_update", "An install, update or setup run is going on. Wait for it to end, "
                              "then look again.")
    if admin_ops.upgrade_running():
        return catalogue_text("check_busy_upgrade", "The database is being upgraded. Wait for it to end, then look "
                              "again.")
    if datastore_status.is_running():
        return catalogue_text("check_busy_move", "The Hub's data is being moved. Wait for it to end, then look again.")
    return ""


def _stopped_by_a_run(row: Row) -> bool:
    """True for a row that a run's stops turn red, or whose fix would start what the run stopped, or that tells of an
    unfinished restore."""
    return row.state != OK and bool(row.key.startswith(_STOPPED_BY_A_RUN) or any(c in row.fix for c in _STARTS)
                                    or _of_a_restore(row))


def _of_a_restore(row: Row) -> bool:
    """True for a row that says a restore is unfinished, or names one of its commands."""
    return (datastore_mode.REASONS[datastore_mode.RESTORE_INTERRUPTED] in row.text
            or any(c in f"{row.text} {row.fix}" for c in _RESTORE_OWN))


def _while_busy(row: Row) -> Row:
    """`row` while a run goes on: what the run stops is no fault and no command starts it. Unread, so the watcher
    neither raises nor clears its alert."""
    text = row.text
    if any(c in text for c in _RESTORE_OWN):
        text = datastore_mode.REASONS[datastore_mode.RESTORE_INTERRUPTED]
    if row.key.startswith("hub.service."):
        text = catalogue_text("check_busy_service", "service {service} is stopped for now",
                              service=row.key.removeprefix("hub.service."))
    return UnreadRow(INFO, text, group=row.group, key=row.key)


def rows(cfg: dict | None = None, client_factory=None, *, live_key: bool = True,
         station_pairing: str | None = None, device_names: bool = False, waiting: bool = True,
         master_key: str | None = None) -> Iterator[Row]:
    """`spoolwarden status`, row by row, each filed under its group (the Overview's headings).
    `live_key` False: the Anthropic key is only looked at, not tried.
    `station_pairing`: server_api.pairing_state() as root gave it, for a process that can't read the pairing.
    `waiting` False: the caller adds `waiting_rows` after the rows of its own."""
    made = _rows(cfg, client_factory, live_key=live_key, station_pairing=station_pairing, device_names=device_names,
                 waiting=waiting, master_key=master_key)
    busy = None    # asked only when a row needs it: a healthy Hub starts nothing more for this
    restoring = False    # whether what runs is a restore, whose own commands no row then offers
    for row in made:
        if not os.environ.get(_AS_FOUND) and _stopped_by_a_run(row):
            own = _of_a_restore(row)
            if busy is None:
                busy = _busy()
                restoring = bool(busy) and _restoring()
                if busy:
                    yield Row(INFO, busy, group="Hub", key="hub.busy")
            if busy and (restoring or not own or row.key.startswith(_STOPPED_BY_A_RUN) or any(c in row.fix for c in _STARTS)):
                row = _while_busy(row)
        yield row


def _rows(cfg, client_factory, *, live_key, station_pairing, device_names, waiting, master_key) -> Iterator[Row]:
    """`rows`, as each part finds it."""
    from . import cli
    yield from _removal_rows()      # before anything that asks the database
    cfg = cfg if cfg is not None else checks_settings()[0]
    p = config.paths()
    on = modules.enabled(cfg)

    api_up = False
    if cli._no_systemd():
        yield Row(INFO, "service checks skipped (FK_NO_SYSTEMD=1)", group="Hub", key="hub.service-checks")
    else:
        for svc in cli.services_for(on):
            try:
                r = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True, timeout=15)
                active = r.stdout.strip() == "active"
            except (OSError, subprocess.SubprocessError):
                active = False
            row = Row(OK if active else FAIL, f"service {svc} active", f"sudo systemctl start {svc}",
                      group="Hub", key=f"hub.service.{svc}")
            yield _unread(row) if database_ask.short() else row
        if "server" in on:
            answer = cli._api_answers(cfg["port"])
            ok, url = answer
            api_up = ok
            row = Row(OK if ok else FAIL, f"Spoolwarden API {'answering' if ok else 'not answering'} at {url}",
                      f"sudo journalctl -u {hostlayout.HUB_UNIT.removesuffix('.service')} -n 50", group="Hub", key="hub.api")
            if getattr(answer, "busy", False):      # it did answer: nothing is wrong with the service
                row = UnreadRow(FAIL, catalogue_text("ent_db_busy", "Enterprise database is busy. Try again."),
                                catalogue_text("datastore_app_action_busy", "try again in a moment"),
                                group="Hub", key="hub.api")
            yield _unread(row) if database_ask.short() else row

    yield from _marked(datastore_rows())
    yield from _marked(settings_file_rows(), settings=True)
    forwarded, siem = [], []
    with moved_store.shared():    # the backup's events, the forwarded connections and SIEM delivery: two tasks' reads
        backups = [*_marked(backup_rows())]
        if "enterprise" in on and "server" in on:
            forwarded = [*_marked(_forwarded_loopback_rows(), settings=True)]
        if "server" in on:
            siem = [*_marked(siem_rows(cfg), settings=True)]
    yield from backups
    yield from _marked(_ignored_emergency_files())
    if "server" in on:
        yield from _marked(inventory_rows(cfg, on), settings=True)
    yield from _update_rows()
    yield from _cut_apply_rows()
    yield from forwarded

    keys, reads, usage = [], [], []
    with moved_store.shared():    # plain reads with nothing to wait for between them
        # first in the block: its first read must really ask the database
        renames = [*_marked(rename_rows())]
        if "ai_intake" in on and not live_key:
            keys = [*_marked(_key_rows(client_factory, live_key), settings=True)]
        if "server" in on:
            reads = [*_reads_rows(cfg), *_marked(save_rows())]
        if "printers" in on:
            usage = [*_marked(settlement_rows(), settings=True), *_marked(klipper_usage_rows(), settings=True)]

    if "ai_intake" in on:    # a live check calls the cloud: with no connection held
        yield from keys if not live_key else _marked(_key_rows(client_factory, live_key), settings=True)
    if "local_intake" in on:
        yield from _marked(local_reader_rows(cfg), settings=True)

    if "server" in on:
        cert = p.etc / "cert.pem"
        if cert.exists():
            yield Row(OK, f"certificate present, fingerprint {cli.pairing.fingerprint(cert.read_bytes())}",
                      group="Hub", key="hub.certificate")
        else:
            yield Row(FAIL, f"certificate missing ({cert})", "run: sudo spoolwarden certificate",
                      group="Hub", key="hub.certificate")
        split = datastore_mode.read_mode()
        from .apply.executor import switch_off_unfinished
        from .events.sink import handover_open
        if split.ok and split.mode == datastore_mode.LEGACY_SPLIT and "enterprise" not in on and handover_open():
            yield Row(FAIL, "Enterprise is off in the settings but the switch off is not finished: events still go to "
                      "the database", "run: sudo spoolwarden modules apply", group="Hub", key="events.handover")
        elif split.ok and split.mode == datastore_mode.LEGACY_SPLIT and "enterprise" not in on \
                and switch_off_unfinished():
            yield Row(FAIL, "Enterprise is off in the settings but the apply that switches it off was not finished",
                      "run: sudo spoolwarden modules apply", group="Hub", key="events.handover")
        if split.ok and split.mode == datastore_mode.LEGACY_SPLIT:
            yield Row(INFO, "part of this Hub's data is in its own files, the rest in PostgreSQL",
                      "run: sudo spoolwarden datastore migrate", group="Hub", key="datastore.split")
        from . import alerts
        disks = alerts.filesystems(rate=False)    # before the checkout: a hung mount must not keep a connection
        with moved_store.shared():    # the storage list and the alert settings
            told = _marked(alerts_rows(cfg, disks), settings=True)
            first = [*islice(told, 1)]    # reads the alert settings: their lock before this block holds a connection
            found = [*_marked(storage_rows(api_up), settings=True), *first, *told]
        yield from found
        yield from siem
    if "enterprise" in on or _converted():
        yield from _marked(enterprise_db_rows(cfg, master_key) if master_key else enterprise_db_rows(cfg),
                           settings=True)
    elif _switched_off_split() and (master_key or cli._is_root()):
        yield from _marked(_master_key_rows(master_key), settings=True)
    if "enterprise" in on or datastore_mode.enterprise_auth_forced():
        yield from _marked(admin_sign_in_rows(cfg), settings=True)

    station_url = (cfg.get("station") or {}).get("url")
    if station_url:
        yield from _marked(station_rows(station_url), settings=True)
    yield from _marked(satellite_rows(cfg), settings=True)
    if "station" in on:
        yield from _marked(_station_pairing_rows(station_pairing), settings=True)

    if "server" in on:
        if name := cfg.get("server_name"):     # unknown while the database is away and no copy of it was kept
            yield Row(INFO, f"display name: {name}", group="Hub", key="hub.display-name")
        try:
            from .web.slots import CLI_DEVICE, DEVICE_NAME, INTAKE_DEVICE    # the Hub's own entries: no device of the owner's
            paired = sum(1 for d in pairing.devices() if d.get("name") not in (CLI_DEVICE, DEVICE_NAME, INTAKE_DEVICE))
        except moved_store.Unreachable:
            yield _unread_row("Paired devices", "devices.paired", "Devices")
        except Exception as exc:
            if (refused := datastore_mode.refusal_from(exc)) is None:
                raise
            yield _refusal_row(refused, "devices.paired", "Devices")
        else:
            yield Row(INFO, f"paired devices: {paired}", group="Devices", key="devices.paired")
        try:
            before = database_ask.misses()
            if warning := device_warning(paired=device_names, readers=device_names):
                yield _unread(warning) if database_ask.misses() != before or database_ask.short() else warning
            elif database_ask.misses() != before:      # no warning, but not because every device is up to date
                yield UnreadRow(INFO, "Whether a device needs an update could not be read.", group="Devices",
                                key="devices.out-of-date")
        except datastore_mode.DatastoreRefused as exc:
            yield _refusal_row(exc, "devices.out-of-date", "Devices")
    yield from reads
    yield from renames
    yield from _marked(damaged_rows())
    if "printers" in on:
        yield from _marked(hardware_rows(), settings=True)
        yield from usage
    if "presets" in on:
        yield from _marked(profile_rows(names=device_names), settings=True)
    elif "library" in on:
        yield from _marked(_library_safe(), settings=True)
    if waiting:
        yield from waiting_rows()


def _reads_rows(cfg: dict) -> Iterator[Row]:
    """The reads the label reader used today."""
    from . import cli
    try:
        reads = cli._reads_today()
    except moved_store.Unreachable:
        yield _unread_row("Reads used today", "label-reader.reads-today", "Label Reader")
    except Exception as exc:
        if (refused := datastore_mode.refusal_from(exc)) is None:
            raise
        yield _refusal_row(refused, "label-reader.reads-today", "Label Reader")
    else:
        yield Row(INFO, f"reads used today: {reads} of {cfg['reads_per_day']}", group="Label Reader",
                  key="label-reader.reads-today")


def _db_fix_key() -> str:
    """The catalogue key of what to do about a database that does not answer."""
    return "ent_db_check_unreachable_local_fix" if database_ask.hubs_own_database() else "ent_db_check_unreachable_fix"


def waiting_rows() -> Iterator[Row]:
    """The row of a refused new connection, and the one row that says alerts wait; asked for after every row whose
    reading could make them wait."""
    if words := database_ask.refusal():     # the database is there: the refusal is a fault of its own (D673)
        yield Row(FAIL, f"The database refuses a new connection: {words}.",
                  "Check the database: sudo spoolwarden enterprise db status", group="Hub",
                  key="hub.database-refuses")
    if reason := database_ask.unread():     # said once, so whoever looks sees that alerts are waiting
        why = database_ask.say_unread(database_ask.whole() or reason)[0]
        held = "All alerts from the Checks wait" if database_ask.whole() else "Alerts for what was not read wait"
        yield Row(INFO, f"{held}: {why}.", group="Hub", key="hub.alerts-waiting")


def _port_printers(state: dict) -> str:
    """The names of the Klipper printers the listener's open port is for. "" when it is open to more than those (a listed
    API client, an address that is no registered printer's) or for no printer, and when that cannot be told (the API
    client list not read included)."""
    if state["port_holder"] != "listener" or state.get("api_clients") or state.get("api_unread") or not state["clients"]:
        return ""
    from . import moonraker_takeover
    from .bridge import registry
    try:
        return ", ".join(moonraker_takeover.admitted_names(registry.peek(), state["clients"]))
    except Exception:  # noqa: BLE001 - not told: the row warns
        return ""


def inventory_rows(cfg: dict, on: frozenset | set) -> Iterator[Row]:
    """The built-in inventory's rows, filed under Hub and Printers: the service answers; an unfinished update (2.5/2.7,
    the recovery or repair line); the Klipper compatibility port (3.1) and, with Enterprise on, which printers it is
    open for, or how many printers and clients when it is open to more (5.4); the printers still on an old address; the old data kept aside (5.3); usage the Hub could not write
    (F48). Each part is read through `setup_console.inventory_state`, which never raises: a part it cannot read is no row."""
    from . import cli
    from .setup_console import inventory_state as inv
    refused = ""     # the text of a ValueError the client raised for a refused configuration
    try:
        version = configured_client(cfg, default=cli.Spoolman).ping()
        yield Row(OK, f"inventory service answering (v{version})", group="Hub", key="hub.inventory")
    except (cli.SpoolmanError, datastore_mode.DatastoreRefused) as e:
        from .inventory_backends import NATIVE_UNIT
        if (denied := datastore_mode.refusal_from(e)) is not None:
            yield _refusal_row(denied, "hub.inventory", "Hub")
        else:
            why = "it could not be reached" if re.fullmatch(r"[a-z]+(_[a-z]+)+", str(e)) else e     # not a code word
            fix = f"sudo systemctl start {NATIVE_UNIT}"
            if database_ask.hubs_own_database() and not database_ask.answers():    # it waits for its database
                fix = database_ask.START_FIX
            yield Row(FAIL, f"inventory service not answering: {why}", fix,
                      group="Hub", key="hub.inventory")
    except ValueError as e:     # a config that still names the old backend: the client refuses; the unfinished-update row says why
        refused = str(e)
    closed = inv.fail_closed(cfg)
    if refused and not closed:
        yield Row(FAIL, f"inventory service not reachable: {refused}", f"check the inventory settings: {address_texts.COMMAND} config",
                  group="Hub", key="hub.inventory")
    if closed:
        yield Row(FAIL, closed["text"], closed["fix"], action=closed["action"], group="Hub", key="hub.inventory-unfinished")
    state = inv.listener(cfg)
    if state is not None and state["on"]:
        from .moonraker_takeover import PORT as LISTENER_PORT
        if state.get("port_holder") == "other" and state.get("port_reason") == "foreign":     # a program was seen: the printers do not reach this Hub
            yield Row(FAIL, catalogue_text("check_klipper_port_taken", "Another program is using the Klipper compatibility port {port}",
                                           port=str(LISTENER_PORT)),
                      catalogue_text("check_klipper_port_taken_fix", "to see which one: sudo ss -ltnp 'sport = :{port}'; stop it, then run: sudo {command} features apply",
                                     port=str(LISTENER_PORT)),
                      group="Printers", key="printers.klipper-port-taken")
        elif state.get("port_holder") == "other":       # nothing was seen, or not all: say only that it is not confirmed
            yield Row(FAIL, catalogue_text("check_klipper_port_unconfirmed", "The Hub cannot confirm that its own listener has the Klipper compatibility port {port}",
                                           port=str(LISTENER_PORT)),
                      catalogue_text("check_klipper_port_unconfirmed_fix", "check the Hub system log; to see what uses the port: sudo ss -ltnp 'sport = :{port}'; then run: sudo {command} features apply",
                                     port=str(LISTENER_PORT)),
                      group="Printers", key="printers.klipper-port-unconfirmed")
        n = len(state["clients"]) + state.get("api_clients", 0)      # printers and listed API clients
        if not state["armed"] and not closed:    # it answers 503: an apply that was cut left it so
            yield Row(FAIL, catalogue_text("check_klipper_port_unarmed", "Klipper compatibility port is on but not armed"),
                      f"sudo {address_texts.COMMAND} features apply", action="apply", group="Printers", key="printers.klipper-port")
        elif "enterprise" in on and (names := _port_printers(state)):
            yield Row(OK, catalogue_text("check_klipper_port_printers", "Klipper compatibility port open for the printers: {names}",
                                         names=names), group="Printers", key="printers.klipper-port-open")
        elif "enterprise" in on:
            yield Row(FAIL, catalogue_text("check_klipper_port_open", "Klipper compatibility port open to {count} printers and clients", count=str(n)),
                      catalogue_text("check_klipper_port_open_fix", "remove the printers in the Hub console (#inventory/klipper), which leaves the request, then run: sudo {command} klipper-compat --pending; remove the API clients under Settings > Inventory > API clients or with: sudo {command} inventory api-clients"),
                      group="Printers", key="printers.klipper-port-open")
        elif state.get("port_holder") != "other":
            yield Row(INFO, catalogue_text("check_klipper_port_on", "Klipper compatibility port open to {count} printers and clients", count=str(n)),
                      group="Printers", key="printers.klipper-port")
    if state is not None and state["on"] and state.get("readers"):
        yield from _tag_reader_rows(state["readers"], state["printer_edits"])
    pending = inv.printers_pending()
    if pending:
        yield Row(FAIL, catalogue_text("check_klipper_pending", "{count} Klipper printers still report to another address", count=str(len(pending))),
                  f"sudo {address_texts.COMMAND} klipper-compat --follow --yes", group="Printers", key="printers.klipper-pending")
    aside = inv.old_data()
    if aside:
        yield Row(INFO, catalogue_text("check_old_data", "{count} old inventory data items are kept on this machine", count=str(len(aside))),
                  group="Hub", key="hub.old-data")     # a note, not a failure: nothing is wrong until the owner decides (plan 5.3)
        yield Row(DETAIL, f"to list them: {address_texts.COMMAND} inventory old-data; to remove them: sudo {address_texts.COMMAND} inventory old-data remove",
                  group="Hub", key="hub.old-data.detail")
    with moved_store.shared():    # what is left to write: one read transaction
        unwritten = [*_unwritten_rows(inv)]
    yield from unwritten


def _unwritten_rows(inv) -> Iterator[Row]:
    """The usage reports the inventory does not have or has not confirmed, then the changes and station saves not sent."""
    failed = inv.failed_usage()
    if failed:
        yield Row(FAIL, catalogue_text("check_failed_usage", "{count} usage reports could not be written to the inventory", count=str(len(failed))),
                  "add the grams by hand in the web app or the console", group="Hub", key="hub.failed-usage")
        for i, f in enumerate(failed[:5]):
            grams = "" if f["grams"] is None else f" {f['grams']:g} g"
            yield Row(DETAIL, f"{f['printer']}{grams} at {f['at']}", group="Hub", key=f"hub.failed-usage.{i}")
    unconfirmed = inv.open_usage()
    if unconfirmed:
        yield Row(FAIL, catalogue_text("check_open_usage", "{count} deductions are not confirmed yet", count=str(len(unconfirmed))),
                  catalogue_text("check_open_usage_fix", "do not add these grams by hand; answer the question in the printer's usage list in the web app or on the Hub page; one without a question finishes by itself"),
                  group="Hub", key="hub.open-usage")
        for i, f in enumerate(unconfirmed[:5]):
            grams = "" if f["grams"] is None else f" {f['grams']:g} g"
            yield Row(DETAIL, f"{f['printer']}{grams} at {f['at']}", group="Hub", key=f"hub.open-usage.{i}")
    yield from not_sent_rows()
    yield from station_save_rows()


def _tag_reader_rows(readers: dict, edits: bool) -> Iterator[Row]:
    """D369.3: what the tag readers admitted by address may do (`readers`: `moonraker_takeover.reader_rights`), and a
    registered printer whose usage reports their limit refuses."""
    said = []
    if readers["open"]:
        said.append(catalogue_text("check_tag_readers_open", "Tag readers at {addresses} may change spools: Tag readers only look up tags is off",
                                   addresses=", ".join(readers["open"])))
    if readers["limited"]:
        said.append(catalogue_text("check_tag_readers_limited", "Tag readers at {addresses} can look up tags and change nothing",
                                   addresses=", ".join(readers["limited"])))
    said += [catalogue_text("check_tag_reader_listed", "{address} may change spools, because it is listed as a read-and-write client",
                            address=address) for address in readers["listed"]]
    if said:
        yield Row(INFO, ". ".join(said), group="Printers", key="printers.tag-readers")
    shared = []
    for address, names in readers["shared"]:
        printer = ", ".join(names) or catalogue_text("check_tag_reader_a_printer", "a printer")
        if edits:
            shared.append(catalogue_text("check_tag_reader_shared", "The tag reader at {address} shares it with {printer}, so it can report usage and edit spools like the printer; the certificate setup in docs/klipper.md separates them",
                                         address=address, printer=printer))
        else:
            shared.append(catalogue_text("check_tag_reader_shared_usage", "The tag reader at {address} shares it with {printer}, so it can report usage like the printer; the certificate setup in docs/klipper.md separates them",
                                         address=address, printer=printer))
    if shared:
        yield Row(INFO, ". ".join(shared), group="Printers", key="printers.tag-readers-shared")
    if not readers["limited"]:
        return
    from . import moonraker_takeover
    try:
        refused = moonraker_takeover.reader_refused(readers["limited"])
    except Exception:  # noqa: BLE001 - a registry that cannot be read is no row
        return
    if refused:
        yield Row(FAIL, catalogue_text("check_tag_reader_refused", "Usage reports of {printer} are refused: the Hub has not confirmed its address",
                                       printer=", ".join(refused)),
                  f"sudo {address_texts.COMMAND} features apply", group="Printers", key="printers.tag-readers-refused")


NOT_SENT_KEY = "hub.inventory-not-sent"         # the row of the changes kept before a restore and never sent (D457)
NOT_SENT_ACTION = "inventory_not_sent_seen"     # the Overview's button for it: POST inventory/not-sent/seen


def _why_unknown(exc: Exception) -> tuple[str, str, type[Row]]:
    """(reason, fix, the kind of row) of a count the database did not give: the true reason with its own advice. Only a
    database that does not answer is said not to answer."""
    from .inventory_client import InventoryError
    reason = str(getattr(exc, "reason", "") or "")
    if isinstance(exc, InventoryError) and not database_ask.away():
        return ("the inventory service could not be asked",
                "check the inventory service, then look again: sudo spoolwarden status", Row)
    if not reason:      # not a refusal of the store: whatever it is, the database is not said to be away
        return (type(exc).__name__, "check the database: sudo spoolwarden enterprise db status", Row)
    why, fix = database_ask.say_unread(reason)
    if reason in ("connect_failed", "no_answer") and not database_ask.hubs_own_database() and not database_ask.answers():
        fix = catalogue_text("check_not_sent_unknown_fix", "the Hub's database did not answer; look again when it answers")
    return why, fix, UnreadRow


def not_sent_rows() -> Iterator[Row]:
    """D457: the inventory changes the Hub kept before a restore and never sent to the restored inventory, while they
    are not marked as seen. Nothing outside ENTERPRISE_PG or when there are none. A database that does not answer is
    a row that says so, never a silent 0, and never an error that stops the status."""
    from .inventory import outbox
    try:
        count = outbox.not_sent_count()
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, NOT_SENT_KEY, "Hub")
        return
    except Exception as exc:    # Unreachable, or any other database error: the count is unknown, not 0
        reason, fix, kind = _why_unknown(exc)
        yield kind(FAIL, catalogue_text("check_not_sent_unknown", "The Hub could not count the unconfirmed inventory changes from before the restore ({reason})", reason=reason),
                   fix, group="Hub", key=NOT_SENT_KEY)
        return
    if count:
        yield Row(FAIL, catalogue_text("check_not_sent", "{count} inventory changes made before the restore were not confirmed and are not sent again", count=str(count)),
                  catalogue_text("check_not_sent_fix", "the Hub keeps them as a record. Some may be in the restored inventory: look there before you enter one again by hand, then mark them as seen: Mark as seen, in Checks on the Hub page, or: sudo {command} inventory not-sent seen"),
                  action=NOT_SENT_ACTION, group="Hub", key=NOT_SENT_KEY)


def station_save_rows() -> Iterator[Row]:
    """The Weigh Station saves that did not finish, their tag still reserved (ENTERPRISE_PG). An inventory that does not
    answer is a row that says so."""
    from .inventory import save_intent
    try:
        waiting = save_intent.left_over()
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "hub.station-saves", "Hub")
        return
    except Exception as exc:    # unknown, not none
        reason, fix, kind = _why_unknown(exc)
        yield kind(FAIL, catalogue_text("check_station_saves_unknown", "The Hub could not look for unfinished Weigh Station saves ({reason})", reason=reason),
                   fix, group="Hub", key="hub.station-saves")
        return
    for rec in waiting:
        number = rec["number"]
        if rec["linked"]:       # nothing to give up: the Hub writes what is missing once it can
            yield Row(FAIL, catalogue_text("check_station_save_unrecorded", "The tag {tag} is on spool {id}, added on {at}, but the history or activity of the save is not written yet",
                                           tag=rec["pending_uid"], id=str(rec["spool_id"]), at=rec["at"]),
                      catalogue_text("check_station_save_unrecorded_fix", "check that the Hub's database answers and its state folder is writable; the Hub then finishes the save by itself"),
                      group="Hub", key=f"hub.station-saves.{number}")
            continue
        yield Row(FAIL, catalogue_text("check_station_save", "The tag {tag} is still to be linked to spool {id}, added on {at}. The save did not finish",
                                       tag=rec["pending_uid"], id=str(rec["spool_id"]), at=rec["at"]),
                  catalogue_text("check_station_save_fix", "save it again on the Weigh Station, or end it, which keeps the spool and frees the tag: Give up, in Checks on the Hub page, or: sudo {command} inventory end-save {number}",
                                 command=address_texts.COMMAND, number=number),
                  action=f"save_give_up:{number}", group="Hub", key=f"hub.station-saves.{number}")


def _forwarded_loopback_rows() -> Iterator[Row]:
    """With the Enterprise module on: a row while requests from this machine carrying X-Forwarded-For reached the Hub
    in the last week and loopback is not in network.trusted_proxies (enterprise/forwarded.py, F-110): a reverse proxy
    on the Hub itself then makes every client look like the home network. Same row in every view (they use rows())."""
    from .enterprise import forwarded
    if forwarded.warning_due():
        yield Row(FAIL, address_texts.say("check_proxy_untrusted"), address_texts.say("check_proxy_untrusted_fix"),
                  group="Hub", key="hub.proxy-untrusted")


def storage_rows(hub_running: bool = False) -> Iterator[Row]:
    """The storage locations' one row, when the list could not be saved or read (storage.checks_row): the same row for
    `spoolwarden status` and the Overview's answer, filed under Hub. Nothing when all is well."""
    from . import storage
    row = storage.checks_row(hub_running)
    if row:
        yield Row(FAIL, row["text"], row["fix"], group=row["group"], key="hub.storage-locations")


def low_spools(cfg: dict | None = None) -> int | None:
    """How many spools are running low as of the Hub's last look (every 5 minutes and after each weight change it
    writes spool.low, which raises `spool-low:<id>`; the raised ones are the list). Read from the event store, so a
    status run asks Spoolman nothing; `spoolwarden spools low` is the live list. None when the store cannot be read."""
    from . import events
    try:
        return sum(1 for c in events.conditions() if c["condition"]["key"].startswith("spool-low:"))
    except (events.EventError, OSError):
        return None
    except Exception as exc:  # noqa: BLE001
        try:
            from .enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
            if isinstance(exc, (StoreUnavailable, RoleCheckError, SchemaIncompatibleError)):
                return None
        except ImportError:
            pass
        raise


def alerts_rows(cfg: dict | None = None, disks: list[dict] | None = None) -> Iterator[Row]:
    """The Hub group's rows of events and alerts: the Hub's disk ("Storage: 41 GB free of 117 GB
    (65 % used)", needs a look past a limit, fix "Show storage use"), the note "Running low: <n> spools" (none when
    nothing is low), and one row when alerts.xml could not be read or saved. The same rows are the Overview's.
    `disks`: what the caller has already measured."""
    from . import alerts, alerts_api, datastore_mode
    say = alerts_api.say
    try:
        with alerts.together():    # one taking of the settings' lock: between the two a connection would be held
            bad = alerts.problem()
            worst = alerts.worst(alerts.filesystems() if disks is None else alerts.rated(disks))
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        yield Row(FAIL, fields["message"], fields["action"], group="Hub", key="hub.alerts-settings")
        bad = worst = None
    except OSError as exc:      # the settings live in a database that does not answer and nothing was read before
        bad, worst = ("unreadable", str(exc)), None
    why = database_ask.unread() if bad and datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG else ""
    switch = datastore_mode.switch_on_refusal() if why == "away" else None
    if switch is not None:    # the switch-on is why they cannot be read
        fields = datastore_mode.refusal_fields(switch)
        yield Row(FAIL, fields["message"], fields["action"], group="Hub", key="hub.alerts-settings")
    elif why == "away":
        from .station.page import say as page_say     # these settings are in the database: no file is at fault
        yield Row(FAIL, page_say("ent_db_unavailable_banner"),
                  page_say(_db_fix_key(), command="spoolwarden"), group="Hub",
                  key="hub.alerts-settings")
    elif why:
        yield _unread_row("Alert settings", "hub.alerts-settings", "Hub")
    elif bad:
        kind, reason = bad
        yield Row(FAIL, say(f"status_alerts_{'unsaved' if kind == 'unsaved' else 'unreadable'}", reason=reason),
                  say(f"status_alerts_{'unsaved' if kind == 'unsaved' else 'unreadable'}_fix"), group="Hub",
                  key="hub.alerts-settings")
    if worst is not None:
        yield Row(OK if worst["state"] == "ok" else FAIL,
                  say("storage_use_row", free=alerts_api.size_text(worst["free"]),
                      total=alerts_api.size_text(worst["total"]), percent=alerts_api.number(worst["percent_used"])),
                  "" if worst["state"] == "ok" else say("storage_use_fix"), action="" if worst["state"] == "ok"
                  else "storage_use", group="Hub", key="hub.storage")
    try:
        low = low_spools(cfg)
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        yield Row(FAIL, fields["message"], fields["action"], group="Hub", key="hub.running-low")
        return
    if low:
        yield Row(INFO, say("status_running_low", count=low), say("status_running_low_fix"), group="Hub",
                  key="hub.running-low")


def siem_rows(cfg: dict | None = None) -> Iterator[Row]:
    """With the Enterprise module on and SIEM forwarding on: whether delivery works (needs a look after repeated
    failures: the Hub alert, through the Checks row's check.failed), how many events never reached the SIEM, and a
    warning when syslog goes without TLS."""
    cfg = cfg if cfg is not None else config.load()
    if not datastore_mode.enterprise_auth_forced() and "enterprise" not in modules.enabled(cfg):
        return
    from . import alerts_api
    try:
        from .enterprise import siem
        with moved_store.shared():    # the policy, the position and the newest event
            st = siem.status()
    except moved_store.Unreachable:
        yield _unread_row("SIEM forwarding", "hub.siem-forwarding", "Hub")
        return
    except Exception as e:  # noqa: BLE001 - a status view never fails because one row could not be built
        yield Row(INFO, alerts_api.say("check_siem_unknown", reason=f"{e.__class__.__name__}: {e}"), group="Hub",
                  key="hub.siem-forwarding")
        return
    if not st["forwarding"]:
        return
    refused = st.get("datastore_refused")
    if refused:                              # the database mode refuses the event store: say why, and what clears it
        yield Row(FAIL, refused["message"], refused["action"] or "", group="Hub", key="hub.siem-forwarding")
        return
    say = alerts_api.say
    if st["failing"]:
        yield Row(FAIL, say("check_siem_failing", count=st["failures"], waiting=st["waiting"]),
                  say("check_siem_fix"), group="Hub", key="hub.siem-forwarding")
    elif st["failures"]:    # not often enough yet to alert, but not working either
        yield Row(INFO, say("check_siem_last_failed", waiting=st["waiting"], error=st["last_error"]), group="Hub",
                  key="hub.siem-forwarding")
    else:
        yield Row(OK, say("check_siem_ok", waiting=st["waiting"]), group="Hub", key="hub.siem-forwarding")
    if st.get("cursor_error"):               # F-078: the position is only in memory
        yield Row(FAIL, say("check_siem_cursor", error=st["cursor_error"]), say("check_siem_cursor_fix"), group="Hub",
                  key="hub.siem-cursor")
    if st["not_delivered"]:
        yield Row(INFO, say("check_siem_not_delivered", count=st["not_delivered"]), group="Hub",
                  key="hub.siem-not-delivered")
    if "syslog_without_tls" in st["warnings"]:
        yield Row(FAIL, say("check_siem_no_tls"), say("check_siem_no_tls_fix"), group="Hub", key="hub.siem-tls")


def _ignored_emergency_files() -> Iterator[Row]:
    """Report obsolete overrides independently of database availability and the Enterprise module flag."""
    from . import safe_fs

    folder = config.paths().etc / "enterprise"
    ignored = []
    for name in ("break-glass.xml", "setup_code_fallback"):
        path = folder / name
        try:
            if safe_fs.lstat(path) is None:
                continue
        except OSError:
            continue  # An inaccessible directory does not prove a file is present.
        if name == "setup_code_fallback":
            try:
                # The supported off command can leave a disabled switch. Never display file contents.
                if safe_fs.is_file(path) and safe_fs.read_bytes(path, max_bytes=64).strip().lower() == b"off":
                    continue
            except OSError:
                pass  # An unreadable switch still cannot grant access.
        ignored.append(name)
    if ignored:
        yield Row(FAIL, "Emergency sign-in files ignored: " + ", ".join(ignored),
                  "At a root terminal on the Hub, run sudo spoolwarden enterprise reset-password <username> "
                  "or, if no administrator exists, sudo spoolwarden enterprise create-admin <username>.",
                  group="Hub", key="hub.ignored-emergency-files")


def datastore_rows() -> Iterator[Row]:
    """The database mode's Checks row (`hub.datastore-mode`), shown whether or not the Enterprise module
    is on: the mode and the generation; when not healthy the reason and the one action that helps ("maintenance" in
    MIGRATING)."""
    from . import datastore_mode
    try:
        f = datastore_mode.health_fields()
    except Exception as exc:  # noqa: BLE001 - a status view never fails because one row could not be built
        yield Row(FAIL, f"database mode could not be read: {exc.__class__.__name__}", "sudo spoolwarden datastore verify",
                  group="Hub", key="hub.datastore-mode")
        return
    warning = ""
    if f["mode"] == datastore_mode.ENTERPRISE_PG:
        try:
            from .enterprise.store.datastore_epoch import epoch_warning
            warning = epoch_warning()
        except Exception:  # noqa: BLE001 - keep the mode when the separate backup check fails
            warning = "could not check the backup epoch"
    gen = f" (generation {f['generation']})" if f.get("generation") else ""
    text = f"database mode: {catalogue_text('datastore_mode_' + f['mode'].lower(), f['mode'])}{gen}"
    if f["state"] != "ok":
        if f["state"] == "maintenance":
            text += " (maintenance)"
        text += f": {f['message']}"
    from . import datastore_status
    shown = datastore_status.view()     # the files only: the Hub collects these rows too
    stopped = shown["reason"] == datastore_status.STOPPED     # no run goes on, and somebody has to end it
    if shown["progress"] == "unavailable" or shown.get("phase") not in (None, "finished", "abandoned"):
        text += f", {datastore_status.detail_lines(shown)[0]}"
    if stopped:
        text += f", {shown['message']}"
    if warning:
        text += f", {warning}"
    fix = f.get("action") or ("run sudo spoolwarden datastore verify and check the Hub log" if warning else "")
    if stopped:
        fix = shown["action"]
    level = FAIL if warning or stopped or f["state"] != "ok" else OK
    if f["state"] == "maintenance" and not warning and not stopped and datastore_status.is_running():
        level = INFO    # a move that runs is no fault
    yield Row(level, text, fix, group="Hub", key="hub.datastore-mode")


def settings_file_rows() -> Iterator[Row]:
    """A row only when a settings file holds database keys with other values than the database's (ENTERPRISE_PG): an
    edit of the file that does nothing (`config.unused_file_keys`)."""
    try:
        keys = config.unused_file_keys()
    except (datastore_mode.DatastoreRefused, OSError, ValueError):
        return                      # the database and unreadable-settings rows say this
    if keys:
        shown = address_texts.clean_line(", ".join(keys))
        yield Row(FAIL, catalogue_text("check_file_settings_unused", "The settings file holds values that are not used: {keys}", keys=shown),
                  catalogue_text("check_file_settings_unused_fix", "The Hub uses the database's values. Change a setting on its page or with: sudo {command} config set KEY VALUE. The next save takes these out of the file."),
                  group="Hub", key="hub.settings-file")


def _converted() -> bool:
    """The record says the database holds the data (or a conversion is under way): the settings cannot say no."""
    return not datastore_mode.windows() and datastore_mode.read_mode().mode not in datastore_mode.FILE_MODES


def _switched_off_split() -> bool:
    """Part of the data is still in PostgreSQL, whatever the module says: what is sealed there needs the key."""
    return not datastore_mode.windows() and datastore_mode.read_mode().mode == datastore_mode.LEGACY_SPLIT


def _master_key_rows(master_key: str | None) -> Iterator[Row]:
    """The rows of the master key, and of what it does not open."""
    from .enterprise import key_anew
    for one in key_anew.status_rows(master_key):
        state = FAIL if one["state"] == "fail" else INFO
        yield Row(state, one["text"], one["fix"], group="Hub", key=one["key"])


def backup_rows() -> Iterator[Row]:
    """A backup that was not written shows here, with its reason and what to do, on every Hub: from the events, and from
    systemd, which also knows of a run that could record nothing. A Hub that has made a nightly also shows two days
    without a finished backup; a converted one (D497) also no result at all, a note on the first day. Nothing while a
    move runs or the database is held: the events cannot be read then, and the mode's row says why."""
    mode = None if datastore_mode.windows() else datastore_mode.read_mode().mode
    if mode not in (datastore_mode.HOME, datastore_mode.LEGACY_SPLIT, datastore_mode.ENTERPRISE_PG):
        return
    moved = mode == datastore_mode.ENTERPRISE_PG
    from . import audit_read, events, hub_view
    from .backup.restore_flow import UPLOAD_REFUSED
    journal = f"sudo journalctl -u {hostlayout.BACKUP_UNIT}"
    try:
        with moved_store.shared():      # one read, so one checkout: the restore kinds are security kinds
            found = events.read(newest=BACKUP_EVENTS, kinds=["backup.failed", "backup.finished", *_RESTORED_KINDS],
                                only_events=True, audit=audit_read.token("backup-row"))["events"]
        timed = sorted(((iso_time.parse_utc(e["at"]).timestamp(), e) for e in found      # an event may be handed in late
                        if not str((e.get("data") or {}).get("reason") or "").startswith(UPLOAD_REFUSED)),
                       key=lambda pair: pair[0])
    except Exception:  # noqa: BLE001 - a status view never fails because one row could not be built
        if moved:
            yield Row(FAIL, "the result of the last backup cannot be read", journal, group="Hub", key="hub.backup")
            return
        timed = []
    ours = [(at, e) for at, e in timed if e["kind"] not in _RESTORED_KINDS]
    restored = max((at for at, e in timed if e["kind"] in _RESTORED_KINDS), default=0.0)
    done = [(at, e) for at, e in ours if e["kind"] == "backup.finished"]
    cleared = max(done[-1][0] if done else 0.0, restored)    # a failure up to then is over
    old = bool(done) and time.time() - done[-1][0] > BACKUP_STALE.total_seconds()
    pretend = demo.is_on()      # the demo starts no process, so systemd is not asked
    unit = {} if pretend else _report_unit(hostlayout.BACKUP_UNIT)
    ended = _unit_epoch(unit, "InactiveEnterTimestampMonotonic")
    broke = unit.get("Result", "success") != "success" and (not ended or ended > cleared)
    began = _unit_epoch(unit, "ExecMainStartTimestampMonotonic") or ended
    recorded = None      # the newest result, when it is a failure that still counts
    if ours and ours[-1][1]["kind"] == "backup.failed" and ours[-1][0] >= restored:
        recorded = ours[-1]
    # an event's time has whole seconds, so the run that began at `began` may have recorded up to a second "before" it
    if recorded and (not broke or recorded[0] >= began - 2):
        yield Row(FAIL, *_backup_failure(recorded[1].get("data") or {}, journal), group="Hub", key="hub.backup")
    elif broke:
        yield Row(FAIL, *_backup_unit_failure(unit, journal), group="Hub", key="hub.backup")
    elif not moved and not any(str((e.get("data") or {}).get("nightly")) == "true" for _at, e in done):
        return
    elif moved and not ours:
        make = f"sudo {address_texts.COMMAND} backup create"
        if _bound_today():
            yield Row(INFO, f"no backup yet; make one with: {make}", group="Hub", key="hub.backup")
        else:
            yield Row(FAIL, "no backup result has been recorded yet", make, group="Hub", key="hub.backup")
    # not moved: a nightly that is switched off, or one that is running (the catch-up after days off), is not late
    elif old and (moved or not pretend and unit.get("ActiveState") != "activating"
                  and hub_view.nightly_enabled(config.load())):
        yield Row(FAIL, f"no backup was finished since {done[-1][1]['at']}", journal, group="Hub", key="hub.backup")


def _backup_unit_failure(unit: dict[str, str], journal: str) -> tuple[str, str]:
    """The text and the fix of the row for a failed run of the backup service, from what systemd holds of it."""
    fix = f"sudo {address_texts.COMMAND} backup create"
    if unit.get("ExecMainStatus") == "226":     # systemd could not set up the service's paths
        reason = catalogue_text("check_backup_why_missing", "the backup folder is missing")
    elif unit.get("Result") in ("signal", "core-dump", "oom-kill", "watchdog", "timeout"):
        reason = catalogue_text("check_backup_why_stopped", "the backup run was stopped before it was done")
    else:
        reason = catalogue_text("check_backup_why_job", "the backup job ended with an error")
        fix = journal
    return catalogue_text("check_backup_failed", "the last backup failed: {reason}", reason=reason), fix


def _backup_failure(data: dict, journal: str) -> tuple[str, str]:
    """The text and the fix of a failed backup's row, from what its event recorded."""
    from .backup import backups_dir
    from .backup.policy import plain_reason

    reason = plain_reason(data.get("reason") or "no reason recorded")    # an older release recorded the raw error
    again = f"sudo {address_texts.COMMAND} backup create"
    fix = journal if str(data.get("nightly")) == "true" else again
    if older := re.match(r"pg_dump major version (\d+) is older than server major version (\d+)", reason):
        reason = catalogue_text("check_backup_why_pg_dump", "pg_dump {client} is older than the database server {server}",
                                client=older[1], server=older[2])
        fix = catalogue_text("check_backup_fix_pg_dump",
                             "sudo apt install postgresql-client-{server}, then: sudo {command} backup create",
                             server=older[2])
    elif reason.startswith("a backup password is required"):
        reason = catalogue_text("check_backup_why_password", "no backup password is set")
        fix = f"sudo {address_texts.COMMAND} backup password"
    elif reason == "the backup folder cannot be written":
        reason = catalogue_text("check_backup_why_folder", "the backup folder cannot be written")
        fix = catalogue_text("check_backup_fix_folder", "look at its rights: sudo ls -ld {folder}, then: sudo {command} "
                             "backup create", folder=str(backups_dir()))
    elif reason == "permission denied or the disk is read-only":
        reason = catalogue_text("check_backup_why_denied", "permission denied or the disk is read-only")
    elif reason == "no space left on the disk":
        reason = catalogue_text("check_backup_why_space", "no space left on the disk")
        fix = catalogue_text("check_backup_fix_space", "free space on the disk, then: sudo {command} backup create")
    elif reason == "the database did not answer or refused the sign-in":
        reason = catalogue_text("check_backup_why_database",
                                "the database did not answer or refused the sign-in")
    return catalogue_text("check_backup_failed", "the last backup failed: {reason}", reason=reason), fix


def _bound_today() -> bool:
    """The mode record last changed less than a day ago; a record without a readable time does not count."""
    record = datastore_mode.read_mode().record
    try:
        return datetime.now(timezone.utc) - iso_time.parse_utc(record.changed_at) < BACKUP_FIRST_DAY
    except (AttributeError, TypeError, ValueError):
        return False


def enterprise_db_rows(cfg: dict | None = None, master_key: str | None = None) -> Iterator[Row]:
    """With the Enterprise module on, or on a converted Hub: the PostgreSQL store's Checks row (`hub.enterprise-db`), filed under Hub.
    Nothing is imported or yielded otherwise."""
    cfg = cfg if cfg is not None else config.load()
    if "enterprise" not in modules.enabled(cfg) and not _converted():
        return
    yield from _master_key_rows(master_key)
    if os.environ.get(cli_credentials.FILE_MISSING_ENV):      # not a database that is down
        from .database_ask import say_unread
        yield Row(FAIL, *say_unread("credential_unreadable"), group="Hub", key="hub.enterprise-db")
        return
    if (switching := _switching_row("hub.enterprise-db", "Hub")) is not None:
        yield switching    # no advice about the database's service or its waiting events until the switch has ended
        return
    try:
        from .enterprise.store import health
        row = health.status_row()
    except Exception as exc:  # noqa: BLE001 - a status view never fails because one row could not be built
        from .station.page import say
        from . import datastore_mode
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:             # the database mode refused: the row names that reason and its action
            fields = datastore_status.refusal_fields(refused)
            yield Row(FAIL, fields["message"], fields["action"] or "", group="Hub", key="hub.enterprise-db")
            return
        from .enterprise.store import errors as store_errors, refused as store_refused
        rights = store_errors.role_refusal(exc)
        if rights is not None:      # the database answers: the row names the role and the right
            yield Row(FAIL, store_refused.what_of(str(rights)), store_refused.fix_of(rights.check), group="Hub",
                      key="hub.enterprise-db")
            return
        switch = datastore_mode.switch_on_refusal()
        if switch is not None:
            fields = datastore_mode.refusal_fields(switch)
            yield Row(FAIL, fields["message"], fields["action"], group="Hub", key="hub.enterprise-db")
            return
        yield Row(FAIL, say("ent_db_unavailable_banner"),
                  say(_db_fix_key(), command="spoolwarden"),
                  group="Hub", key="hub.enterprise-db")
        return
    for one in (row, *(row.get("notes") or ())):     # the database row, then the notes beside it
        raw_state = str(one.get("state") or "fail")
        state = OK if raw_state == "ok" else INFO if raw_state == "info" else FAIL
        yield Row(state, str(one.get("text") or ""), str(one.get("fix") or ""),
                  group="Hub", key=str(one.get("key") or "hub.enterprise-db"))


def admin_sign_in_rows(cfg: dict | None = None) -> Iterator[Row]:
    """With the Enterprise module on: the `enterprise.admin_login_lost` condition's Checks row (`hub.admin-sign-in`),
    as the state check (database maintenance, an LDAP pass that could not disable the last administrator) left it.
    Nothing when the condition cannot be read."""
    cfg = cfg if cfg is not None else config.load()
    if not datastore_mode.enterprise_auth_forced() and "enterprise" not in modules.enabled(cfg):
        return
    from . import alerts_api
    try:
        from .enterprise import users
        lost = users.admin_sign_in_condition_raised()
    except Exception:  # noqa: BLE001 - a status view never fails because one row could not be built
        return
    say = alerts_api.say
    if lost:
        yield Row(FAIL, say("check_admin_sign_in_lost"), say("check_admin_sign_in_lost_fix"), group="Hub",
                  key=users.ADMIN_SIGN_IN_CHECK)
    else:
        yield Row(OK, say("check_admin_sign_in_ok"), group="Hub", key=users.ADMIN_SIGN_IN_CHECK)


def _oauth_state(old: Path) -> dict:
    """The OAuth store's data: oauth.xml, else the old oauth.json. Only reads (the hashed tokens stay 0600: the
    one-time move is the store's own). FileNotFoundError when neither exists."""
    from . import moved_store
    from .profiles import statexml
    if moved_store.in_database("C29"):
        from .enterprise.store.repos import connector
        with moved_store.read() as tx:
            return connector.state(tx, secrets=False)
    xml = statexml.xml_path(old)
    datastore_mode.guard_store("C29", xml)
    try:
        raw = xml.read_bytes()
    except FileNotFoundError:
        datastore_mode.guard_store("C29", xml)
        return json.loads(old.read_text(encoding="utf-8"))
    return statexml.loads(raw, statexml.tag_of(old))


def numbers(cfg: dict | None = None) -> dict:
    """What `status --json` carries beside the rows: `storage` is the answer of GET api/storage-use,
    `running_low` the number of spools running low (null when the events cannot be read)."""
    from . import alerts_api
    # The Checks rows explain a refusal. Keep independent numbers and never substitute zero.
    result = {}
    for key, read in (("storage", alerts_api.storage_view), ("running_low", lambda: low_spools(cfg))):
        try:
            result[key] = read()
        except moved_store.Unreachable:
            result[key] = None
        except Exception as exc:
            if datastore_mode.refusal_from(exc) is None:
                raise
            result[key] = None
    return result


def local_reader_rows(cfg: dict | None = None) -> Iterator[Row]:
    yield from _in("Label Reader", _local_reader_rows(cfg))


def _local_reader_rows(cfg: dict | None = None) -> Iterator[Row]:
    """The local label reader (local_intake): does it answer, which tiers it can use, the reader order."""
    from . import getting_started, intake, local_reader
    cfg = cfg if cfg is not None else config.load()
    https = local_reader.https_row(cfg)
    if https:                       # a reader on another machine at an http address
        yield Row(FAIL if https["state"] == "needs_a_look" else INFO, https["text"],
                  https["fix"] or "", key="label-reader.https")
    if demo.is_on():
        yield Row(INFO, demo.NOT_IN_DEMO, key="label-reader.local")      # no reader is asked in the demo
        return
    try:
        local_reader._token_in_database()
        h = local_reader.health(cfg)
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "label-reader.local")
        return
    if h.get("code") == datastore_mode.REFUSAL_CODE:
        yield Row(FAIL, f"{h['message']} ({h['reason']})", h["action"], key="label-reader.local")
        return
    if not h["ok"] and getting_started.reader_install_pending(cfg):     # switched on, nothing installed here
        _addr_say = address_texts.say
        yield Row(FAIL, _addr_say("reader_not_installed"), output.fill(
            getting_started.COMMANDS["reader"], command=address_texts.COMMAND), key="label-reader.not-installed")
    elif h["ok"]:
        tiers = ", ".join(f"{k} {'usable' if t['usable'] else 'not usable'}" for k, t in h["tiers"].items())
        yield Row(OK, f"local label reader answering at {h['url']} (version {h['version'] or '?'}, API "
                      f"{h['api_version']}; {tiers or 'no tiers listed'})", key="label-reader.local")
        if h["degraded"]:
            yield Row(INFO, f"local label reader {h['error']}", key="label-reader.local-degraded")
        if h["last_read_at"]:
            yield Row(INFO, f"local label reader: last read {h['last_read_at']}", key="label-reader.local-last-read")
    else:
        from . import local_intake_install as lii
        unit = lii.installed_identity()[3].removesuffix(".service")
        yield Row(FAIL, f"local label reader at {h['url']}: {h['error']}",
                  f"check that it runs (on its machine: systemctl status {unit}"
                  + "), or set its address: spoolwarden config, 9) Label reader", key="label-reader.local")
    order = intake.reader_order(cfg)
    names = {"local": "the local reader", "cloud": "Claude"}
    yield Row(INFO, "label reading: " + (", then ".join(names[r] for r in order) if order else "off"),
              key="label-reader.order")
    from . import cli, share_corrections
    try:
        sc_st = share_corrections.state(cfg, h)
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "label-reader.share-corrections")
        return
    sc_count = sc_st.get("count") or 0
    if sc_st.get("saved"):
        yield Row(INFO, output.fill(cli._cli_text("cli_status_share_corrections_on"), count=sc_count),
                  output.fill(cli._cli_text("cli_status_share_corrections_fix"), command=address_texts.COMMAND)
                  if sc_count > 0 else "", key="label-reader.share-corrections")
    elif sc_count > 0:
        yield Row(INFO, output.fill(cli._cli_text("cli_status_share_corrections_off_waiting"), count=sc_count),
                  output.fill(cli._cli_text("cli_status_share_corrections_fix"), command=address_texts.COMMAND),
                  key="label-reader.share-corrections")


def web_rows(cfg: dict | None = None) -> Iterator[Row]:
    """`spoolwarden web status`, row by row."""
    from . import cli
    cfg = cfg if cfg is not None else config.load()
    web = cfg.get("web") or {}
    on = modules.enabled(cfg)
    yield Row(OK if "web" in on else FAIL, "Web access is " + ("on" if "web" in on else "off"), "sudo spoolwarden features on web",
              key="web.access")
    public = str(web.get("public_url") or "").rstrip("/")
    yield Row(OK if public.startswith("https://") else FAIL, f"public URL {public or '(not set)'}",
              "set web.public_url in config.json (e.g. https://mcp.example.com/filament)", key="web.public-url")
    if public:
        yield Row(DETAIL, f"connector: {public}/mcp   web app: {public}/intake", key="web.public-url.detail")
    if (config.paths().etc / cli.WEB_PASSPHRASE).is_file():
        yield Row(OK, "sign-in passphrase is set", key="web.passphrase")
    else:   # only Claude's connector signs in with it: not a failure for someone using the phone web app alone
        yield Row(INFO, "sign-in passphrase not set: the Claude connector cannot sign in until "
                        + "sudo spoolwarden web passphrase", key="web.passphrase")
    port = int(web.get("port") or config.DEFAULTS["web"]["port"])
    up, why = cli._web_health(port)
    yield Row(OK if up else FAIL, f"web unit answers on 127.0.0.1:{port}" + ("" if up else f" ({why})"),
              "sudo systemctl restart filament-kit-web; "
              + "journalctl -u filament-kit-web", key="web.unit")
    if "remote" in on:
        window = str((cfg.get("remote") or {}).get("acme_window") or "")
        if window and not remote.window_ok(window):
            yield Row(FAIL, catalogue_text("check_acme_window", "remote.acme_window is {value}, which the renewal timer does not accept, so the renewal is not pinned to a time.", value=address_texts.clean_line(window)),
                      catalogue_text("check_acme_window_fix", "Set it again: sudo {command} config set remote.acme_window 03:30"),
                      key="web.acme-window")
        warn = remote.certificate_warning(remote.served_certificate())
        if warn:
            expired, text, fix = warn
            if expired:
                yield Row(FAIL, text, fix, key="web.certificate")
            else:
                yield Row(INFO, text, key="web.certificate")
                yield Row(DETAIL, f"fix: {fix}", key="web.certificate.detail")
    try:
        d = _oauth_state(config.paths().web / "oauth.json")
        now = time.time()
        live = sum(1 for v in (d.get("refresh") or {}).values() if (v.get("expires_at") or 0) > now)
        yield Row(DETAIL, f"connectors: {len(d.get('clients') or {})} registered, {live} signed in", key="web.connectors")
    except datastore_mode.DatastoreRefused as exc:
        yield _refusal_row(exc, "web.connectors")
    except FileNotFoundError:
        yield Row(DETAIL, "connectors: none signed in yet", key="web.connectors")
    except PermissionError:
        yield Row(DETAIL, _oauth_unreadable(), key="web.connectors")
    except moved_store.Unreachable:
        yield _unread_row("The connector sign-ins", "web.connectors", "")
    except (OSError, ValueError, AttributeError) as e:
        yield Row(DETAIL, f"connectors: cannot read the OAuth state ({type(e).__name__})", key="web.connectors")
    slots = "the Hub's printer bridge" if "printers" in on else "none"
    yield Row(DETAIL, f"printer slots: {slots}; tag readers: {len(cfg.get('tag_sources') or [])} "
                      f"+ {'Weigh Station' if (cfg.get('station') or {}).get('url') else 'no Weigh Station'}",
              key="web.slots")


def _oauth_unreadable() -> str:
    """The connectors row when the web unit's OAuth state cannot be read. The Hub's own service user may not read it
    by design (the Overview and `GET /api/health` run as that user), so it is told which command shows the count; a
    person without sudo is told to run as root."""
    euid = getattr(os, "geteuid", lambda: None)()
    if euid is not None and euid == config.uid_of(config.KIT_USER):
        return "connectors: the count is shown by sudo spoolwarden web status"
    return "connectors: cannot read (run as root)"


def hub_web_rows(cfg: dict | None = None) -> list[Row]:
    """`web_rows` as the Overview files them: under Hub, without "Web access is on" (design gap: no group for it)."""
    return [r for r in _in("Hub", _marked(web_rows(cfg), settings=True)) if r.text != "Web access is on"]


def collect(cfg: dict | None = None, client_factory=None, station_pairing: str | None = None) -> list[Row]:
    """The console's Overview: `status` without spending an Anthropic call, and `web status` when the web module is on."""
    with database_ask.once():
        database_ask.ask()
        token = _ASKED_UNITS.set({})
        try:
            return _collect(cfg, client_factory, station_pairing)
        finally:
            _ASKED_UNITS.reset(token)


def _collect(cfg: dict | None, client_factory, station_pairing: str | None) -> list[Row]:
    cfg = cfg if cfg is not None else checks_settings()[0]
    on = modules.enabled(cfg)
    out = list(rows(cfg, client_factory, live_key=False, station_pairing=station_pairing, waiting=False))
    if "web" in on:
        out += hub_web_rows(cfg)
    from .core.maintenance import health_rows

    out += _marked(health_rows(cfg), settings=True)
    if "print_management" in on and not demo.is_on():
        from .enterprise import store
        from .plugins.print_management import file_cleanup

        try:
            out += _marked(file_cleanup.status_rows(), settings=True)
        except (store.StoreError, OSError):
            out.append(_unread_row("The print file clean-up setting", "extension.print_management.file_cleanup", "Hub"))
    out += waiting_rows()
    return out
