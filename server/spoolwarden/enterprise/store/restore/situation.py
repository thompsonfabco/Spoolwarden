"""What is true about an unfinished database restore, and which word may go on (D667). Both commands, the boot, the
blocks and the held words ask this one place. The restore's marks on the databases decide which database is which
(marks.py, D739), their rows confirm, and the journal and the mode record only add; where one of those two notes is lost
or damaged it is written again from the other."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
from dataclasses import dataclass, replace
from typing import Any


from .... import datastore_mode as dm
from ...auth import helper_client
from .. import conninfo
from . import files, marks, swap
from . import journal as restore_journal
from .journal import Journal, Refused
from .models import _psycopg

RESUME, ABANDON = "resume", "abandon"    # the two words
_LOADING = ("verified", "scratch-created", "loaded")    # phases in which a load is never continued
KEPT_PRIOR = "restore-prior-kept"        # beside the journal: the earlier files, when their list is lost
_NO_CUTOVER = "00000000-0000-0000-0000-000000000000"    # a rebuilt journal where no database holds a row yet
_QUESTION_LIMIT = "15s"    # how long one question to the server may take (finding 9)
_SET_LIMIT = "SELECT set_config('statement_timeout', %s, false)"    # that limit, for the session
UNKNOWN = "unknown"        # `database_trace`: the server could not be asked
_UNMARKED = ("no mark of a restore is on the databases: a restore that an earlier release began marked none, so this "
             "release does not go on with it")    # why a Hub without marks is held


@dataclass(frozen=True)
class Row:
    """The cutover row of one database."""

    cutover_id: str      # the installation
    generation: int      # the record generation the database holds
    epoch: int           # raised by every bind


@dataclass
class Look:
    """The facts, read now."""

    journal: Journal | None             # None: missing or damaged
    journal_damaged: bool               # a file is there and cannot be read
    state: dm.ModeState                 # the record
    live: str                           # database.xml's name
    names: set[str]                     # the databases there are
    rows: dict[str, Row | None]         # of the three names that exist and could be read
    marks: dict[str, marks.Mark]        # of the three names, those marked by a restore
    system: str                         # the cluster's identifier
    entries: list[dict[str, str]] | None    # the files' state
    entries_lost: bool                  # the restore folder is there and its state cannot be read


@dataclass
class Verdict:
    """What is true."""

    words: tuple[str, ...]              # the words that go on; () when the Hub is held or nothing is unfinished
    why: str = ""                       # why no word goes on
    journal: Journal | None = None      # sound, or rebuilt
    bound: bool = False                 # the live database's mark says it is bound
    none: bool = False                  # no restore is unfinished
    ended: bool = False                 # the restore had ended: only an unreadable note is left
    left: str = ""                      # a scratch database without a mark, left alone
    restore: str = ""                   # the id the marks name the restore by
    unit: str = ""                      # the stopped local cluster's unit, for a hold that only was not asked


def _names_of(live: str) -> tuple[str, str, str]:
    return live, f"{live}_restore", f"{live}_before_restore"


def row(connect, admin, name: str, *, open_closed: bool = True) -> Row | None:
    """The cutover row of `name`; a database that a stop left closed is opened for the look and closed again. Only a
    caller that holds the transition lock may open one."""
    _psycopg_mod, sql, _ts = _psycopg()
    there = admin.execute("SELECT datallowconn FROM pg_database WHERE datname = %s", (name,)).fetchone()
    if there is None:
        return None
    if not there[0]:
        if not open_closed:
            raise KeyError(name)
        swap.open_database(admin, name)
    try:
        with contextlib.closing(connect(name, True)) as conn:
            conn.execute(_SET_LIMIT, (_QUESTION_LIMIT,))
            if conn.execute("SELECT to_regclass('sw_meta.datastore_singleton')").fetchone()[0] is None:
                return None
            found = conn.execute("SELECT cutover_id, generation, epoch FROM sw_meta.datastore_singleton").fetchone()
            return None if found is None else Row(str(found[0]), found[1], found[2])
    finally:
        if not there[0]:
            admin.execute(sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false").format(sql.Identifier(name)))


def look(connect, *, open_closed: bool = True) -> Look:
    """Read every fact. A PostgreSQL error is the caller's: it is never read as "no database"."""
    try:
        journal, damaged = restore_journal.load(), False
    except Refused:
        journal, damaged = None, True
    dm.forget_cache()
    state = dm.read_mode()
    try:
        live = conninfo.load_config().dbname    # no restore writes database.xml
    except Exception:    # database.xml unreadable: the notes hold the name too
        live = (journal.live_db if journal else "") or (state.record.database_name if state.record else "")
        if not live:
            raise
    with contextlib.closing(connect("postgres", True)) as admin:
        admin.execute(_SET_LIMIT, (_QUESTION_LIMIT,))
        names = swap.database_names(admin)
        marked = {name: mark for name, mark in marks.read(admin).items() if name in _names_of(live)}
        rows: dict[str, Row | None] = {}
        for name in _names_of(live):
            if name in names:
                with contextlib.suppress(KeyError):     # closed, and this caller opens none
                    rows[name] = row(connect, admin, name, open_closed=open_closed)
        system = admin.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()").fetchone()[0]
    entries, lost = None, False
    try:
        entries = files._load()
    except Refused:
        lost = True
    seen = Look(journal, damaged, state, live, names, rows, marked, system, entries, lost)
    if journal and not _fits(seen):     # a note of another restore: as good as damaged
        seen.journal, seen.journal_damaged = None, True
    return seen


