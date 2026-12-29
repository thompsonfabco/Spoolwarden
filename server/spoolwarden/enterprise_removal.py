"""The durable state of `spoolwarden enterprise remove`: its journal, putting a removal back, and finishing or
undoing at boot one that stopped halfway (T07-9, D565, D635).

The journal is written beside the datastore-mode record before anything is stopped or moved, and records what was
found, so that either the command or `check-start` can put it back. A second copy lies in the backup folder; a
damaged journal is read from it. Right before HOME is written the journal is noted `final`. Before that note a start
only goes back; from it on only forward: HOME, the audit event, then the journal's end."""
from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable, Iterable
import uuid

from . import audit_read, backup, backup_io as bio, config, datastore_mode, events, modules, output, safe_fs

BACKUP_NAME_PREFIX = "database-removed-"    # prefix of the moved database.xml inside backups_dir
MAX_CONFIG_BYTES = 64 * 1024                # upper bound when reading database.xml
MAX_JOURNAL_BYTES = 64 * 1024               # a larger file is not a removal journal
_ROOT_TAG = "enterprise-remove"             # the journal's XML root element
_RERUN = "sudo spoolwarden datastore check-start"    # the command that looks at an unfinished removal again
CLUSTER_STAGE = "cluster_start"             # journal stage: only the cluster was (about to be) started
EVENT_KIND = "enterprise.removed"           # the audit event of a completed removal
FINAL = "final"                             # journal stage: the removal can no longer be taken back
_STAGES = (CLUSTER_STAGE, "prepared", "moved", FINAL)    # "moved": only a journal without an id, from before D635
_SECOND_PREFIX = "enterprise-remove-journal-"    # the second copy's name in backups_dir, before the removal's id
_UNREADABLE = "unreadable-record-"          # the event's key when no copy of a journal can be used
_NUMBERS = ("prior_generation", "db_xml_uid", "db_xml_gid", "cluster_major")    # journal values that are numbers
_NUMBER = re.compile(r"[0-9]{1,18}")        # a journal number that int() takes
_MODE_WORD = re.compile(r"[0-7]{1,4}")      # database.xml's permission bits in the journal
_MONTH_FILE = re.compile(r"\d{4}-\d{2}\.xml")    # a month file of the event store


def write(path: Path, data: dict[str, str]) -> Path:
    """Atomically persist the removal journal in both places. The one beside the mode record is written last, so its
    rename is what commits a new stage."""
    root = bio.Element(_ROOT_TAG, version="1")
    for key, value in sorted(data.items()):
        child = bio.SubElement(root, key)
        child.text = str(value)
    bio.indent(root)
    payload = bio.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    if data.get("id"):
        second = backup.backups_dir() / f"{_SECOND_PREFIX}{data['id']}.xml"
        second.parent.mkdir(parents=True, exist_ok=True)
        for other in _seconds():    # left behind by an earlier removal: the id says whose a copy is
            if other != second:
                other.unlink(missing_ok=True)
        _write_file(second, payload)
    datastore_mode.ensure_folder(path.parent)
    _write_file(path, payload)
    return path


def _write_file(path: Path, payload: bytes) -> None:
    """`payload` at `path` (mode 0600), with file and folder fsync."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _sync_folder(path.parent)


def read(path: Path) -> dict[str, str]:
    """The journal's values. OSError or ValueError when it cannot be read as one."""
    data = bio.read_bytes(path, MAX_JOURNAL_BYTES + 1)
    if len(data) > MAX_JOURNAL_BYTES:
        raise ValueError("the removal journal is unexpectedly large")
    try:
        root = bio.parse_xml(data)
    except Exception as exc:  # noqa: BLE001 - any parser error means this is not a journal
        raise ValueError(f"not a removal journal ({type(exc).__name__})") from None
    if root.tag != _ROOT_TAG:
        raise ValueError("not a removal journal")
    return {child.tag: child.text or "" for child in root}


