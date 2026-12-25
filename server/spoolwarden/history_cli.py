"""History, analytics, export/import, undo, and report CLI commands (the design, command line s9.22-9.26, 09 Stage 13 )."""
from __future__ import annotations

import argparse
import logging
import datetime as dt
import pathlib
import sys
import urllib.parse
import uuid

from . import output
from .spools_cli import confirmed, down, fail

EVENTS_NEWEST = 50          # `activity` without --days shows this many of the newest
EVENTS_DAYS_MAX = 1000      # `activity --days <n>` shows up to this many, oldest first
UNDO_LOOK = 50              # plain `undo` looks at this many of the newest command-line changes
WHO_LOOK = 1000             # `--who <device name>` finds the name among this many of the newest events

EXPORT_SETS = ("usage", "locations", "recent", "activity", "printers", "lines",
               "spoolman-spools", "spoolman-filaments")

# ---------- texts (catalogue keys) ----------

CLI_ACTIVITY_EMPTY = "Nothing has been done in the last {days} days."
CLI_ACTIVITY_EMPTY_EVER = "Nothing has been done yet."
CLI_ACTIVITY_COUNT_ONE = "1 event in the last {days} days."
CLI_ACTIVITY_COUNT = "{n} events in the last {days} days."
CLI_ACTIVITY_MORE = "Showing the first 1000. Narrow it with --days, --who or --spool."
CLI_ACTOR_HUB = "The Hub"
CLI_ACTOR_PAGE = "Hub page"
CLI_ACTOR_CLI = "command line"
CLI_ACTOR_CONNECTOR = "Claude connector"
CLI_WHO_UNKNOWN = "unknown actor {who}."
CLI_WHO_UNKNOWN_FIX = "available: {names}"
CLI_UNDO_NONE = "Nothing has been changed from the command line in the last 7 days."
CLI_UNDO_ASK = "Undo it?"
CLI_UNDO_DONE = "Put back."
CLI_UNDO_NOT_FOUND = "there is no event {id}."
CLI_STATUS_HISTORY_EMPTY = "No check changes in the last {days} days."
CLI_USAGE_EMPTY_MONTH = "No filament used this month."
CLI_USAGE_EMPTY = "No filament used yet."
CLI_EXPORT_WROTE = "Wrote {n} rows to {file}."
log = logging.getLogger(__name__)  # this module's logger

CLI_IMPORT_SUMMARY = "Checked {total} rows: {ok} can be added, {bad} has problems."
CLI_IMPORT_SEEN = "Rows checked: {total}, with problems: {bad}."      # a file that is not added again
CLI_IMPORT_ASK_SPOOLS = "Spools to add: {n}. Add them?"      # the question before spools are added
CLI_IMPORT_ASK_LOCATIONS = "Apply {n} location changes?"
CLI_IMPORT_NOTHING = "Nothing to add."
CLI_IMPORT_BAD_CSV = "this is not a CSV file that Spoolwarden can read."
CLI_IMPORT_DONE_SPOOLS = "Spools added: {n} ({ids})."      # the receipt of an import of spools
CLI_IMPORT_DONE_LOCATIONS = "Added {add}, changed {change} locations."
CLI_IMPORT_STOPPED = "{reason}. Added before the import stopped: {rows}."      # an import that stopped part-way
CLI_IMPORT_STOPPED_ROW = "row {n} (spools {ids})"      # a row whose spools were all added
CLI_IMPORT_STOPPED_PART = "row {n} ({made} of {count}, spools {ids})"      # a row with only some of them
# so that no spool is added twice
CLI_IMPORT_STOPPED_FIX = ("take the rows that were added out of the file, and lower the count of a row that was added in "
                          "part. Then run the same command again.")