def _same(one: str, other: str) -> bool:
    return str(one).replace("-", "") == str(other).replace("-", "")


def _tag(seen: Look, name: str) -> str:
    """One database in a word: "-" not there, "U" unmarked, "K" kept, "S" scratch, "L" live, "B" live and bound."""
    if name not in seen.names:
        return "-"
    mark = seen.marks.get(name)
    if mark is None:
        return "U"
    if mark.role != marks.LIVE:
        return "K" if mark.role == marks.KEPT else "S"
    return "B" if mark.state in (marks.BOUND, marks.DONE) else "L"


def _open_marks(seen: Look) -> bool:
    """Whether the marks alone say that a restore is unfinished."""
    live, scratch, _kept = _names_of(seen.live)
    mark = seen.marks.get(live)
    return (_tag(seen, scratch) == "S" or (mark is not None and (mark.role, mark.state) != (marks.LIVE, marks.DONE))
            or (live not in seen.names and bool(seen.marks)))


def _fits(seen: Look) -> bool:
    """Whether the sound journal is this restore's: its names and id, the rows and how far it says the renames are."""
    journal = seen.journal
    live, scratch, kept = _names_of(seen.live)
    if journal.live_db != live:
        return False
    if seen.marks and journal.restore_id not in {mark.restore for mark in seen.marks.values()}:
        return False
    if _tag(seen, live) == "B":     # bound: nothing but going on is left, whatever else the note says
        return True
    old = kept if kept in seen.names else live
    if old in seen.rows:
        before = seen.rows[old]
        if before is None and journal.start_cutover_id:
            return False
        if before is not None and not (_same(before.cutover_id, journal.start_cutover_id)
                                       and before.epoch == journal.start_epoch):
            return False
    new = seen.rows.get(live if kept in seen.names else scratch)
    if new is not None and journal.archive_cutover_id != _NO_CUTOVER and not _same(new.cutover_id,
                                                                                  journal.archive_cutover_id):
        return False
    step = restore_journal.PHASES.index(journal.phase)
    first = restore_journal.PHASES.index("rename-live")
    if kept in seen.names:      # renamed, so the journal had begun to
        return step >= (first if live not in seen.names else first + 1)
    # an abandon that left no mark has put the old name back and not yet dropped the loaded database
    return step <= first or journal.abandoning or scratch in seen.names


def _by_boot(record: dm.Record | None) -> bool:
    """A record that a boot wrote over a restore: it is never read as the restore's own."""
    return record is not None and (record.reason == "cutover_row"
                                   or record.reason == dm.RESTORE_INTERRUPTED and not record.earlier_mode)


