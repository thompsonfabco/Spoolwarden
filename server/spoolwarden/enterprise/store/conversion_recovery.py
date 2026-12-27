"""Going on after a conversion that did not end (T06-6, T06 plan 5.3): start, resume, abandon, and what the boot
check may undo by itself. The point of no return is the cutover row and nothing else (TF-24); before it the sources are
the authority and abandon gives the earlier installation back."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ... import config
from ... import datastore_mode as dm, datastore_status, safe_fs
from ...import_adapters import core
from ...inventory import import_look, import_rows
from . import conversion_files as files
from . import conversion_freeze as freezer
from . import conversion_import, conversion_preflight, conversion_replay, conversion_seals, conversion_validate

_START_DATABASE = ("start the database (the Hub's own: sudo spoolwarden enterprise db start), "
                   "then run this again")    # what to do when the database is down
log = logging.getLogger(__name__)              # a database a resume could not start
REPORT = "report.json"                          # the last validation's findings, in the run's folder


_SQLITE_ERROR = 1            # sqlite3.SQLITE_ERROR, the generic result code
RESTORED = "restored.txt"    # in the snapshot folder: what an abandon has put back


def _cutover(probe: Callable[[Path], tuple[str, str]] | None) -> str:
    """What the database says about the cutover row (dm.DB_*)."""
    return (probe or dm.probe_database)(config.paths().etc / "enterprise" / "database.xml")[0]


def _require_before_cutover(probe) -> None:
    answer = _cutover(probe)
    if answer == dm.DB_ROW:
        raise freezer.FreezeRefused("activated", "the database already holds the cutover row: this conversion is past "
                                    "the point of no return and cannot be abandoned or imported again")
    if answer != dm.DB_NO_ROW:
        raise freezer.FreezeRefused("database", f"the database cannot say whether it was activated; {_START_DATABASE}")


@contextmanager
def _connections():
    """(the owner's connection, the helper's), both in autocommit."""
    from .restore.models import _build_conninfo_for_role, _connect

    opened = []
    try:
        try:
            for role in ("owner", "helper_w"):
                opened.append(_connect(_build_conninfo_for_role(role)[0], autocommit=True))
            # a move reads large files inside its transactions, longer than the owner's idle limit
            opened[0].execute("SET idle_in_transaction_session_timeout = 0")
        except Exception as exc:  # noqa: BLE001 - whatever stops the connection, nothing has changed yet
            raise freezer.FreezeRefused("database", f"no database connection ({exc}); {_START_DATABASE}") from exc
        yield tuple(opened)
    finally:
        for connection in opened:
            connection.close()


def stays_frozen(probe: Callable[[Path], tuple[str, str]] | None = None) -> bool | None:
    """For the boot check, under a dead conversion's MIGRATING record: False when the earlier mode can simply be given
    back (this run's seals are then removed). None when there is no run file and the database does not answer:
    the record is left for the next check. It never writes the database."""
    run = freezer.load_run()
    if run is None and probe is None and not (config.paths().etc / "enterprise" / "database.xml").exists():
        return False        # no database was ever set up: there was nothing to convert
    found = _cutover(probe)     # asked first: a lost run file says nothing about the database
    if found == dm.DB_ROW or (run is not None and found != dm.DB_NO_ROW):
        return True
    if run is None:
        return False if found == dm.DB_NO_ROW else None
    if run.hashes_complete:
        try:
            if freezer.changed(run.source.state.parent, core.Source.installed()):
                return True
        except (OSError, ET.ParseError):        # without the manifest nothing can be shown to be unchanged
            return True
    conversion_seals.remove(run.cutover_id, core.Source.installed())
    return False


def way_out(probe: Callable[[Path], tuple[str, str]] | None = None) -> str:
    """Which command can end the run the boot check leaves frozen, for its advice: "resume" (activated), "abandon" (the
    sources no longer match the snapshot), "database" (it must answer first) or "" (not known). Reads only."""
    found = _cutover(probe)
    if found == dm.DB_ROW:
        return "resume"
    if found != dm.DB_NO_ROW:
        return "database"
    run = freezer.load_run()
    if run is None or not run.hashes_complete:
        return ""
    try:
        return "abandon" if freezer.changed(run.source.state.parent, core.Source.installed()) else ""
    except (OSError, ET.ParseError):
        return "abandon"


# ---------------------------------------------------------------- start, resume and resolve

def _validate(owner, run: freezer.Conversion):
    """Check the import. A finding stops the run, frozen: the report is kept for `resolve`."""
    report = conversion_validate.validate_frozen(owner, run)
    if report.ok:
        return report
    path = run.source.state.parent / REPORT
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
        handle.write(conversion_validate.describe(report))
    listed = "".join(f"\n  {number}. {f.kind}: {f.table} {f.key} ({f.store})"
                     for number, f in enumerate(report.findings, 1))
    if report.way_on:
        listed += f"\n{report.way_on}"
    way = "To try again: `sudo spoolwarden datastore migrate --abandon`, then start the conversion again."
    if any(f.kind == "collision" for f in report.findings):     # only a collision has a row to keep
        way += ("\nFor a collision: `sudo spoolwarden datastore migrate --resolve <report> --keep existing`, then "
                "`--resume`. Or `--abandon`.")
    raise freezer.FreezeRefused("validation", f"the import does not match, report {path}:{listed}\n{way}")


def _line_digest(line: str) -> str:
    return conversion_validate.line_digest(line)


def _verify(owner, run: freezer.Conversion, done, confirm: Callable[[list[str]], bool] | None) -> None:
    """What must hold before anything is final: every record left out was shown to the owner with its reason and
    accepted; the import matches, where a record an adapter refuses passes only when accepted; then the same answers
    through the program's own readers (T06-5b), where a record is missing only when an accepted refusal names it."""
    refused = [(r, conversion_validate.refusal_line(r)) for r in getattr(done, "refused", ())]
    new = [line for _r, line in refused if _line_digest(line) not in run.accepted]
    if new:
        if confirm is None or not confirm(new):
            raise freezer.FreezeRefused("left_out", "these records would be left out and were not accepted:\n  "
                                        + "\n  ".join(new))
        run.accepted += tuple(_line_digest(line) for line in new)
        run.set_phase(run.phase)
    datastore_status.publish("check", run=run.run_id, record=run.record)
    report = _validate(owner, run)
    if done is not None:
        done.holes = list(getattr(report, "holes", ()))
    agreed = [r for r, line in refused if _line_digest(line) in run.accepted]
    import_look.check_frozen(owner, run, agreed)


@dataclass(frozen=True)
class Handover:
    """What activation (T07) takes over, in this process, with the Hub still frozen."""
    run: freezer.Conversion             # run and cutover id, the snapshot's copies, the units that ran
    lock: dm.TransitionLock             # the held transition lock
    owner: Any                          # the owner's connection, autocommit
    helper: Any                         # the helper's connection, autocommit
    seals: tuple[dict[str, str], ...]   # the journal: path, run id, cutover id, source digest


def _record_seals(owner, run_id: str, journal: list[dict[str, str]]) -> None:
    from psycopg.types.json import Jsonb

    owner.execute("UPDATE sw_meta.migration_run SET seals = %s, phase = 7, updated_at = clock_timestamp()"
                  " WHERE run_id = %s", (Jsonb(journal), run_id))


def _finish(owner, helper, live: core.Source, run: freezer.Conversion, done,
            confirm: Callable[[list[str]], bool] | None, activate: Callable[[Handover], None] | None) -> None:
    """After the import: check it, seal, and hand over. Without `activate` the run stays sealed and frozen, and abandon
    still gives the earlier installation back."""
    _verify(owner, run, done, confirm)
    run.set_phase("seal")
    journal = conversion_seals.seal(live, run)
    _record_seals(owner, run.run_id, journal)
    if activate is not None:
        activate(Handover(run, run.lock, owner, helper, tuple(journal)))


def resolve(report: Path, keep: str, rows: list[int] | None = None) -> list[tuple[str, str]]:
    """Record what to keep for the collisions of a saved report: those numbered in `rows`, or all of them. Answers the
    (table, key) recorded. The source is not touched; `resume` checks again."""
    try:
        saved = json.loads(Path(report).read_text(encoding="utf-8"))
        revision, findings = int(saved["revision"]), list(saved["findings"])
        chosen = [findings[n - 1] for n in rows if n > 0] if rows else [f for f in findings if f["kind"] == "collision"]
        if rows and (len(chosen) != len(rows) or any(f["kind"] != "collision" for f in chosen)):
            raise ValueError("only collisions can be resolved")
        pairs = [(f["table"], f["key"]) for f in chosen]
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise freezer.FreezeRefused("report", f"{report} is not a report that can be resolved: {exc}") from exc
    if not pairs:
        raise freezer.FreezeRefused("report", f"{report} lists no collision")
    with dm.transition_lock():
        run = _unfinished_run()
        with _connections() as (owner, _helper):
            for table, key in pairs:
                try:
                    conversion_validate.resolve(owner, run.run_id, revision, table, key, keep)
                except conversion_validate.ChoiceRefused as exc:
                    raise freezer.FreezeRefused("choice", f"{table} {key}: {exc}") from exc
    return pairs


def start(live: core.Source | None = None, *, accept: Callable[[conversion_preflight.Report], bool],
          activate: Callable[[Handover], None] | None = None,
          confirm: Callable[[list[str]], bool] | None = None, **conversion) -> conversion_import.Imported:
    """A new conversion: preflight, then freeze, snapshot, import, validation and seals, then `activate`. Without it
    the record stays MIGRATING and abandon returns the installation. `accept` is shown the preflight's
    report before anything stops, and may decline."""
    live = live or core.Source.installed()
    if dm.read_mode().mode == dm.ENTERPRISE_PG:    # asked before the preflight, which would advise --abandon
        raise freezer.FreezeRefused("finished", "the move to PostgreSQL is finished: the Hub is already on it")
    report = conversion_preflight.check(live)
    if report.refusals:
        refused = freezer.FreezeRefused("preflight", " ".join(f"{r.message} {r.action}" for r in report.refusals))
        refused.says_next = any(r.code == "leftovers" for r in report.refusals)    # --resume cannot pass those rows
        raise refused
    if not accept(report):
        raise freezer.FreezeRefused("declined", "nothing was changed")
    # the backup's time is read here, by root: the Hub's account reads it from the status
    with _connections() as (owner, helper), \
            freezer.conversion(live, backup_at=report.backup_at, **conversion) as run:
        run.accepted = tuple(_line_digest(line) for line in report.listed)
        run.set_phase(run.phase)
        done = conversion_import.import_frozen(owner, helper, run)
        _finish(owner, helper, live, run, done, confirm, activate)
        return done


def _start_own_database() -> None:
    """The Hub's own database does not start at boot while Enterprise is off, so a resume starts it. A server elsewhere
    is left alone; a start that fails is said by the connection that follows."""
    from . import cluster

    try:
        db_cfg = cluster.read_database_config()
        if db_cfg is None or db_cfg.get("mode") != "local":
            return
        info = cluster.cluster_info()
        if info is not None and not info.running:
            cluster.start_cluster(major=info.major)
    except (cluster.ClusterError, subprocess.CalledProcessError, OSError, ValueError) as exc:
        log.warning("the Hub's own database was not started: %s", exc)


def _unfinished_run() -> freezer.Conversion:
    run = freezer.load_run()
    if run is None:
        raise freezer.FreezeRefused("none", "no conversion is unfinished")
    return run


def resume(live: core.Source | None = None, *, probe=None, dump: Callable | None = None,
           activate: Callable[[Handover], None] | None = None,
           confirm: Callable[[list[str]], bool] | None = None, **freezing) -> conversion_import.Imported:
    """Go on with the unfinished run. Without a complete snapshot it is taken again; with one, the sources must be as
    they were. `freezing` goes to `conversion_freeze.freeze`."""
    live = live or core.Source.installed()
    with dm.transition_lock() as lock, datastore_status.running():
        _start_own_database()
        if activate is not None and _cutover(probe) == dm.DB_ROW:     # activated: only the record is left to write
            from . import activation

            with _connections() as (owner, _helper):
                unfinished = freezer.load_run()
                pruned = [] if unfinished is None else conversion_import.journalled_pruned(owner, unfinished.run_id)
                activation.publish(owner, unfinished)
            return conversion_import.Imported(pruned=pruned)
        run = _unfinished_run()
        state = dm.read_mode()
        if state.mode == run.earlier:
            raise freezer.FreezeRefused("restored", "the installation has run again since the conversion stopped: "
                                        "abandon this run, then start a new one")
        _require_before_cutover(probe)
        with _connections() as (owner, helper):
            found = conversion_import.current_run(owner)
            if found is not None and conversion_import.DROPPING in found.domains:
                raise freezer.FreezeRefused("dropping", "an abandon of this run has begun, so it cannot go on: "
                                            "`sudo spoolwarden datastore migrate --abandon`")
            frozen = freezer.freeze(lock, live, resumed=run, **freezing)
            try:
                folder = run.source.state.parent
                if not run.hashes_complete:
                    shutil.rmtree(folder, ignore_errors=True)       # a part of an earlier attempt
                    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    run.set_phase("snapshot")                       # the copying starts
                    freezer.snapshot(frozen, live, folder, dump=dump)
                    run.hashes_complete = True
                    run.set_phase("snapshot")
                else:
                    try:
                        moved = freezer.changed(folder, live)
                    except safe_fs.Refused as exc:
                        raise freezer.FreezeRefused("link", str(exc)) from exc
                    except (OSError, ET.ParseError) as exc:
                        raise freezer.FreezeRefused("snapshot_gone", f"the snapshot in {folder} cannot be read "
                                                    f"({type(exc).__name__}): abandon this run") from exc
                    if moved:
                        refusal = freezer.FreezeRefused("changed", "these changed after the snapshot, abandon this run "
                                                        "(`sudo spoolwarden datastore migrate --abandon`), then start "
                                                        "again: " + ", ".join(moved))
                        refusal.says_next = True    # its own next command: a resume is not offered beside it
                        raise refusal
                done = conversion_import.import_frozen(owner, helper, run)
                run.lock = lock
                _finish(owner, helper, live, run, done, confirm, activate)
                return done
            finally:
                frozen.release()


# ---------------------------------------------------------------- abandon

def _live_path(live: core.Source, name: str) -> Path:
    """Where a name of the snapshot lies in the installation."""
    top, _, rest = name.partition("/")
    if top.startswith(import_rows._STAGE):
        return live.inventory.parent / name
    return getattr(live, top) / rest


def _private_copy(live: core.Source, path: Path, target: Path, stage: conversion_replay.Stage) -> None:
    with files.source(live, path) as (handle, info):
        stage.admit(info, path)
        with open(target, "xb") as copy:
            shutil.copyfileobj(handle, copy)


def _readable(path: Path, database: bool, stage: conversion_replay.Stage | None = None) -> bool:
    """Whether the program could read this file: a database that passes its check, an XML or JSON file that parses, and
    for any other file not the run of zero bytes a lost write leaves. A file that could not be looked at (no right, a
    full disk, an I/O error) is neither: that raises. With `stage`, its child opens the database. Without one, a
    process that is root replays nothing (D574): it judges the file by itself, as the snapshot holds it."""
    try:
        if database:
            # immutable=1 ignores the sidecars, so only for a file without them. An unfinished journal is rolled back,
            # which needs write access: only a private copy ever has one beside it.
            if stage is None and safe_fs.really_root():
                mode = "mode=ro&immutable=1"
            elif path.with_name(f"{path.name}-journal").exists():
                mode = "mode=rw"
            else:
                mode = "mode=ro" if path.with_name(f"{path.name}-wal").exists() else "mode=ro&immutable=1"
            if stage is not None:
                return stage.check(path, mode)
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?{mode}", uri=True)) as db:
                return db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        data = path.read_bytes()
        if path.suffix == ".xml":
            ET.fromstring(data)
        elif path.suffix == ".json":
            json.loads(data)
        else:
            return not data or data.count(0) != len(data)
        return True
    except sqlite3.DatabaseError as exc:
        # SQLITE_ERROR is about the content; a full disk, an I/O error or no memory says nothing about it
        code = getattr(exc, "sqlite_errorcode", None)
        if isinstance(exc, sqlite3.OperationalError) and (code is None or code & 0xff != _SQLITE_ERROR):
            raise
        return False
    except (ValueError, ET.ParseError, LookupError, RecursionError):    # an unknown encoding, nesting too deep
        return False


def _why(exc: Exception) -> str:
    """The reason a file was not checked, without anything of its content."""
    if isinstance(exc, OSError):
        return " ".join(filter(None, (exc.strerror or type(exc).__name__, exc.filename and f"({exc.filename})")))
    return type(exc).__name__


def _refused_path(live: core.Source, folder: Path, exc: Exception, checked: Path | None = None) -> str | None:
    """The source `exc` refused, by its full path, and `checked` when it names no file; None when none is known. A file
    in the run's folder or elsewhere (a copy, a working file) and a bare name are not one."""
    name = getattr(exc, "filename", None)
    if isinstance(name, os.PathLike):
        name = os.fspath(name)
    if not isinstance(name, str):       # nothing, bytes, or the number of a descriptor: the error names no file
        return None if checked is None else str(checked)
    ours = os.path.isabs(name) and not safe_fs.below(name, folder.parent) \
        and any(safe_fs.below(name, root) for root in files._roots(live))
    return name if ours else None


def _source_readable(folder: Path, live: core.Source, path: Path, database: bool) -> bool:
    """_readable of a source, on a private copy. A copy that cannot be made (a full disk) says nothing about the source
    and raises: a sound, newer file must not be taken for damaged. With sidecars the copy is opened by the rights of the
    source folder's owner only (conversion_replay), else it lies in the run's folder."""
    sidecars = []       # (path, name) of what SQLite would replay
    if database:
        for suffix in freezer._SIDECARS:
            sidecar = path.with_name(f"{path.name}{suffix}")
            info = files.stat_of(live, sidecar)
            if info is None:
                continue
            if not stat.S_ISREG(info.st_mode):      # judging the file without it could answer wrongly
                raise safe_fs.Refused(1, f"{sidecar} is not a regular file. Move it away and keep it, then run the "
                                      "command again",
                                      str(sidecar))
            sidecars.append(sidecar)
    with conversion_replay.stage(live, path, [s.name for s in sidecars], folder) as own:
        target = own.path / path.name
        _private_copy(live, path, target, own)
        for sidecar in sidecars:
            _private_copy(live, sidecar, own.path / sidecar.name, own)
        return _readable(target, database) if own.who is None else _readable(target, database, own)


def _lost(folder: Path, names: list[str], live: core.Source, unchecked: list[str],
          refused: list[str | None] | None = None) -> list[str]:
    """Of the changed sources, those abandon puts back: gone, or damaged while the copy is not. Any other is newer than
    its copy, and the newer file wins. One that could not be checked is left as it is and added to `unchecked`, with the
    refused path beside it in `refused`."""
    entries = {e.get("name"): e for e in ET.parse(folder / freezer.MANIFEST).getroot().findall("entry")}
    lost = []
    for name in names:
        entry = entries.get(name)
        if entry is None or entry.get("kind") == "other":
            continue
        path, database = Path(entry.get("source")), entry.get("kind") == "database"
        copy = None     # set once the check is at the snapshot's copy: an error is then about that one
        try:
            info = files.stat_of(live, path)
            if info is None or (entry.get("kind") != "link" and stat.S_ISLNK(info.st_mode)):
                lost.append(name)
            elif entry.get("kind") in ("file", "database") and stat.S_ISREG(info.st_mode):
                if not info.st_size and (folder / name).stat().st_size:     # emptied in a frozen Hub
                    lost.append(name)
                elif not _source_readable(folder, live, path, database):
                    copy = folder / name
                    if _readable(copy, database):
                        lost.append(name)
        except safe_fs.Refused:
            raise               # a link: refused by name, nothing is restored through it
        except Exception as exc:  # noqa: BLE001 - whatever kept the check from ending, the source stays
            if copy is None:
                unchecked.append(f"{path}: {_why(exc)}")
            else:
                why = (exc.strerror if isinstance(exc, OSError) else None) or type(exc).__name__
                unchecked.append(f"{path}: the snapshot's copy {copy} could not be read ({why})")
            if refused is not None:     # without the copy there is none to promise, so no file is named to move away
                refused.append(_refused_path(live, folder, exc, path) if copy is None else None)
    return lost


def _unlike(folder: Path, live: core.Source) -> list[str]:
    """Every source that is not identical to the snapshot: content, what is there, owner and mode. Only when this is
    empty may abandon delete the copies by itself."""
    names = set(freezer.changed(folder, live))
    for entry in ET.parse(folder / freezer.MANIFEST).getroot().findall("entry"):
        if entry.get("mode") is None or entry.get("kind") == "link":
            continue
        info = files.stat_of(live, Path(entry.get("source")))
        if info is None:
            continue        # already listed as gone
        if (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid) != (
                stat.S_IMODE(int(entry.get("mode"))), int(entry.get("uid")), int(entry.get("gid"))):
            names.add(entry.get("name"))
    return sorted(names)


def _source_folders_written(folder: Path, live: core.Source) -> list[Path]:
    """Every folder of the sources a run writes in: the source folders, and the folders of what the snapshot lists."""
    places = list(freezer.source_folders(live))
    try:
        places += [Path(e.get("source")).parent
                   for e in ET.parse(folder / freezer.MANIFEST).getroot().findall("entry")]
    except (OSError, ET.ParseError):        # no snapshot, or not a whole one: the walk below has to do
        pass
    return places


def _drop_pending(folder: Path, live: core.Source) -> list[str]:
    """Remove the pending copies a stopped checkpoint or restore left beside a source; a checkpoint is stopped before
    there is a manifest, so the sources are walked. Only what a run writes is removed: a plain file under the pending
    name of a file that is there, or that the snapshot lists. Answers what could not be removed."""
    failed: list[str] = []
    places = _source_folders_written(folder, live)
    try:
        places += [path.parent for _name, path, _info in freezer._walk(live)]
    except OSError as exc:
        failed.append(_why(exc))
    try:
        listed = [Path(e.get("source")) for e in ET.parse(folder / freezer.MANIFEST).getroot().findall("entry")]
    except (OSError, ET.ParseError):        # no snapshot yet: only a checkpoint has written, beside a file that is there
        listed = []
    for place in dict.fromkeys(places):
        try:
            if not os.path.isdir(place):
                continue
            present = os.listdir(place)
            written = {files.pending_name(n) for n in present if not n.endswith(files.PENDING_SUFFIX)}
            written |= {files.pending_name(path.name) for path in listed if path.parent == place}
            names = [n for n in present if n in written and stat.S_ISREG(os.lstat(os.path.join(place, n)).st_mode)]
            if names:
                with files.folder(live, place) as dfd:
                    for name in names:
                        safe_fs.unlink_at(dfd, name)
        except OSError as exc:
            failed.append(f"{place}: {_why(exc)}")
    return failed


def _set_aside(live: core.Source, path: Path, target: Path) -> None:
    """Move what stands at `path` into the root-only folder: copied, then removed by its name in the opened folder."""
    with files.folder(live, path.parent) as dfd:
        if files.look(dfd, path.name, path) is None:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with files.read(dfd, path.name, path) as source, open(target, "xb") as copy:
                shutil.copyfileobj(source, copy)
                copy.flush()
                os.fsync(copy.fileno())
            safe_fs.unlink_at(dfd, path.name)
        except OSError as exc:
            if exc.filename == path.name:       # an error through the open folder names only the last part
                exc.filename = str(path)
            raise


def _restored_line(folder: Path) -> str:
    """What this and earlier abandons of the run put back, as a sentence; "" for nothing."""
    try:
        names = (folder / RESTORED).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    return f"Restored from the snapshot, missing or damaged: {', '.join(sorted(set(names)))}."


def _held(folder: Path) -> set[str]:
    """The sources abandon can put back from the snapshot. A database's log or journal is never one, nor is a file that
    came after the snapshot."""
    try:
        entries = ET.parse(folder / freezer.MANIFEST).getroot().findall("entry")
    except (OSError, ET.ParseError):
        return set()
    return {str(Path(e.get("source"))) for e in entries if e.get("kind") != "other"}


def _way_on(folder: Path, frozen: bool, refused: list[str | None]) -> str:
    """How an abandon that was refused over a source goes on. `refused` are the paths of those sources, None where the
    file is not known: then none is named. Only a frozen Hub gets the snapshot's copy put back, and only for a source
    the snapshot holds, so each named file is promised a copy by itself."""
    again = "then `sudo spoolwarden datastore migrate --abandon` again."
    if not frozen:
        return ("The Hub has run since, so what is there now is newer than the snapshot and is left alone: nothing needs "
                f"to be moved. The snapshot in {folder} is kept and the run is not abandoned: correct the cause, {again}")
    said = [f"The snapshot in {folder} is kept and the run is not abandoned: correct the cause, {again}"]
    held = _held(folder)
    for path in dict.fromkeys(filter(None, refused)):
        if path in held:
            other = f"move {path} away first: --abandon then puts the snapshot's copy in its place."
        elif any(safe_fs.below(source, path) for source in held):    # a source folder: it has no entry of its own
            other = (f"put a real folder at {path}, with the owner and mode it had (first move away and keep what stands "
                     "there): the snapshot holds its content, and --abandon then puts back what is missing from it.")
        else:
            other = (f"move {path} away and keep it: the snapshot holds no copy of it, so none is put back, and changes "
                     "written only there stay in the moved file.")
        said.append(f"If the cause cannot be corrected, {other}")
    return " ".join(said)


def _note_restored(folder: Path, name: str) -> None:
    with open(folder / RESTORED, "a", encoding="utf-8") as noted:
        noted.write(name + "\n")
        noted.flush()
        os.fsync(noted.fileno())


def _restore(folder: Path, live: core.Source, names: list[str]) -> Path:
    """Put each of these sources back from its copy, after proving every copy. What is there now is moved, not removed,
    into a folder beside the snapshot, which is answered. A planted link is refused."""
    entries = {e.get("name"): e for e in ET.parse(folder / freezer.MANIFEST).getroot().findall("entry")}
    for name in names:
        entry = entries.get(name)
        if entry is None or entry.get("copy_sha256") is None:
            continue
        try:
            found = freezer._sha(folder / name)
        except OSError as exc:
            exc.filename = str(folder / name)       # a read names no file
            raise
        if found != entry.get("copy_sha256"):
            raise freezer.FreezeRefused("copy", f"the copy of {name} is not the one taken: nothing was restored")
    evidence = folder.with_name(f"{folder.name}-changed-{uuid.uuid4().hex[:8]}")
    evidence.mkdir(mode=0o700)
    for name in sorted(names):                                  # a folder before its content
        entry = entries[name]
        path, kind = Path(entry.get("source")), entry.get("kind")
        owner = (int(entry.get("uid")), int(entry.get("gid")))
        with files.folder(live, path.parent) as dfd:
            if kind == "folder":
                safe_fs.mkdir_at(dfd, path.name)
                with files.folder(live, path) as made:
                    fd = safe_fs.reopen_dir(made, path)
                    try:
                        os.fchmod(fd, int(entry.get("mode")))
                        os.fchown(fd, *owner)
                    finally:
                        os.close(fd)
                _note_restored(folder, name)
                continue
            aside = [path.name]
            if kind == "database":                              # a log left beside it belongs to the changed file
                aside += [path.name + suffix for suffix in freezer._SIDECARS]
            for old in aside:
                _set_aside(live, path.with_name(old), evidence / Path(name).with_name(old))
            if kind == "link":
                os.symlink(entry.get("target"), path.name, dir_fd=dfd)
                os.chown(path.name, *owner, dir_fd=dfd, follow_symlinks=False)
            else:
                with open(folder / name, "rb") as copy:
                    files.write(dfd, path.name, copy, path, mode=int(entry.get("mode")), owner=owner,
                                mtime_ns=int(entry.get("mtime_ns")))
        _note_restored(folder, name)        # a later refusal must still be able to say what was put back
    if not any(evidence.iterdir()):
        evidence.rmdir()
    return evidence


def abandon(live: core.Source | None = None, *, probe=None,
            run: Callable[[list[str]], None] = freezer._systemctl,
            is_active: Callable[[str], bool] = freezer._is_active) -> list[str]:
    """Give the installation back as it was before the run, and remove the run with its copies of the sources. Answers
    what the owner should be told. Refused, with nothing changed, when the database cannot be checked."""
    live = live or core.Source.installed()
    told: list[str] = []
    with dm.transition_lock() as lock, datastore_status.running():
        if freezer.load_run() is None:
            datastore_status.settle(abandon=True)
        conversion = _unfinished_run()
        folder = conversion.source.state.parent
        state = dm.read_mode()
        _require_before_cutover(probe)
        with _connections() as (owner, helper):
            frozen = state.mode != conversion.earlier      # else the boot check gave it back and it may have run since
            if frozen:
                if state.mode not in (dm.MIGRATING, dm.RECOVERY_REQUIRED) or (
                        state.mode == dm.RECOVERY_REQUIRED and state.reason != "migration_interrupted"):
                    raise freezer.FreezeRefused("mode", f"the record says {state.mode}: "
                                                "see `sudo spoolwarden datastore verify`")
                still = dm.stop_units(dm.freeze_units(), run, is_active)
                if still:
                    raise freezer.FreezeRefused("unit", "still running after the stop: " + ", ".join(still))
            datastore_status.publish("abandoning", run=conversion.run_id, record=getattr(conversion, "record", None))
            conversion_import.drop(owner, helper, conversion.run_id)
            written = [folder.parent, *_source_folders_written(folder, live)]    # listed before the copies go
            # the pending copies of this run: root's own, whether or not the Hub has run since
            if stuck := _drop_pending(folder, live):
                told.append(f"Half-written copies ({files.PENDING_SUFFIX}) may be left: {'; '.join(stuck)}.")
            conversion_replay.sweep()       # a replay that was killed left its copy outside the run's folder
            identical = True            # else the snapshot stays: it may hold the only good copy
            unchecked: list[str] = []   # sources that could not be checked: the run is then not abandoned
            refused: list[str | None] = []      # the path of each of them, None where none is known
            if conversion.hashes_complete:
                try:
                    if frozen:          # else the Hub has run: it may have used up what is missing
                        lost = _lost(folder, freezer.changed(folder, live), live, unchecked, refused)
                        if lost:
                            _restore(folder, live, lost)
                    unlike = _unlike(folder, live)
                    if unlike:
                        identical = False
                        told.append(("Left as they are" if frozen else "The Hub has run since, so no source was touched")
                                    + f"; these differ from the snapshot, which is kept: {', '.join(unlike)}.")
                except safe_fs.Refused as exc:
                    units = ("These services are still stopped, and stay so until the abandon or a resume ends: "
                             f"{', '.join(dm.freeze_units())}." if frozen else "This abandon stopped no service.")
                    named = [_refused_path(live, folder, exc)]
                    refusal = freezer.FreezeRefused("link", " ".join(filter(None, (
                        f"{str(exc).rstrip('.')}.", _restored_line(folder), units,
                        _way_on(folder, frozen, named)))))
                    refusal.says_next = True    # its own next command: a resume is not offered beside it
                    raise refusal from exc
                except freezer.FreezeRefused:
                    raise
                except Exception as exc:  # noqa: BLE001 - whatever it was, no source is replaced for it
                    identical = False
                    if isinstance(exc, ET.ParseError) or not os.path.lexists(folder / freezer.MANIFEST):
                        # there is no snapshot to check against, now or on a later try
                        told.append(f"The sources could not be compared with the snapshot ({type(exc).__name__}): "
                                    "nothing further was restored, they are as they are now.")
                    else:
                        unchecked.append(f"the sources: {_why(exc)}")
                        refused.append(_refused_path(live, folder, exc))
            if unchecked:
                raise freezer.FreezeRefused("not_checked", " ".join(filter(None, (
                    _restored_line(folder), f"Not checked, so left as it is: {'; '.join(unchecked)}.",
                    _way_on(folder, frozen, refused)))))
            if restored := _restored_line(folder):
                told.append(restored)
            safe_fs.flush_filesystems(written)     # what was restored or moved is on the disk before the record and the copies go
        conversion_seals.remove(conversion.cutover_id, live)
        from . import activation_archive

        activation_archive.forget(conversion.cutover_id)     # made before a commit that did not happen
        shutil.rmtree(import_look.leftover(folder), ignore_errors=True)    # a killed look's copy: never the only one
        if frozen:
            dm.leave_migrating(lock, abandoned=conversion.earlier)
        if identical:
            shutil.rmtree(folder, ignore_errors=True)
        # every folder a run left, those of an interrupted abandon too
        kept = [p for p in sorted(folder.parent.glob("*-changed-*")) if p.is_dir() and any(p.iterdir())]
        if folder.exists():
            kept.append(folder)
        if kept:
            told.append("Kept, and they may hold secrets (passwords, keys, tokens): " + ", ".join(map(str, kept))
                        + ". When you no longer need them: sudo rm -rf -- " + " ".join(map(str, kept)))
        failed = freezer.Frozen(lock, conversion.active, run=run, is_active=is_active).start()
        # before the run file goes: afterwards nothing would be left to write it
        datastore_status.publish("abandoned", run=conversion.run_id, record=getattr(conversion, "record", None))
        freezer.run_file().unlink(missing_ok=True)      # last: a kill before it leaves the units to start again
        safe_fs.flush_filesystems([*written, freezer.run_file().parent])   # the seals' and copies' removal, before it says done
        if failed:
            told.append(f"These units did not start, start them by hand: {', '.join(failed)}.")
    told.append("The conversion was abandoned.")
    return told