CLI_IMPORT_NO_SPOOL = "{reason}. No spool was added."      # stopped before the first spool
CLI_IMPORT_NO_LOCATION = "{reason}. No location was changed."      # the same for locations
CLI_IMPORT_AGAIN = "run the same command again when that is settled."      # the fix when nothing was added
# after the reason, when the answer for a spool was lost
CLI_IMPORT_UNKNOWN = "The result of row {n} is not known: a spool of it may have been added."
# the fix then, before the one for the rows that were added
CLI_IMPORT_UNSURE = "look at the newest spools first, because the last request may have added one."
CLI_IMPORT_ANSWER_LOST = "the Hub did not answer, so some or all spools may be added."      # the add was sent, its answer lost
CLI_IMPORT_ANSWER_LOST_FIX = "run the same command again to see what is there."      # the fix for that
IMPORT_WAIT_S = 3600  # how long `import spools` waits for the Hub's answer: thousands of spools take minutes
CLI_REPORT_DONE = "Hub report written: {file}"
CLI_BACKUP_PW_UNSET = "Backup password is not set."
CLI_BACKUP_PW_NEW = "New backup password, at least 10 characters: "
CLI_BACKUP_PW_AGAIN = "New backup password again: "
CLI_BACKUP_PW_MISMATCH = "the two passwords do not match."
CLI_BACKUP_PW_SHORT = "use at least 10 characters."
CLI_BACKUP_PW_WRITE_DOWN = ("Write this password down. Without it these backups cannot be restored, and Spoolwarden "
                            "cannot recover it.")
CLI_BACKUP_PW_SAVED = "Backup password set. Every backup is now encrypted."
CLI_BACKUP_PW_REMOVE_ASK = ("Remove the backup password? New backups are plain again. Backups already made stay "
                            "encrypted and need the password they were made with.")
CLI_BACKUP_PW_REMOVED = "Removed the backup password."


def catalogue_texts() -> dict[str, str]:
    """{catalogue key: English text} of every CLI_* constant in this module."""
    return {k.lower(): v for k, v in vars(sys.modules[__name__]).items()
            if k.startswith("CLI_") and isinstance(v, str)}


def _since_at(days: int) -> str:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(days)))
    return cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")


def _who_label(actor: dict) -> str:
    t = actor.get("type", "")
    if actor.get("name"):
        return actor["name"]
    return {"hub": CLI_ACTOR_HUB, "page": CLI_ACTOR_PAGE, "cli": CLI_ACTOR_CLI,
            "connector": CLI_ACTOR_CONNECTOR}.get(t, t or CLI_ACTOR_HUB)


def _resolve_who(api, who: str) -> tuple[str | None, list[str]]:
    """Map `--who <name>` to `actor=<type>[:<id>]`; returns (param, available_names). A device is found by the name
    or id it has in the newest events (the paired devices are not an API route)."""
    fixed = {
        "the hub": "hub",
        "hub": "hub",
        CLI_ACTOR_PAGE.lower(): "page",
        "page": "page",
        CLI_ACTOR_CLI: "cli",
        "cli": "cli",
        CLI_ACTOR_CONNECTOR.lower(): "connector",
        "connector": "connector",
    }
    low = who.strip().lower()
    if low in fixed:
        return fixed[low], []
    names = [CLI_ACTOR_HUB, CLI_ACTOR_PAGE, CLI_ACTOR_CLI, CLI_ACTOR_CONNECTOR]
    try:
        seen = (api.get("/api/events?" + urllib.parse.urlencode(
            [("activity", "1"), ("newest", str(WHO_LOOK))])) or {}).get("events") or []
    except Exception:  # noqa: BLE001 - the names are a courtesy; a name not found ends as "unknown actor"
        seen = []
    devs: dict[str, str] = {}
    for ev in seen:
        a = ev.get("actor") or {}
        if a.get("type") == "device" and a.get("id"):
            devs[str(a["id"])] = a.get("name") or ""
    for did, dname in devs.items():
        if dname and dname not in names:
            names.append(dname)
        if dname.lower() == low or did == who:
            return f"device:{did}", names
    return None, names


# ---------- activity ----------