def _record_sound(seen: Look) -> bool:
    """A record that a restore's own steps wrote, or one from before them."""
    record = seen.state.record
    if record is None or _by_boot(record):
        return False
    live, scratch, kept = _names_of(seen.live)
    if record.database_name and record.database_name != live:
        return False
    rows = [found for found in (seen.rows.get(name) for name in (live, kept, scratch)) if found is not None]
    if record.cutover_id and rows and len(seen.rows) == len(seen.names & {live, scratch, kept}) and not any(
            _same(found.cutover_id, record.cutover_id)
            and record.epoch <= max(found.epoch, seen.journal.start_epoch if seen.journal else 0)
            for found in rows):
        return False    # a record of another installation or of another restore
    before = seen.rows.get(kept if kept in seen.names else live)
    started = seen.journal.start_cutover_id if seen.journal else (before.cutover_id if before else "")
    return not (record.reason == dm.RESTORE_INTERRUPTED and started and not record.system_identifier)


def _staged_whole(entries: list[dict[str, str]] | None) -> bool:
    """Whether every file the restore has to place is still staged as it was."""
    if entries is None:
        return False
    for number, entry in enumerate(entries):
        if entry["prior"] == "kept" or entry.get("placed") == "restored":
            continue
        staged = files._own_folder() / "staged" / str(number)
        if not staged.is_file() or hashlib.sha256(staged.read_bytes()).hexdigest() != entry["sha256"]:
            return False
    return True


def _rebuilt(seen: Look, bound: bool, restore: str) -> Journal:
    """The journal from the marks, the names, the rows, the record and the files' state."""
    live, scratch, kept = _names_of(seen.live)
    record = seen.state.record if _record_sound(seen) else None
    before = seen.rows.get(kept) if kept in seen.names else seen.rows.get(live)
    new_machine = (kept in seen.names and seen.rows.get(kept) is None) or (
        kept not in seen.names and (seen.rows.get(live) is None))
    restored = seen.rows.get(live if kept in seen.names else scratch) or seen.rows.get(scratch)
    if kept in seen.names and live not in seen.names:
        phase = "rename-scratch"
    elif kept in seen.names:
        placed = all(e["prior"] == "kept" or e.get("placed") == "restored" for e in seen.entries or [])
        phase = "rebound" if bound and placed else "swapped"
    else:
        phase = "loaded"
    entries = seen.entries or []
    return Journal(
        archive_sha256="",
        archive_cutover_id=restored.cutover_id if restored else before.cutover_id if before else _NO_CUTOVER,
        start_mode=((record.earlier_mode or record.mode) if record
                    else dm.LEGACY_SPLIT if new_machine else dm.ENTERPRISE_PG),
        start_cutover_id="" if new_machine or before is None else before.cutover_id,
        start_generation=record.generation if record else (before.generation if before and not new_machine else 1),
        live_db=live, scratch_db=scratch, kept_db=kept, phase=phase, done=False,
        start_epoch=0 if new_machine or before is None else before.epoch,
        host_files=any(files._is_pair(e) for e in entries), abandoning=any(e.get("placed") == "given" for e in entries),
        restore_id=restore)


def _named_facts(seen: Look) -> str:
    """Each of the three databases and its mark, for a held Hub."""
    said = []
    for name in _names_of(seen.live):
        mark = seen.marks.get(name)
        said.append(f"{name} is " + ("missing" if name not in seen.names else "there without a mark" if mark is None
                                     else f"marked {mark.role} {mark.state}"))
    return ", ".join(said)