def clear(path: Path) -> str:
    """Remove a finished journal, the second copy first: while that one cannot be removed, both stay. A journal that
    cannot be used goes first: while it stays, the second copy is the record. "" or which file could not be removed
    and why."""
    copy = path    # the file at work
    try:
        own = not _fault(read(path))
    except (OSError, ValueError):
        own = False
    try:
        for copy in (*_seconds(), path) if own else (path, *_seconds()):
            copy.unlink(missing_ok=True)
            _sync_folder(copy.parent)
    except OSError as exc:
        return f"{exc.filename or copy}: {exc.strerror or exc}"
    return ""


class _Done(str):
    """A note after which the removal asks nothing more of anyone's next command: only its files are still there."""


def _files(journal: Path) -> str:
    """Every journal file there is, for a text that tells the owner to delete them."""
    found = [journal]
    with contextlib.suppress(OSError):
        found += _seconds()
    return " and ".join(map(str, found))


def stays(journal: Path, why: str) -> str:
    """What is said of a journal that could not be removed."""
    return (f"the journal of that removal could not be removed ({why}). Fix that, then run `{_RERUN}`, which "
            f"removes it, or delete {_files(journal)} by hand")


def _closed(journal: Path, said: str, kept: str) -> str:
    """Removes the journal of a removal that is dealt with: `said` when it went, else `kept` and why it is there."""
    why = clear(journal)
    return _Done(f"{kept}; {stays(journal, why)}") if why else said


def sweep_leftovers(journal: Path) -> None:
    """The temporary files a run of this command left when it was stopped inside a write. Only under the transition
    lock."""
    backups = backup.backups_dir()
    for folder, pattern in ((journal.parent, f".{journal.name}.*.tmp"), (backups, f".{_SECOND_PREFIX}*.tmp"),
                            (backups, f"{BACKUP_NAME_PREFIX}*.tmp")):
        with contextlib.suppress(OSError):
            for left in folder.glob(pattern):
                left.unlink(missing_ok=True)


def _seconds() -> list[Path]:
    """The journal copies in the backup folder; one at most, unless a journal was removed by hand."""
    folder = backup.backups_dir()
    return [folder / n for n in _names(folder) if n.startswith(_SECOND_PREFIX) and n.endswith(".xml")]


def _fault(data: dict[str, str]) -> str:
    """Why these values cannot be acted on, "" when they can."""
    noted = data.get("stage") == FINAL and Path(data.get("dest_db_xml", "")).name.startswith(BACKUP_NAME_PREFIX)
    return "" if noted else _unusable(data)    # a final removal needs no other value


def load(journal: Path) -> tuple[dict[str, str], str]:
    """The values of the journal, or of its second copy when it is damaged; else ({}, why neither can be used)."""
    why = ""
    for index in (0, 1):
        try:
            if index:
                seconds = _seconds()
                if len(seconds) != 1:    # none, or nothing says which one is this removal's
                    break
                journal = seconds[0]
            data = read(journal)
        except (OSError, ValueError) as exc:
            fault = f"it cannot be read ({exc})"
        else:
            fault = _fault(data)
            if not fault:
                return data, ""
        why = why or fault
    return {}, why


def _sync_folder(folder: Path) -> None:
    if hasattr(safe_fs, "fsync_dir"):
        try:
            safe_fs.fsync_dir(folder)
        except OSError:
            pass


def _systemctl(cmd: list[str]):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)