def cmd_activity(api, *, spool: int | None = None, who: str | None = None, days: int | None = None) -> int:
    """The design, command line: without `days` the newest 50 (`newest=50`), newest first; with `days` the events
    from that time on (`since_at`), up to 1000, oldest first. `--json` prints the Hub's answer as it came."""
    if api is None:
        return down()
    from .web.slots import SlotError
    params: list[tuple[str, str]] = [("activity", "1")]
    if spool is not None:
        params.append(("subject", f"spool:{spool}"))
    if who:
        actor_param, names = _resolve_who(api, who)
        if actor_param is None:
            output.error(CLI_WHO_UNKNOWN.format(who=who), CLI_WHO_UNKNOWN_FIX.format(names=", ".join(names)))
            return output.USAGE
        params.append(("actor", actor_param))
    window = [("since_at", _since_at(days)), ("limit", str(EVENTS_DAYS_MAX))] if days is not None else [
        ("newest", str(EVENTS_NEWEST))]
    more = False
    try:
        r = api.get("/api/events?" + urllib.parse.urlencode(params + window))
        evs = list(r.get("events") or [])
        if days is not None and len(evs) >= EVENTS_DAYS_MAX:
            # a full page: more exist when the newest matching event is past the last one shown
            top = (api.get("/api/events?" + urllib.parse.urlencode(params + [("newest", "1")])) or {}).get("events")
            more = bool(top) and int(top[-1].get("id") or 0) > int(evs[-1].get("id") or 0)
    except SlotError as e:
        return fail(e)
    if days is None:
        evs.reverse()                                   # the newest first
    output.emit(r)
    if not evs:
        output.out(CLI_ACTIVITY_EMPTY.format(days=days) if days is not None else CLI_ACTIVITY_EMPTY_EVER)
        return 0
    rows = []
    for ev in evs:
        mark = "undo" if (ev.get("undo") or {}).get("possible") else ("(undone)" if ev.get("undone") else "")
        what = ev.get("text") or ev.get("kind") or ""
        rows.append([ev.get("id"), ev.get("at", "")[:16].replace("T", " "), _who_label(ev.get("actor") or {}),
                     what, mark])
    output.out_lines(output.table(["ID", "TIME", "WHO", "WHAT", ""], rows, long=3, right=(0,)))
    if days is None:
        return 0
    output.out()
    output.out(CLI_ACTIVITY_COUNT_ONE.format(days=days) if len(evs) == 1
               else CLI_ACTIVITY_COUNT.format(n=len(evs), days=days))
    if more:
        output.out(CLI_ACTIVITY_MORE)
    return 0


# ---------- undo ----------

def _need_root(command: str) -> int | None:
    """None when this runs as root; else the exit code after the `sudo` error. These commands read or change what the
    Hub's service user cannot reach, so they run as root and call the modules, not the Hub page's routes (D5)."""
    from . import cli
    if cli._is_root():
        return None
    return output.need_sudo(cli._sudo_command(command))


def _cli_actors() -> list[str]:
    """The actor filters of this command line's changes: `cli`, and with Enterprise on also the command line's own
    pairing (`device:<id>`), whose Hub changes the audit trail keeps under that device (api._actor_name). A settings
    read that fails counts as Enterprise on."""
    from . import config, modules, pairing
    from .web.slots import CLI_DEVICE
    try:
        enterprise_on = "enterprise" in modules.enabled(config.load())
    except Exception:  # noqa: BLE001
        enterprise_on = True
    if not enterprise_on:
        return ["cli"]
    try:
        own = [d["id"] for d in pairing.devices() if d.get("name") == CLI_DEVICE]
    except Exception:  # noqa: BLE001
        own = []
    return ["cli", *(f"device:{i}" for i in own)]