def decide(seen: Look) -> Verdict:
    """The table: what is true and which word may go on. The marks decide; the notes only add."""
    live, scratch, kept = _names_of(seen.live)
    record = seen.state.record
    held = record is not None and record.reason == dm.RESTORE_INTERRUPTED
    folder = files._own_folder().exists()
    journal = seen.journal
    tags = tuple(_tag(seen, name) for name in (live, scratch, kept))
    at_live, at_scratch, at_kept = tags
    if journal is None and not _open_marks(seen):
        evidence = held or folder or seen.journal_damaged or (live not in seen.names
                                                              and bool(seen.names & {scratch, kept}))
        if not evidence:
            return Verdict((), none=True)
        if at_live != "-" and _record_sound(seen) and not held and not folder and record.mode == dm.ENTERPRISE_PG:
            return Verdict((RESUME,), ended=True, bound=True)
    # Stopped with nothing made yet: the record holds nothing, so the Hub starts and raises its epoch, and the note
    # then reads as another restore's (`_fits`). Only the note is left, before that and after it: resume removes it.
    if (journal is not None and not journal.abandoning and journal.phase in _LOADING and not seen.marks
            and at_live != "-" and at_scratch == at_kept == "-" and _record_sound(seen) and not held and not folder
            and record.mode == dm.ENTERPRISE_PG):
        return Verdict((RESUME,), ended=True, bound=True)
    ids = {mark.restore for mark in seen.marks.values()}
    restore = seen.marks[live].restore if live in seen.marks else next(iter(sorted(ids)), "")
    left = scratch if at_scratch == "U" else ""

    def held_for(why: str) -> Verdict:
        return Verdict((), why=f"{why} ({_named_facts(seen)})", left=left)

    def go(words: tuple[str, ...], bound: bool = False) -> Verdict:
        return Verdict(words, journal=journal or _rebuilt(seen, bound, restore), bound=bound, left=left,
                        restore=restore)

    if at_live == "B":
        return go((RESUME,), True)
    if len(ids) > 1:
        return held_for("the databases are marked by two different restores")
    loaded = at_scratch == "S" and seen.marks[scratch].state == marks.LOADED
    resumable = journal is None or (not journal.abandoning and journal.phase not in _LOADING
                                    and not (journal.phase == "target-verified" and not journal.done))
    resumable = resumable and (journal is not None and journal.phase == "rebound" or _staged_whole(seen.entries))
    words = (RESUME, ABANDON) if resumable else (ABANDON,)
    if not ids:     # nothing was marked yet, or an abandon took its last mark off
        untouched = at_live != "-" and at_kept == "-" and (
            _record_sound(seen) and not held if journal is None
            else bool(journal.restore_id) and (journal.abandoning or journal.phase in (*_LOADING, "target-verified")))
        return go((ABANDON,)) if untouched else held_for(_UNMARKED)
    if at_live == "L" and at_kept == "K" and at_scratch in ("-", "U"):
        return go(words)
    if at_live == "K" and at_kept == "-":     # not renamed yet: the Hub may have written to it since
        return go((ABANDON,))
    if at_live == "-" and at_kept == "K":
        if at_scratch == "S" and not loaded:
            return held_for("a database is named as no restore leaves it")
        return go(words if loaded else (ABANDON,))
    if at_live == "-":
        return held_for(f"the Hub's database {live} is missing")
    if at_kept == "-" and at_live == "L":
        return held_for(f"the database from before the restore, {kept}, is missing and the restored one is not bound")
    return held_for("the marks of the databases contradict each other")


def _write_record(seen: Look, decision: Verdict) -> None:
    """The held record again: the binding of the database that stays."""
    journal = decision.journal
    live, _scratch, kept = _names_of(seen.live)
    row = seen.rows.get(live)
    new_machine = not journal.start_cutover_id
    if decision.bound and row is not None:
        epoch = max(row.epoch, record_now.epoch if (record_now := seen.state.record)
                    and _same(record_now.cutover_id, row.cutover_id) else 0)
        binding = {"cutover_id": row.cutover_id, "epoch": epoch, "system_identifier": seen.system}
        generation = row.generation
    elif new_machine:
        binding, generation = {}, journal.start_generation
    else:
        binding = {"cutover_id": journal.start_cutover_id, "epoch": journal.start_epoch,
                   "system_identifier": seen.system}
        generation = journal.start_generation
    with dm.record_lock():
        record = dm.transition(None, dm.RECOVERY_REQUIRED, reason=dm.RESTORE_INTERRUPTED,
                               earlier_mode=journal.start_mode, database_name=journal.live_db, **binding)
        dm.write_record(replace(record, generation=generation))
    dm.forget_cache()