def unit_state(run: Callable | None = None) -> tuple[list[str], list[str]]:
    """The Enterprise units that are (enabled, active) now."""
    enabled: list[str] = []
    active: list[str] = []
    module = modules.MODULES.get("enterprise")
    if module is None or (run is None and not shutil.which("systemctl")):
        return enabled, active
    runner = run or _systemctl
    for unit in module.units:
        if runner(["systemctl", "is-enabled", "--quiet", unit]).returncode == 0:
            enabled.append(unit)
        if runner(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
            active.append(unit)
    return enabled, active


def start_conf_mode(major: int) -> str:
    """The local cluster's start.conf word, or "" when it cannot be read."""
    from .enterprise.store import cluster

    try:
        return cluster._start_mode(cluster.start_conf_path(major).read_bytes())
    except OSError:
        return ""


def restore_services(data: dict[str, str]) -> list[str]:
    """Put the cluster and the units back as `data` says they were found; returns what could not be put back."""
    from .enterprise.store import cluster

    problems: list[str] = []
    if data.get("cluster_major"):
        try:
            major = int(data["cluster_major"])
            if data.get("start_conf") in ("auto", "manual"):
                cluster.set_start_conf(major, data["start_conf"])
            if data.get("cluster_was_running") == "true":
                cluster.start_cluster(major=major)
            else:
                try:
                    cluster.stop_cluster(major=major)
                except Exception:
                    if not _stopped_or_absent(major):    # not installed or not running: stopping it is done
                        raise
        except Exception as exc:  # noqa: BLE001 - reported, the rest is still put back
            problems.append(f"the PostgreSQL cluster ({type(exc).__name__}: {exc})")
    # `--no-block`: at boot these units wait for the unit that is running this
    for key, verb in (("units_enabled", ["enable"]), ("units_active", ["start", "--no-block"])):
        for unit in data.get(key, "").split():
            try:
                res = _systemctl(["systemctl", *verb, unit])
            except (OSError, subprocess.SubprocessError) as exc:
                problems.append(f"{unit} ({verb[0]}: {type(exc).__name__})")
                continue
            if res.returncode != 0:
                problems.append(f"{unit} ({verb[0]} failed)")
    return problems


def _stopped_or_absent(major: int) -> bool:
    """Whether the cluster is known to be not installed or not running (False when the list cannot be read)."""
    from .enterprise.store import cluster

    listed = cluster.list_clusters_checked()
    return listed is not None and not any(
        c["name"] == cluster.CLUSTER_NAME and c["major"] == major and str(c["status"]).startswith("online")
        for c in listed)


def delete_when(journal: Path, data: dict[str, str]) -> str:
    """For a journal that could not be acted on to the end: exactly when it may be deleted by hand."""
    wanted = []    # what has to be true first
    if data.get("stage") != CLUSTER_STAGE:
        wanted.append(f"database.xml is back at {data.get('source_db_xml')}")
    if data.get("cluster_major"):
        running = data.get("cluster_was_running") == "true"
        wanted.append("the PostgreSQL cluster is " + ("running again" if running else "stopped or removed"))
    units = data.get("units_active", "")
    if units:
        wanted.append(f"these units run again: {units}")
    others = _files(journal).removeprefix(f"{journal} and ")    # the second copy, when there is one
    too = "" if others == str(journal) else f" Delete its second copy with it: {others}."
    return f"The journal {journal} may be deleted only when {' and '.join(wanted) or 'Enterprise is as you want it'}.{too}"


def file_state(path: Path, sha256: str, limit: int = MAX_CONFIG_BYTES) -> str:
    """"ok" (a plain file with that digest), "absent", or "other"."""
    if not os.path.lexists(path):
        return "absent"
    if os.path.islink(path) or not path.is_file():
        return "other"
    try:
        data = bio.read_bytes(path, limit + 1)
    except OSError:
        return "other"
    return "ok" if len(data) <= limit and hashlib.sha256(data).hexdigest() == sha256 else "other"


def _restore_file(src: Path, dest: Path, data: dict[str, str]) -> None:
    """database.xml written again from its verified copy. The new file has its mode and owner before it gets the
    name, so a stop at any point leaves either no file or the right one."""
    mode = int(data.get("db_xml_mode") or "600", 8)
    payload = bio.read_bytes(dest, MAX_CONFIG_BYTES + 1)
    tmp = src.with_name(f".{src.name}.restore")
    tmp.unlink(missing_ok=True)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            if hasattr(os, "fchown") and os.geteuid() == 0 and data.get("db_xml_uid") and data.get("db_xml_gid"):
                os.fchown(fd, int(data["db_xml_uid"]), int(data["db_xml_gid"]))
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            with os.fdopen(fd, "wb", closefd=False) as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            os.close(fd)
        os.replace(tmp, src)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _sync_folder(src.parent)


def put_back(data: dict[str, str], *, services: bool = True) -> list[str]:
    """Restore the split configuration a removal started from: database.xml first, then (unless `services` is false)
    the cluster and the units. Returns what could not be put back. A file at database.xml's place is never
    overwritten."""
    src, dest = Path(data["source_db_xml"]), Path(data["dest_db_xml"])
    sha = data["db_xml_sha256"]
    if not os.path.lexists(src):
        if file_state(dest, sha) != "ok":
            return [f"{src} is gone and {dest} is not its verified copy; the services were left stopped"]
        try:
            _restore_file(src, dest, data)
        except OSError as exc:
            return [f"{src} could not be written ({exc.strerror or exc}); its copy is {dest}; "
                    "the services were left stopped"]
    if file_state(src, sha) == "ok" and file_state(dest, sha) == "ok":
        _drop_copy(dest)
    return restore_services(data) if services else []


def _drop_copy(dest: Path) -> None:
    try:
        bio.unlink(dest)
    except OSError:
        pass    # a second copy left behind loses nothing


def _unusable(data: dict[str, str]) -> str:
    """Why this journal cannot be acted on at all ("" when it can)."""
    from .enterprise.store import cluster

    if data.get("stage") not in _STAGES:
        return "the journal is incomplete"
    needed = ["prior_generation", "source_db_xml", "db_xml_sha256"]
    if data.get("stage") != CLUSTER_STAGE:
        needed += ["dest_db_xml", "backup_path", "backup_sha256"]
    if data.get("prior_mode") != datastore_mode.LEGACY_SPLIT or not all(data.get(k) for k in needed):
        return "the journal is incomplete"
    if any(data.get(k) and not _NUMBER.fullmatch(data[k]) for k in _NUMBERS):
        return "the journal is damaged (a number is not one)"
    if data.get("db_xml_mode") and not _MODE_WORD.fullmatch(data["db_xml_mode"]):
        return "the journal is damaged (the file mode is not one)"
    if Path(data["source_db_xml"]) != cluster.database_xml_path():
        return "it names another database configuration file"
    if data.get("stage") != CLUSTER_STAGE:
        dest = Path(data["dest_db_xml"])
        if dest.parent != backup.backups_dir() or not dest.name.startswith(BACKUP_NAME_PREFIX):
            return "it names a copy outside the backup folder"
    return ""


def _by_hand(journal: Path) -> str:
    return (f"nothing was changed. Check database.xml and its copy, put database.xml back if Enterprise is still "
            f"wanted, then delete {_files(journal)} and run `{_RERUN}`")


def resolve(record_path: Path, journal: Path) -> tuple[bool, str]:
    """`_resolve`, where nothing about the journal ends in a traceback or holds back the caller's other work: an
    error is answered with the journal's path."""
    try:
        return _resolve(record_path, journal)
    except Exception as exc:  # noqa: BLE001 - reported by path
        return False, (f"an Enterprise removal is unfinished and its journal {journal} could not be acted on "
                       f"({type(exc).__name__}: {exc}). Fix that, then run `{_RERUN}`. Keep the journal")


def complete(record_path: Path, journal: Path, data: dict[str, str],
             write_event: Callable[[str, dict], None] | None = None) -> str:
    """The one way forward once the journal says final: HOME (also over a damaged or missing record), the event, then
    the journal's end. "" or why the event is still open."""
    with datastore_mode._record_lock_at(record_path):
        datastore_mode.forget_cache()
        rec = datastore_mode.read_mode(record_path).record
        if rec is None or rec.mode != datastore_mode.HOME:
            datastore_mode.write_record(datastore_mode.transition(rec, datastore_mode.HOME), record_path)
    datastore_mode.forget_cache()
    failed = record_removed(Path(data.get("backup_path") or "").name, Path(data["dest_db_xml"]).name, write_event)
    if not failed:
        clear(journal)
    return failed


def _forward(record_path: Path, journal: Path, data: dict[str, str]) -> tuple[bool, str]:
    """`complete` at a start. Neither the settings nor the backup is looked at. With database.xml back the mode record
    is left at HOME: the file sets nothing up by itself."""
    from .enterprise.store import cluster

    failed = complete(record_path, journal, data)
    back = os.path.lexists(cluster.database_xml_path())
    again = (" (database.xml is there again, but Enterprise stays removed; to set it up again, turn Enterprise on and "
             "run `sudo spoolwarden modules apply`)") if back else ""
    if failed:
        return not back, open_record(journal, failed) + again
    why = clear(journal) if os.path.lexists(journal) else ""
    if why:
        note = f"Enterprise is removed and the record of it is stored, but {stays(journal, why)}{again}"
        try:
            enterprise_on = "enterprise" in modules.enabled(config.load())
        except (OSError, ValueError):
            enterprise_on = True
        if enterprise_on:    # every start writes HOME while the journal is there: nothing is set up again before
            return not back, f"{note}. Until then Enterprise is not set up again: a start would take it back"
        return not back, _Done(note)
    dest = Path(data["dest_db_xml"])
    kept = f"database.xml is kept at {dest}" if os.path.isfile(dest) else f"its copy {dest} is absent"
    return not back, f"the unfinished Enterprise removal was completed ({kept}){again}"


def _stopped() -> str:
    """Which Enterprise units and cluster are not running, and the commands that start them ("" when all run or it
    cannot be known)."""
    from .enterprise.store import cluster

    names, commands = [], []    # what is stopped, and what starts it
    with contextlib.suppress(Exception):
        info = cluster.cluster_info()
        if info is not None and not info.running:
            names.append("the PostgreSQL cluster")
            commands.append(f"`sudo pg_ctlcluster {info.major} {cluster.CLUSTER_NAME} start`")
    with contextlib.suppress(Exception):
        active = unit_state()[1]
        units = [u for u in modules.MODULES["enterprise"].units if u not in active]
        if units:
            names.append(f"the units {', '.join(units)}")
            commands.append(f"`sudo systemctl enable --now {' '.join(units)}`")
    if not names:
        return ""
    return (f" Not running, and left so: {' and '.join(names)}; if Enterprise is still wanted, start with "
            f"{' and '.join(commands)}.")


def _set_aside(journal: Path, why: str) -> tuple[bool, str]:
    """No copy of the journal can be used: one event says so, then the files are moved out of the way (never deleted),
    so that nothing stays refused. The record is left as it is."""
    try:
        content = bio.read_bytes(journal, MAX_JOURNAL_BYTES)
    except OSError:
        content = str(journal).encode()
    stamp = ""    # tells this file from an equal one of another removal
    with contextlib.suppress(OSError):
        found = os.lstat(journal)
        stamp = f"{found.st_ino}:{found.st_mtime_ns}"
    mark = hashlib.sha256(content + stamp.encode()).hexdigest()[:12]    # the same at a second try: one event
    files = [*_seconds(), journal]    # the journal last: while it is there, a stop is taken up again
    aside = [f.with_name(f"{f.name}.damaged-{mark}") for f in files]
    note = ("an Enterprise removal was found whose record cannot be read, and it may already be recorded; its files "
            f"are moved aside, not deleted, as {', '.join(map(str, aside))}")
    stopped = _stopped()
    # `key` stands where the moved file's name stands for a removal that is known
    failed = record_removed(f"{note}.{stopped}", f"{_UNREADABLE}{mark}")
    if failed:
        return False, (f"an Enterprise removal was found whose record cannot be read ({why}), and the event that says "
                       f"so is still open: {failed}. Fix that, then run `{_RERUN}` (the next start does it too). Keep "
                       f"the journal {_files(journal)}")
    for old, new in zip(files, aside):
        try:
            os.replace(old, new)
        except OSError as exc:
            return False, _Done(f"an Enterprise removal was found whose record cannot be read ({why}); the event says "
                                f"so, but {old} could not be moved aside ({exc.strerror or exc}). Fix that, then run "
                                f"`{_RERUN}`.{stopped}")
        _sync_folder(old.parent)
    copies = ", ".join(n for n in _names(backup.backups_dir()) if n.startswith(BACKUP_NAME_PREFIX)) or "none"
    return False, (f"{note}. ({why}.) This start changed no service and no setting; Enterprise follows the database "
                   f"mode record.{stopped} Removed copies of database.xml in {backup.backups_dir()}: {copies}")


def _resolve(record_path: Path, journal: Path) -> tuple[bool, str]:
    """An unfinished removal, seen under the transition lock. A final one only goes forward, one that is not only
    back. A journal that no longer fits what the owner chose since (Enterprise on again, another database mode) never
    stops the cluster and never changes start.conf. Returns (whether the datastore record may be written, one
    line)."""
    head = "an Enterprise removal is unfinished"
    sweep_leftovers(journal)
    data, why = load(journal)
    if why:
        return _set_aside(journal, why)
    datastore_mode.forget_cache()
    state = datastore_mode.read_mode(record_path)
    rec = state.record
    older = "id" not in data    # written before the journal said itself whether the removal is final (D635)
    if older and data["stage"] not in (CLUSTER_STAGE, FINAL):
        # judged by the record, as then; what is judged final is noted, and is final from here on
        if data.get("home_written") == "true" or (
                rec is not None and rec.mode == datastore_mode.HOME and rec.generation > int(data["prior_generation"])):
            data["stage"] = FINAL
            write(journal, data)
        elif rec is None:
            return False, (f"{head} and the database mode record ({state.mode}) cannot be read, so how far it got cannot "
                           f"be known. Repair that record, then run `{_RERUN}`. Keep the journal {journal}")
    if data["stage"] == FINAL:
        return _forward(record_path, journal, data)
    by_hand = _by_hand(journal)
    try:
        enterprise_on = "enterprise" in modules.enabled(config.load())
    except (OSError, ValueError) as exc:
        return False, f"{head} and the Hub settings cannot be read ({type(exc).__name__}); {by_hand}"
    prior = int(data["prior_generation"])
    if older:
        mode_fits = rec is not None and (rec.mode, rec.generation) in (
            (datastore_mode.HOME, prior + 1), (datastore_mode.LEGACY_SPLIT, prior))
    else:    # not final, so this removal wrote no HOME: a record that cannot be read does not matter
        mode_fits = rec is None or rec.mode in datastore_mode.FILE_MODES
    changed = ("Enterprise was turned on again since" if enterprise_on
               else "" if mode_fits else f"the database mode record ({state.mode}) has changed since")
    untouched = f"{head}, but {changed}: no service was touched"
    set_aside = f"{untouched} and its journal {journal} was removed"

    if data["stage"] == CLUSTER_STAGE:
        if changed:
            return True, _closed(journal, set_aside, untouched)
        problems = restore_services(data)
        if problems:
            return True, (f"{head}; not put back: {'; '.join(problems)}. Fix that, then run `{_RERUN}`. "
                          f"{delete_when(journal, data)}")
        return True, _closed(journal, "the unfinished Enterprise removal was undone: the cluster is as it was found",
                             "the cluster is as it was found")

    src, dest = Path(data["source_db_xml"]), Path(data["dest_db_xml"])
    at_src, at_dest = file_state(src, data["db_xml_sha256"]), file_state(dest, data["db_xml_sha256"])
    if changed and at_src == "ok":                                  # nothing is moved: the owner's choice stands
        if at_dest == "ok":
            _drop_copy(dest)
        return True, _closed(journal, set_aside, untouched)
    if not mode_fits:
        return False, f"{head} and {changed or 'the database mode record has changed since'}; {by_hand}"
    if "other" in (at_src, at_dest) or (at_src, at_dest) == ("absent", "absent"):
        return False, (f"{head} and its files disagree with the journal ({src}: {at_src}; {dest}: {at_dest}; "
                       f"backup {data['backup_path']}); {by_hand}")
    reason = "database.xml had not been moved"
    if at_src == "absent":
        reason = "it had not got far enough to be final"
        if older:    # as then: completed when the backup is good
            backup_path = Path(data["backup_path"])
            if not _backup_matches(backup_path, data["backup_sha256"]):
                reason = f"the backup {backup_path} is missing or changed"
            elif enterprise_on:
                reason = changed
            else:
                data["stage"] = FINAL
                write(journal, data)
                return _forward(record_path, journal, data)
    problems = put_back(data, services=not enterprise_on)
    if not problems:
        return True, _closed(journal, f"the unfinished Enterprise removal was undone: {reason}",
                             f"the Hub is as it was found ({reason})")
    return os.path.lexists(src), (f"{head}; {reason}, and it could not be fully put back: {'; '.join(problems)}. "
                                  f"Fix that, then run `{_RERUN}`. {delete_when(journal, data)}")


def settle() -> str:
    """For a command that changes the installation: an unfinished removal is settled first, under the transition
    lock. Returns "" to go on, else why the command must refuse and change nothing."""
    from . import demo

    if datastore_mode.windows() or demo.is_on():
        return ""
    record_path = datastore_mode.record_path()
    journal = record_path.parent / datastore_mode._REMOVE_JOURNAL_NAME
    if not os.path.lexists(journal):
        return ""
    try:
        lock = datastore_mode.take_transition_lock()
    except datastore_mode.TransitionBusy:
        return ("an Enterprise removal is unfinished and another run holds the transition lock, so this command did "
                "not run. Try again when it has ended")
    try:
        if not os.path.lexists(journal):
            return ""
        _may_write, note = resolve(record_path, journal)
    finally:
        if not lock.inherited:    # a lock handed down stays open: the caller's next step runs under it
            lock.release()
    if os.path.lexists(journal) and not isinstance(note, _Done):
        return note
    output.note(note)
    return ""


def _backup_matches(path: Path, sha256: str) -> bool:
    """The archive is still the one that was decrypted and verified."""
    if os.path.islink(path) or not path.is_file():
        return False
    try:
        return bio.sha256_file(path) == sha256
    except OSError:
        return False


def _ours(found: Iterable[dict], moved_name: str) -> bool:
    return any(e.get("kind") == EVENT_KIND and (e.get("data") or {}).get("moved_database_xml") == moved_name
               for e in found)


def _names(folder: Path) -> list[str]:
    """The folder's names, [] when there is no folder; OSError when it cannot be listed."""
    try:
        return sorted(os.listdir(folder))
    except FileNotFoundError:
        return []


def _in_state_files(moved_name: str) -> bool:
    """The state folder's event files, read here so that a read error is one (the store itself answers it with no
    events)."""
    from .events import schema

    root = config.paths().state / "events"
    for name in _names(root):
        if _MONTH_FILE.fullmatch(name) and _ours(schema._parse(schema._read_bytes(root / name)), moved_name):
            return True
    return False


def _in_audit_spool(moved_name: str) -> bool:
    paths = config.paths()
    for folder in (paths.etc / "enterprise" / "audit-spool", paths.state / "enterprise" / "audit-spool"):
        names = _names(folder)
        if not names:
            continue
        from .enterprise.store import audit_spool

        for name in names:
            if not audit_spool._SPOOL_FILE_RE.match(name.removesuffix(audit_spool.REFUSED_SUFFIX)):
                continue
            try:
                event = audit_spool._parse_spool_xml(audit_spool._read_file_bytes(folder / name))
            except (FileNotFoundError, SyntaxError, ValueError):    # drained meanwhile, or not an event
                continue
            if _ours([event], moved_name):
                return True
    return False


def _audited(store, moved_name: str) -> bool:
    """Every page of the store's removal events; a security event: read as the command line (root) reads it."""
    cursor = 0
    while True:
        page = store.read(cursor, 1000, [EVENT_KIND], audit=audit_read.token("cli"))
        if _ours(page["events"], moved_name):
            return True
        if page["next"] <= cursor:
            return False
        cursor = page["next"]


def _in_selected_store(moved_name: str) -> bool:
    store = events.store()
    return not isinstance(store, events.PgEventStore) and _audited(store, moved_name)


def _in_database(moved_name: str) -> bool:
    from .enterprise.store import cluster

    if not (os.path.lexists(cluster.database_xml_path())
            or datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG):
        return False    # no database is configured, so none can hold it
    return _audited(events.PgEventStore(), moved_name)


def _stored(moved_name: str) -> tuple[bool, str]:
    """Looks for the event of the removal that moved database.xml to `moved_name` wherever it can have been written.
    (True, "") found; (False, "") not there; (False, why) not known, since a place could not be read."""
    failures = []    # the places that could not be read
    places = [("the event files", _in_state_files), ("the audit spool", _in_audit_spool)]    # (name, look-up)
    # while the record says HOME nothing is written to a database, and one configured again cannot be read
    if datastore_mode.read_mode().mode != datastore_mode.HOME:
        places += [("the event store", _in_selected_store), ("the database", _in_database)]
    for place, look in places:
        try:
            if look(moved_name):
                return True, ""
        except Exception as exc:  # noqa: BLE001 - not known; reported by name
            # the unreadable record's event waits for no database: queued, it has a fixed id there (`_queue`)
            if not (look is _in_database and moved_name.startswith(_UNREADABLE)):
                failures.append(f"{place}: {type(exc).__name__}: {exc}")
    return False, "; ".join(failures)


def record_removed(backup_name: str, moved_name: str, write: Callable[[str, dict], None] | None = None) -> str:
    """Make sure the removal's event is stored, writing it at most once and only when it is known not to be. Returns
    "" when it is known to be stored (the journal may go), else why not."""
    if write is None:
        from .cli.enterprise_ops import _enterprise_audit as write
    found, unknown = _stored(moved_name)
    if found:
        return ""
    if unknown:
        return f"it is not known whether the event is stored already, so no second one is written: {unknown}"
    failed = ""    # why the writer refused
    mode = datastore_mode.HOME    # the mode the event names
    if moved_name.startswith(_UNREADABLE):    # nothing was changed for it: the mode that is
        mode = datastore_mode.read_mode().mode
    data = {"backup": backup_name, "moved_database_xml": moved_name, "mode": mode}    # the event's
    if moved_name.startswith(_UNREADABLE) and mode != datastore_mode.HOME:
        try:
            if isinstance(events.store(), events.PgEventStore):
                _queue(data)
                return ""
        except Exception as exc:  # noqa: BLE001 - reported; the journal stays
            return f"{type(exc).__name__}: {exc}"
    broken = False    # a real write error, as against a writer that cannot choose or reach a store
    try:
        write(EVENT_KIND, data)
    except (datastore_mode.DatastoreRefused, events.EventError) as exc:
        failed = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 - reported; the journal stays and the next look writes it
        failed, broken = f"{type(exc).__name__}: {exc}", True
    found, unknown = _stored(moved_name)
    if not found and not unknown and not broken:    # the writer refused, or returned without keeping it
        try:
            if _write_to_event_files(data):
                found, unknown = _stored(moved_name)
        except Exception as exc:  # noqa: BLE001 - reported like the writer's own
            failed = f"{type(exc).__name__}: {exc}"
    if found:
        return ""
    return failed or unknown or "the event store did not keep it; the log says why"


def _queue(data: dict[str, str]) -> None:
    """The unreadable record's event for a database: through root's audit spool under an id made from its key, so that
    it is stored once however often it is queued. Queued counts as stored; a database that answers takes it at once."""
    from .cli.enterprise_ops import _cli_enterprise_actor
    from .enterprise.store import audit_spool

    audit_spool.spool_event(
        kind=EVENT_KIND, severity="warn", subject={"type": "hub", "id": "enterprise", "name": "Enterprise"},
        actor=_cli_enterprise_actor(), data=data, source="root",
        spool_id=uuid.uuid5(uuid.NAMESPACE_URL, data["moved_database_xml"]))
    try:
        audit_spool.drain(source="root")
    except Exception as exc:  # noqa: BLE001 - it waits in the spool
        datastore_mode.log.warning("the event waits in the audit spool: %s", exc)


def _write_to_event_files(data: dict[str, str]) -> bool:
    """While the record says HOME the Hub's store is the event files. The usual writer does not reach them when
    Enterprise is turned on again (before its set-up, or with database.xml back), or when database.xml is back and the
    settings cannot be read; setting Enterprise up imports the files. False when the record does not say HOME."""
    from .cli.enterprise_ops import _cli_enterprise_actor

    if datastore_mode.read_mode().mode != datastore_mode.HOME:
        return False
    events.EventStore(config.paths().state / "events").write(
        EVENT_KIND, {"type": "hub", "id": "enterprise", "name": "Enterprise"}, _cli_enterprise_actor(), data)
    return True


def open_record(journal: Path, why: str) -> str:
    """What the owner is told when Enterprise is removed but its event is not known to be stored."""
    datastore_mode.log.error("the Enterprise removal's audit event is still open: %s", why)
    return (f"Enterprise is removed, but the record of it is still open: {why}. Fix that, then run `{_RERUN}` (the "
            f"next start does it too): it writes the record once. Keep the journal {journal}: it holds the record until "
            "it is written.")