def cmd_undo(api, sm_factory, *, event_id: int | None = None, yes: bool = False) -> int:
    rc = _need_root("sudo spoolwarden undo" + (f" {event_id}" if event_id is not None else ""))
    if rc is not None:
        return rc
    if api is None:
        return down()
    from .web.slots import SlotError
    target = None
    if event_id is None:
        found: dict = {}
        try:        # `newest` alone: the Hub refuses it together with since_at; the 7 days are cut here
            for actor in _cli_actors():
                r = api.get("/api/events?" + urllib.parse.urlencode([
                    ("activity", "1"), ("actor", actor), ("newest", str(UNDO_LOOK)),
                ]))
                for e in r.get("events") or []:
                    found[e.get("id")] = e
        except SlotError as e:
            return fail(e)
        cutoff = _since_at(7)
        # D15: plain `undo` is for the NEWEST change of this command line and never skips to an older one: when that one is already
        # undone (a compensating event of an earlier undo is the newest, too) or cannot be undone, it says so and names `activity`
        evs = [e for e in sorted(found.values(), key=lambda e: int(e.get("id") or 0), reverse=True)
               if str(e.get("at") or "") >= cutoff]
        if not evs:
            output.emit({"ok": False, "none": True})
            output.out(CLI_UNDO_NONE)
            return 0
        target = evs[0]
        if not (target.get("undo") or {}).get("possible"):
            from .station.page import say as catalogue_say
            text = catalogue_say("cli_undo_newest_cannot")
            output.emit({"ok": False, "newest_cannot_be_undone": True, "id": target.get("id"), "text": text})
            output.out(text)
            return 0
        event_id = target["id"]
    else:
        try:
            r = api.get("/api/events?" + urllib.parse.urlencode([("since", str(max(0, int(event_id) - 1))),
                                                                 ("limit", "1")]))
            evs = r.get("events") or []
            target = next((e for e in evs if e.get("id") == int(event_id)), None)
        except SlotError as e:
            return fail(e)
        if target is None:
            output.error(CLI_UNDO_NOT_FOUND.format(id=event_id))
            return output.USAGE

    what = target.get("text") or target.get("kind") or f"event {event_id}"
    output.out(f"{target.get('at', '')[:16].replace('T', ' ')} · {what}")
    rc = confirmed(CLI_UNDO_ASK, f"undo event {event_id}", f"sudo spoolwarden undo {event_id}", yes)
    if rc is not None:
        return rc
    from . import event_sink, undo
    from .inventory_client import InventoryError
    try:
        with event_sink.acting({"type": "cli"}):
            res = undo.undo_event(event_id, sm_factory(), actor={"type": "cli"})
    except (undo.EventNotFound, undo.UndoError, InventoryError) as e:
        output.emit({"ok": False, "error": type(e).__name__, "text": str(e)})
        output.error(str(e))
        return output.FAILED
    output.emit({"ok": True, **res})
    output.out(CLI_UNDO_DONE)
    if res.get("note"):
        output.out(res["note"])
    return 0


# ---------- status --history ----------

def run_status_history(api, *, days: int = 7) -> int:
    if api is None:
        return down()
    from .web.slots import SlotError
    try:
        r = api.get(f"/api/health?days={30 if int(days) == 30 else 7}")
    except SlotError as e:
        return fail(e)
    output.emit(r)
    changes = r.get("changes") or []
    if not changes:
        output.out(CLI_STATUS_HISTORY_EMPTY.format(days=days))
        return 0
    rows = [[c.get("at", "")[:16].replace("T", " "), c.get("text") or c.get("key", ""),
             f"{c.get('from', '')} -> {c.get('to', '')}"] for c in changes]
    output.out_lines(output.table(["TIME", "CHECK", "CHANGE"], rows, long=1))
    return 0


# ---------- usage ----------

def cmd_usage(api, *, by: str | None = None, printer: str | None = None) -> int:
    if api is None:
        return down()
    from .web.slots import SlotError
    q = [("months", "12")]
    if printer:
        q.append(("printer", printer))
    try:
        r = api.get("/api/analytics?" + urllib.parse.urlencode(q))
    except SlotError as e:
        return fail(e)
    output.emit(r)
    if by == "month":
        months = r.get("months") or []
        if not months:
            output.out(CLI_USAGE_EMPTY)
            return 0
        rows = [[m.get("month", ""), f"{int(round(m.get('grams') or 0)):,}", m.get("prints", 0),
                 m.get("unfinished_prints", 0), m.get("top_material") or ""] for m in months]
        output.out_lines(output.table(["MONTH", "GRAMS", "PRINTS", "DID NOT FINISH", "MOST USED MATERIAL"],
                                      rows, right=(1, 2, 3)))
        return 0
    insights = r.get("insights") or []
    if not insights:
        output.out(CLI_USAGE_EMPTY_MONTH)
        return 0
    for item in insights:
        if item.get("text"):
            output.out(item["text"])
    for note in r.get("notes") or []:
        output.out(note)
    return 0


# ---------- export / import ----------