def _keep_the_earlier_files() -> str:
    """The list of the files is lost: the earlier copies are kept beside the journal and the list starts empty."""
    folder = files._own_folder()
    kept = folder.parent / KEPT_PRIOR
    if (folder / "prior").is_dir():
        shutil.copytree(folder / "prior", kept, dirs_exist_ok=True)
        os.chmod(kept, 0o700)
    said = ("The list of the files the restore placed is lost, so the Hub's files stay as they are now: check them. "
            f"The copies taken before the restore are in {kept}.")
    files.note_lost_list(said)      # said again when the restore ends
    files._save([])
    return said


def make_ready(connect, word: str) -> tuple[list[str], bool]:
    """Before `word` runs, with the services stopped and the transition lock held: refused unless the facts let it go
    on; a lost or damaged note is written again. Answers what was rebuilt, and whether nothing is left to run."""
    seen = look(connect)
    decision = decide(seen)
    if decision.none:
        raise Refused("none", "no restore is unfinished. Nothing was changed.")
    if decision.ended and word == RESUME:
        restore_journal.path().unlink(missing_ok=True)
        files.forget_closing()
        return ["Only the note of the restore was left and nothing is left to finish; it is removed. If the restore "
                "stopped before it replaced anything, the Hub is as it was before it: run the restore again."], True
    if word not in decision.words:
        begun = "this restore is being abandoned. " if seen.journal and seen.journal.abandoning else ""
        raise Refused("bound" if decision.bound else "word", f"nothing was changed: {begun}{advice_of(decision)}")
    said: list[str] = []
    if seen.entries_lost:
        said.append(_keep_the_earlier_files())
    if seen.journal is None:
        restore_journal.save(decision.journal)
        said.append("The restore's note was lost or damaged; it was written again from the mode record and the "
                    "databases.")
    unnamed = _record_sound(seen) and decision.bound and not seen.state.record.cutover_id
    if not _record_sound(seen) or unnamed and seen.rows.get(_names_of(seen.live)[0]) is not None:
        _write_record(seen, decision)
        said.append("The database mode record was lost or damaged; it was written again from the restore's note and "
                    "the databases.")
    if decision.left:
        said.append(f"The database {decision.left} is left alone: nothing shows which restore made it.")
    return said, False


def _unit_to_start() -> str:
    """The local cluster's unit when the Hub is held only because its database was not asked (`dm.unasked_hold`): the
    way on is to start it and revalidate. "" for any other hold, and for a remote database."""
    from .. import cluster

    try:
        cfg = conninfo.load_config()
        if cfg.mode != "local" or cfg.major is None or not dm.unasked_hold(dm.read_mode().record):
            return ""
    except Exception:  # noqa: BLE001 - what cannot be read gives the general words
        return ""
    return cluster.cluster_unit(cfg.major, cfg.cluster)


def advice_of(decision: Verdict) -> str:
    if decision.unit:
        return (f"{decision.why} (`sudo systemctl start {decision.unit}`). Then run "
                "`sudo spoolwarden datastore revalidate`")
    if decision.why:
        return f"{decision.why}. Then run `sudo spoolwarden datastore verify`"
    if decision.none:
        return "no restore is unfinished"
    if len(decision.words) == 2:
        return dm.ACTIONS[dm.RESTORE_INTERRUPTED]
    return f"The only way on is `sudo spoolwarden restore --{decision.words[0]}`"