def cmd_export(sm_factory, *, dataset: str, out_file: str | None = None, days: int | None = None,
               printer: str | None = None) -> int:
    rc = _need_root(f"sudo spoolwarden export {dataset}")
    if rc is not None:
        return rc
    from . import csv_io
    params: dict = {}
    if days is not None:
        params["days"] = days
    if printer:
        params["printer"] = printer
    try:
        if dataset.startswith("spoolman-"):
            params["sm"] = sm_factory()
        from . import audit_read
        data = csv_io.export_csv(dataset, **params, audit=audit_read.token("cli"))   # root reads the files anyway
    except csv_io.CsvError as e:
        output.error(e.message)
        return output.FAILED
    text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data)
    if out_file:
        with open(out_file, "w", encoding="utf-8", newline="") as fh:     # the CSV's own line ends, on every system
            fh.write(text)
        nrows = max(0, len([ln for ln in text.splitlines() if ln.strip()]) - 1)
        output.emit({"ok": True, "file": out_file, "rows": nrows})
        output.out(CLI_EXPORT_WROTE.format(n=nrows, file=out_file))
    else:
        sys.stdout.write(text)
    return 0


def _import_call(sm_factory, csv_text: str, dry_run: bool) -> dict:
    """The Hub page's locations import (setup_console/history_tab._call_import), made as the command line."""
    from . import csv_io, event_sink
    with event_sink.acting({"type": "cli"}):
        return csv_io.import_locations(csv_text, dry_run=dry_run, sm=sm_factory())


def _hub_import(api, data: bytes, import_id: str, dry_run: bool, again: bool) -> dict:
    """A spools import goes to the running Hub, as the page's does: the Hub keeps the records of what a file added,
    which the command line's own database login may not write."""
    query = urllib.parse.urlencode({"client": "cli", "dry_run": int(dry_run), "import_id": import_id, "again": int(again)})
    return api.post_file(f"/api/import/spools?{query}", data, IMPORT_WAIT_S)


def _hub_refused(e, sent: bool) -> int:
    """What the Hub answered instead of a result (a web.slots.SlotError). `sent`: the spools were asked for, so an
    answer that never came says nothing about them."""
    reply = e.reply
    if reply.get("error") == "import_failed":
        output.error(reply.get("message") or str(e), reply.get("fix") or None)
        if "spool_ids" in reply:
            output.emit({**{k: reply.get(k) for k in ("ok", "spool_ids", "rows_added", "row_unknown")},
                         "error": reply.get("message"), "fix": reply.get("fix")})
        return output.FAILED
    if sent and (e.code == "unreachable" or ((e.http or 0) >= 500 and not e.is_datastore_refusal)):
        output.error(CLI_IMPORT_ANSWER_LOST, CLI_IMPORT_ANSWER_LOST_FIX)
        return output.FAILED
    return fail(e)


def _answer_lost(partial, cause: BaseException | None) -> bool:
    """True when the import stopped at a spool that was sent and may be stored: no answer, an answer that is no spool, or
    a failure of the service or of a proxy before it (500, 502, 504). A 503 and every 4xx refuse the spool, and a
    connection that was refused never carried it."""
    from .inventory_client import InventoryError
    if not partial.waiting or not isinstance(cause, InventoryError) or cause.unsent:
        return False
    return cause.unsure or cause.status is None or (cause.status >= 500 and cause.status != 503)


def _failure(kind: str, csv_text: str, e: Exception) -> tuple[str, str, dict]:
    """Why the inventory or the database mode stopped an import, what was already made, and what to do next:
    (the sentence, the fix, the JSON document without them)."""
    from . import csv_io, datastore_mode, datastore_status, inventory, locations_cli, storage_api
    from .inventory_client import InventoryError
    denial = datastore_mode.refusal_from(e)
    cause = e.__cause__ if isinstance(e, inventory.AddFailed) else e
    fields = datastore_status.refusal_fields(denial) if denial is not None else {}    # a stopped move's way on
    if denial is not None:
        why = f"{fields['message'].rstrip('.')} ({denial.reason})"
    else:
        why = (locations_cli.reason(cause) if isinstance(cause, InventoryError) else str(e)).rstrip(".")
    steps = [fields["action"].rstrip(".") + "."] if fields.get("action") else []
    doc: dict = {"ok": False}
    if kind == "spools":
        partial = e.partial if isinstance(e, inventory.AddFailed) else inventory.AddResult(dry=True)
        ids = partial.spool_ids
        rows = csv_io.rows_of_spools(csv_text, ids)
        # the row of the spool after the last one that is known
        unknown = csv_io.rows_of_spools(csv_text, [*ids, 0])[-1]["n"] if _answer_lost(partial, cause) else None
        if rows:
            made = ", ".join((CLI_IMPORT_STOPPED_ROW if len(r["spool_ids"]) == r["count"] else CLI_IMPORT_STOPPED_PART).format(
                n=r["n"], made=len(r["spool_ids"]), count=r["count"], ids=", ".join(map(str, r["spool_ids"]))) for r in rows)
            what = CLI_IMPORT_STOPPED.format(reason=why, rows=made)
        else:
            what = f"{why}."
        if unknown is not None:
            what = f"{what} {CLI_IMPORT_UNKNOWN.format(n=unknown)}"
            steps.append(CLI_IMPORT_UNSURE)
        if rows or unknown is not None:
            steps.append(CLI_IMPORT_STOPPED_FIX)
        else:
            what = CLI_IMPORT_NO_SPOOL.format(reason=why)
            steps.append(CLI_IMPORT_AGAIN)
        doc.update(spool_ids=list(ids), rows_added=rows, row_unknown=unknown)
    elif inventory.pending_rename() is not None:        # some spools may have their new place already
        what = f"{why}. {storage_api.say('storage_error_rename_unfinished')}"
        steps.append(storage_api.say("storage_fix_rename_unfinished"))
    else:
        what = CLI_IMPORT_NO_LOCATION.format(reason=why)
        steps.append(CLI_IMPORT_AGAIN)
    fix = " ".join(s[:1].upper() + s[1:] if i else s for i, s in enumerate(steps))
    return what, fix, doc


def _stopped(e, again: bool) -> tuple[str, str, dict]:
    """A spool import that added some of its spools and no more: the same as `_failure` gives."""
    from .station.page import say
    if e.code == "csv_import_stopped":
        fix = CLI_IMPORT_AGAIN[:1].upper() + CLI_IMPORT_AGAIN[1:]
        if again:
            fix = f"{fix} {say('csv_import_no_again_cli')}"
    elif e.code == "csv_import_partly":
        fix = CLI_IMPORT_STOPPED_FIX
    else:
        fix = say("csv_import_missing_fix")
    return e.message, fix, {"ok": False, "spool_ids": e.spool_ids, "rows_added": e.rows_added,
                            "row_unknown": e.row_unknown}


def import_refusal(csv_text: str, e: Exception, again: bool) -> tuple[str, str, dict] | None:
    """For the Hub, of a spools import that `import spools` sent: what the command prints for `e`, or None when `e` is
    none of an import's refusals."""
    from . import csv_io, datastore_mode
    from .inventory import AddFailed
    from .inventory_client import InventoryError
    from .profiles.errors import ProfileError
    if isinstance(e, csv_io.CsvError) and (e.rows_added or e.row_unknown is not None or e.code.startswith("csv_import_")):
        return _stopped(e, again)
    if isinstance(e, (InventoryError, AddFailed, datastore_mode.DatastoreRefused)):
        return _failure("spools", csv_text, e)
    if isinstance(e, (ValueError, ProfileError)):
        return getattr(e, "message", None) or str(e), "", {}
    return None


def _import_failed(csv_text: str, e: Exception) -> int:
    """Print why a locations import stopped."""
    what, fix, doc = _failure("locations", csv_text, e)
    output.error(what, fix)
    output.emit({**doc, "error": what, "fix": fix})
    return output.FAILED