def decide_now(connect=None) -> Verdict:
    """`decide` on the facts as they are; a PostgreSQL that cannot be asked holds. It opens no closed database."""
    from . import command

    if not helper_client.root_process():    # the journal and the databases are root's: no word is named, not a wrong one
        return Verdict((), why="Which restore word goes on can be told by root only")
    failed: list[Exception] = []    # what a connection itself failed with

    def asked(database_name: str, autocommit: bool) -> Any:
        try:
            return (connect or command.connect)(database_name, autocommit)
        except Exception as exc:
            failed.append(exc)
            raise

    try:
        return decide(look(asked, open_closed=False))
    except Exception as exc:  # noqa: BLE001 - whatever keeps the facts from being read, the Hub is held and told so
        if any(isinstance(one, ModuleNotFoundError) for one in failed):     # no driver: nothing to start would help
            from ..conversion_preflight import DATABASE_ACTIONS
            return Verdict((), why=f"It cannot be told which word goes on: {DATABASE_ACTIONS['driver']}")
        away = type(exc).__name__ == "OperationalError" or isinstance(exc, OSError) and not isinstance(exc, PermissionError)
        if not away:    # no connection was tried (the driver, the account): starting the database would not help
            return Verdict((), why=f"The facts cannot be read ({type(exc).__name__}: {exc}), so it cannot be told "
                            "which word goes on: put that right")
        return Verdict((), why=f"PostgreSQL does not answer, or the facts cannot be read ({type(exc).__name__}), so it "
                        "cannot be told which word goes on: make it answer", unit=_unit_to_start() if failed else "")


def advice(connect: Any = None) -> str:
    """The way on, naming only what goes on."""
    return advice_of(decide_now(connect))


def database_trace(connect=None) -> str:
    """For a boot: "restore" when the marks say a restore is unfinished, or the Hub's database is missing beside a
    scratch or kept one; "kept" with a kept one; UNKNOWN when the server cannot be asked; "" otherwise."""
    from . import command

    try:
        cfg = conninfo.load_config()
    except Exception:  # noqa: BLE001 - no database.xml to ask by
        return ""
    if cfg.mode != "local":     # no restore runs against a remote server
        return ""
    try:
        with contextlib.closing((connect or command.connect)("postgres", True)) as admin:
            admin.execute(_SET_LIMIT, (_QUESTION_LIMIT,))
            names = swap.database_names(admin)
            found = marks.read(admin)
    except Exception:  # noqa: BLE001 - what the server would have said is not known
        return UNKNOWN
    live, scratch, kept = _names_of(cfg.dbname)
    seen = Look(None, False, None, cfg.dbname, names, {}, {name: mark for name, mark in found.items()
                                                          if name in (live, scratch, kept)}, "", None, False)
    if _open_marks(seen) or live not in names and names & {scratch, kept}:
        return "restore"
    return "kept" if kept in names else ""


def switch_on_stop(connect=None) -> tuple[str, str, bool]:
    """For a switch on from the files: (why it stops, the command to run, whether to switch on again after it);
    ("", "", False) when nothing a restore left and no cutover row is there. The command is "" when the server cannot be
    asked."""
    from . import command

    connect = connect or command.connect
    unasked = ("PostgreSQL could not be asked what its database holds", "", True)
    trace = database_trace(connect)
    if trace == UNKNOWN:
        return unasked
    if trace == "restore":
        decision = decide_now(connect)
        words = decision.words
        word = ABANDON if ABANDON in words else words[0] if words else ""    # abandon: back to the Hub as it is
        why = "its database holds what an unfinished database restore left"
        if not word and decision.why:    # `datastore verify` alone does not say it
            why += f": {decision.why}"
        return why, f"restore --{word}" if word else "datastore verify", True
    try:
        live, _scratch, kept = _names_of(conninfo.load_config().dbname)
        with contextlib.closing(connect("postgres", True)) as admin:
            if row(connect, admin, live) is not None:    # a file-mode record over it: the record was lost
                return ("its database holds a finished move to PostgreSQL that this Hub's record does not show, and no "
                        "command binds it again from here", "datastore verify", False)
            if not trace:
                return "", "", False
            # the Hub's database has no row, so a kept one with a row is the newer and is not dropped
            proven = swap.kept_by_restore(admin, live) and row(connect, admin, kept) is None
    except Exception:  # noqa: BLE001 - what the server would have said is not known
        return unasked
    return ("a database kept from before a restore is still there",
            "restore --drop-kept" if proven else "datastore verify", True)