def cmd_import(sm_factory, *, kind: str, file: str, yes: bool = False, again: bool = False, api=None) -> int:
    rc = _need_root(f"sudo spoolwarden import {kind} {file}")
    if rc is not None:
        return rc
    from . import datastore_mode
    from .inventory import AddFailed
    from .inventory_client import InventoryError
    from .profiles.errors import ProfileError
    from .web.slots import SlotError
    stopped = (InventoryError, AddFailed, datastore_mode.DatastoreRefused)      # what the inventory or the mode refuses
    try:
        raw_bytes = pathlib.Path(file).read_bytes()
    except OSError as e:
        output.error(f"cannot read {file}: {e.strerror or e}")
        return output.FAILED
    try:
        csv_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        output.error(CLI_IMPORT_BAD_CSV)
        return output.FAILED
    if kind == "spools" and api is None:
        return down()
    import_id = str(uuid.uuid4())       # one for this run's preview and add

    def call(dry_run: bool) -> dict:
        if kind == "spools":
            return _hub_import(api, raw_bytes, import_id, dry_run, again)
        return _import_call(sm_factory, csv_text, dry_run)
    try:
        dry = call(True)
    except SlotError as e:
        return _hub_refused(e, sent=False)
    except stopped as e:
        return _import_failed(csv_text, e)
    except (ValueError, ProfileError) as e:
        output.error(getattr(e, "message", None) or str(e))
        return output.FAILED
    rows = dry.get("rows") or []
    ok_count = sum(1 for r in rows if r.get("ok"))
    bad_count = len(rows) - ok_count
    summary = CLI_IMPORT_SEEN if dry.get("imported") else CLI_IMPORT_SUMMARY
    output.out(summary.format(total=len(rows), ok=ok_count, bad=bad_count))
    if rows:
        trows = [[r.get("n"), r.get("line") or "left out",
                  "; ".join(p.get("text", "") for p in r.get("problems") or [])] for r in rows]
        output.out_lines(output.table(["ROW", "WHAT", "PROBLEMS"], trows, long=1, right=(0,)))
    add_n = int(dry.get("add") or 0) + int(dry.get("change") or 0)
    if dry.get("imported"):
        if dry.get("unfinished"):       # all spools are there; what follows a save is still to be written
            try:
                call(False)
            except (SlotError, ValueError, ProfileError) as e:
                log.warning("what follows the earlier import waits: %s", e)
        output.emit({**dry, "dry": True})
        output.out(dry["message"])
        return 0 if dry["imported"] == "whole" else output.FAILED
    if dry.get("message"):
        output.out(dry["message"])
    if add_n <= 0 and not dry.get("before"):
        output.emit({**dry, "dry": True})
        output.out(CLI_IMPORT_NOTHING)
        return output.FAILED
    ask = CLI_IMPORT_ASK_SPOOLS.format(n=dry.get("add", 0)) if kind == "spools" else CLI_IMPORT_ASK_LOCATIONS.format(
        n=add_n)
    rc = confirmed(ask, f"import {kind}", f"sudo spoolwarden import {kind} {file}{' --again' if again else ''}", yes)
    if rc is not None:
        return rc
    try:
        res = call(False)
    except SlotError as e:
        return _hub_refused(e, sent=True)
    except stopped as e:
        return _import_failed(csv_text, e)
    except (ValueError, ProfileError) as e:
        output.error(getattr(e, "message", None) or str(e))
        return output.FAILED
    output.emit(res)
    if kind == "spools":
        ids = ", ".join(str(i) for i in (res.get("spool_ids") or []))
        output.out(CLI_IMPORT_DONE_SPOOLS.format(n=res.get("add", 0), ids=ids))
        if res.get("imported"):
            output.out(res["message"])
    else:
        output.out(CLI_IMPORT_DONE_LOCATIONS.format(add=res.get("add", 0), change=res.get("change", 0)))
    return 0


# ---------- backup password / restore --password-file / report ----------

def read_password_file(path: str) -> str:
    """Read a backup/restore password from `path` (single line, stripped of trailing newline)."""
    return pathlib.Path(path).read_text(encoding="utf-8").rstrip("\r\n")


def _ask_new_password() -> tuple[str | None, int]:
    """The design, command line: the new password, typed twice (both secret). (password, 0) or (None, exit code after the error)."""
    from . import backup, secret_input
    if not output.terminal():
        output.error("setting a backup password needs a terminal.", "run it at a terminal:",
                     cmd="sudo spoolwarden backup password")
        return None, output.USAGE
    try:
        first = secret_input.ask(CLI_BACKUP_PW_NEW)
        if len(first) < backup.MIN_PASSWORD_LEN:
            output.error(CLI_BACKUP_PW_SHORT)
            return None, output.USAGE
        if secret_input.ask(CLI_BACKUP_PW_AGAIN) != first:
            output.error(CLI_BACKUP_PW_MISMATCH)
            return None, output.USAGE
    except (EOFError, KeyboardInterrupt):
        output.error("setting a backup password needs a terminal.", "run it at a terminal:",
                     cmd="sudo spoolwarden backup password")
        return None, output.USAGE
    return first, 0


def run_backup_password(*, remove: bool = False, show: bool = False, password: str | None = None,
                        yes: bool = False) -> int:
    """`backup password`: the helper's own functions, as `backup keep` calls them (the password file
    is root-only). Setting asks twice unless `password` is given; `--remove` asks first; `--show` prints the password
    (its JSON form is only `{"set": ...}`, a stored secret is never in JSON)."""
    from . import backup, helper
    from .helper import ops_backup
    try:
        if show:
            pw = backup.read_password() if backup.password_set() else None
            output.emit({"set": pw is not None})
            output.out(pw if pw is not None else CLI_BACKUP_PW_UNSET)
            return 0
        if remove:
            rc = confirmed(CLI_BACKUP_PW_REMOVE_ASK, "remove the backup password", "sudo spoolwarden backup password "
                           "--remove", yes)
            if rc is not None:
                return rc
            ops_backup._backup_password_remove({})
            output.emit({"ok": True, "set": False})
            output.out(CLI_BACKUP_PW_REMOVED)
            return 0
        if password is None:
            password, rc = _ask_new_password()
            if password is None:
                return rc
        elif len(password) < backup.MIN_PASSWORD_LEN:
            output.error(CLI_BACKUP_PW_SHORT)
            return output.USAGE
        ops_backup._backup_password_set({"password": password})
    except helper.Refused as e:
        output.error(str(e).rstrip(".") + ".")
        return output.USAGE
    output.emit({"ok": True, "set": True})
    output.out(CLI_BACKUP_PW_WRITE_DOWN)
    output.out(CLI_BACKUP_PW_SAVED)
    return 0


def cmd_report(*, out_file: str | None = None) -> int:
    rc = _need_root("sudo spoolwarden report")
    if rc is not None:
        return rc
    from . import report
    try:
        path = report.collect(out=out_file)
    except OSError as e:
        output.error(str(e))
        return output.FAILED
    shown = out_file or str(path)
    output.emit({"ok": True, "file": shown})
    output.out(CLI_REPORT_DONE.format(file=shown))
    return 0


# ---------- parser wiring ----------

def add_parser(sub) -> None:
    p = sub.add_parser("activity", help="show what was done on the Hub")
    p.add_argument("--spool", type=int, default=None, help="only this spool")
    p.add_argument("--who", default=None, help="filter by who did it")
    p.add_argument("--days", type=int, default=None, help="how many days back (default: the newest 50 events)")

    p = sub.add_parser("undo", help="undo a spool or slot change (root)")
    p.add_argument("event_id", nargs="?", type=int, default=None, help="event id to undo (default: last CLI change)")
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")

    p = sub.add_parser("usage", help="show filament used by printers")
    p.add_argument("--by", choices=["month"], default=None, help="show monthly table")
    p.add_argument("--printer", default=None, help="only this printer")

    p = sub.add_parser("export", help="export Hub data as CSV (root)")
    p.add_argument("dataset", choices=EXPORT_SETS, help="which dataset to export")
    p.add_argument("--out", default=None, help="write to file instead of stdout")
    p.add_argument("--days", type=int, default=None, help="days to include (usage/activity)")
    p.add_argument("--printer", default=None, help="filter usage by printer")

    p = sub.add_parser("import", help="import spools or locations from CSV (root)")
    p.add_argument("kind", choices=["spools", "locations"], help="what to import")
    p.add_argument("file", help="CSV file to import")
    p.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--again", action="store_true", help="add the spools of a file that was imported before once more")

    p = sub.add_parser("report", help="collect a redacted Hub report (root)")
    p.add_argument("--out", default=None, help="copy the report to this file")


def run(args: argparse.Namespace, api, sm_factory=None) -> int:
    if sm_factory is None:
        from . import cli
        sm_factory = cli._default_spoolman
    if args.cmd == "activity":
        return cmd_activity(api, spool=args.spool, who=args.who, days=args.days)
    if args.cmd == "undo":
        return cmd_undo(api, sm_factory, event_id=args.event_id, yes=args.yes)
    if args.cmd == "usage":
        return cmd_usage(api, by=args.by, printer=args.printer)
    if args.cmd == "export":
        return cmd_export(sm_factory, dataset=args.dataset, out_file=args.out, days=args.days, printer=args.printer)
    if args.cmd == "import":
        return cmd_import(sm_factory, kind=args.kind, file=args.file, yes=args.yes, again=args.again, api=api)
    if args.cmd == "report":
        return cmd_report(out_file=args.out)
    return output.USAGE
