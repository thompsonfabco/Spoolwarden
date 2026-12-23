"""What is true about an unfinished database restore, and which word may go on (D667). Both commands, the boot, the
blocks and the held words ask this one place. It reads the journal, the mode record, the files' state and the row of
each of the three databases; where one of the two notes is lost or damaged it writes it again from the other."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
from dataclasses import dataclass, replace
from typing import Any

from psycopg import sql

from .... import datastore_mode as dm
from ...auth import helper_client
from .. import conninfo
from . import files, swap
from . import journal as restore_journal
from .journal import Journal, Refused

RESUME, ABANDON = "resume", "abandon"    # the two words
_LOADING = ("verified", "scratch-created", "loaded")    # phases in which a load is never continued
KEPT_PRIOR = "restore-prior-kept"        # beside the journal: the earlier files, when their list is lost
_NO_CUTOVER = "00000000-0000-0000-0000-000000000000"    # a rebuilt journal where no database holds a row yet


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
    rows: dict[str, Row | None]         # of the three names that exist
    system: str                         # the cluster's identifier
    entries: list[dict[str, str]] | None    # the files' state
    entries_lost: bool                  # the restore folder is there and its state cannot be read


@dataclass
class Decision:
    """What is true."""

    words: tuple[str, ...]              # the words that go on; () when the Hub is held or nothing is unfinished
    why: str = ""                       # why no word goes on
    journal: Journal | None = None      # sound, or rebuilt
    bound: bool = False                 # the live database is bound after the kept one, or that cannot be excluded
    none: bool = False                  # no restore is unfinished
    ended: bool = False                 # the restore had ended: only an unreadable note is left
    left: str = ""                      # a scratch database of unknown owner, left alone


def _names_of(live: str) -> tuple[str, str, str]:
    return live, f"{live}_restore", f"{live}_before_restore"


def _row(connect, admin, name: str) -> Row | None:
    """The cutover row of `name`; a database that a stop left closed is opened for the look and closed again."""
    closed = not admin.execute("SELECT datallowconn FROM pg_database WHERE datname = %s", (name,)).fetchone()[0]
    if closed:
        swap.open_database(admin, name)
    try:
        with contextlib.closing(connect(name, True)) as conn:
            if conn.execute("SELECT to_regclass('sw_meta.datastore_singleton')").fetchone()[0] is None:
                return None
            found = conn.execute("SELECT cutover_id, generation, epoch FROM sw_meta.datastore_singleton").fetchone()
            return None if found is None else Row(str(found[0]), found[1], found[2])
    finally:
        if closed:
            admin.execute(sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false").format(sql.Identifier(name)))


def look(connect) -> Look:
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
        names = swap.database_names(admin)
        rows = {name: _row(connect, admin, name) for name in _names_of(live) if name in names}
        system = admin.execute("SELECT system_identifier::text FROM pg_catalog.pg_control_system()").fetchone()[0]
    entries, lost = None, False
    try:
        entries = files._load()
    except Refused:
        lost = True
    seen = Look(journal, damaged, state, live, names, rows, system, entries, lost)
    if journal and not _fits(seen):     # a note of another restore: as good as damaged
        seen.journal, seen.journal_damaged = None, True
    return seen


def _same(one: str, other: str) -> bool:
    return str(one).replace("-", "") == str(other).replace("-", "")


def _fits(seen: Look) -> bool:
    """Whether the sound journal is this restore's: its names, the rows and how far it says the renames are."""
    journal = seen.journal
    live, scratch, kept = _names_of(seen.live)
    if journal.live_db != live:
        return False
    old = kept if kept in seen.names else live
    if old in seen.names:
        row = seen.rows.get(old)
        if row is None and journal.start_cutover_id:
            return False
        if row is not None and not (_same(row.cutover_id, journal.start_cutover_id)
                                    and row.epoch == journal.start_epoch):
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


def _record_sound(seen: Look) -> bool:
    """A record that a restore's own steps wrote, or one from before them."""
    record = seen.state.record
    if record is None or record.reason == "cutover_row":
        return False
    live, scratch, kept = _names_of(seen.live)
    rows = [row for row in (seen.rows.get(name) for name in (live, kept, scratch)) if row is not None]
    if record.database_name and record.database_name != live:
        return False
    if record.cutover_id and rows and not any(
            _same(row.cutover_id, record.cutover_id) and record.epoch in (row.epoch, seen.journal.start_epoch
                                                                          if seen.journal else row.epoch)
            for row in rows):
        return False    # a record of another installation or of another restore
    before = seen.rows.get(kept if kept in seen.names else live)
    started = seen.journal.start_cutover_id if seen.journal else (before.cutover_id if before else "")
    return not (record.reason == dm.RESTORE_INTERRUPTED and started and not record.system_identifier)


def _bound(seen: Look) -> bool | None:
    """Whether the live database was bound after the kept one; None when it cannot be told."""
    live, _scratch, kept = _names_of(seen.live)
    if live not in seen.names or kept not in seen.names:
        return False
    ours, before, journal, record = seen.rows.get(live), seen.rows.get(kept), seen.journal, seen.state.record
    if journal and journal.phase == "rebound" and journal.done:
        return True
    if before is None and record is not None and record.cutover_id and _record_sound(seen):
        return True     # a new machine whose first binding the record holds
    if ours is None:
        return False
    if before is not None:
        return ours.epoch > before.epoch
    if journal and journal.target_epoch >= 0:    # a new machine: its own database holds no row
        return ours.epoch > journal.target_epoch
    if record is not None and _record_sound(seen):
        return False
    return None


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


def _rebuilt(seen: Look, bound: bool | None) -> Journal | None:
    """The journal from the record, the names, the rows and the files' state."""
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
        phase = "rebound" if bound is not False and placed else "swapped"
    else:
        phase = "loaded"
    entries = seen.entries or []
    unknown = record is None and kept not in seen.names     # both notes lost, nothing renamed
    return Journal(
        archive_sha256="",
        archive_cutover_id=restored.cutover_id if restored else before.cutover_id if before else _NO_CUTOVER,
        start_mode=((record.earlier_mode or record.mode) if record
                    else dm.LEGACY_SPLIT if new_machine else dm.ENTERPRISE_PG),
        start_cutover_id="" if new_machine or before is None else before.cutover_id,
        start_generation=record.generation if record else (before.generation if before and not new_machine else 0),
        live_db=live, scratch_db=f"{scratch}_of_no_known_restore" if unknown else scratch, kept_db=kept,
        phase=phase, done=False, start_epoch=0 if new_machine or before is None else before.epoch,
        host_files=any(files._is_pair(e) for e in entries), abandoning=any(e.get("placed") == "given" for e in entries))


def decide(seen: Look) -> Decision:
    """The table: what is true and which word may go on."""
    live, scratch, kept = _names_of(seen.live)
    here = tuple(name in seen.names for name in (live, scratch, kept))
    record = seen.state.record
    held = record is not None and record.reason == dm.RESTORE_INTERRUPTED
    folder = files._own_folder().exists()
    sound = _record_sound(seen)
    if seen.journal is None:
        evidence = held or folder or seen.journal_damaged or (not sound and (scratch in seen.names
                                                                             or kept in seen.names))
        if not evidence:
            return Decision((), none=True)
        if sound and not held and not folder and record.mode == dm.ENTERPRISE_PG and scratch not in seen.names:
            return Decision((RESUME,), ended=True, bound=True)
    if here not in ((True, False, False), (True, True, False), (False, True, True), (True, False, True)):
        return Decision((), why=f"the databases are not as a restore leaves them: {', '.join(sorted(seen.rows))} are "
                        f"there, of {live}, {scratch} and {kept}; rename the one that is not the Hub's")
    bound = _bound(seen)
    journal = seen.journal or _rebuilt(seen, bound)
    left = scratch if journal.scratch_db != scratch and scratch in seen.names else ""
    if bound is not False:
        return Decision((RESUME,), journal=journal, bound=True)
    if journal.abandoning:
        return Decision((ABANDON,), journal=journal)
    if seen.journal is None:
        resumable = here != (True, True, False) and here != (True, False, False)
    else:
        resumable = (journal.phase not in _LOADING and not (journal.phase == "target-verified" and not journal.done)
                     and here != (True, True, False) and here != (True, False, False))
        resumable = resumable or (journal.phase == "rebound")
    if resumable and journal.phase != "rebound" and not _staged_whole(seen.entries):
        resumable = False
    return Decision((RESUME, ABANDON) if resumable else (ABANDON,), journal=journal, left=left)


def _write_record(seen: Look, decision: Decision) -> None:
    """The held record again: the binding of the database that stays."""
    journal = decision.journal
    live, _scratch, kept = _names_of(seen.live)
    row = seen.rows.get(live)
    new_machine = not journal.start_cutover_id
    if decision.bound and row is not None:
        binding = {"cutover_id": row.cutover_id, "epoch": row.epoch, "system_identifier": seen.system}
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
    files._save([])
    return (f"The list of the files the restore placed is lost, so the Hub's files stay as they are now: check them. "
            f"The copies taken before the restore are in {kept}.")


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
        return ["The restore had ended; only its unreadable note was left, and it is removed."], True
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
    unnamed = _record_sound(seen) and decision.bound and not seen.state.record.cutover_id    # a boot wrote it
    if not _record_sound(seen) or unnamed and seen.rows.get(_names_of(seen.live)[0]) is not None:
        _write_record(seen, decision)
        said.append("The database mode record was lost or damaged; it was written again from the restore's note and "
                    "the databases.")
    if decision.left:
        said.append(f"The database {decision.left} is left alone: nothing shows which restore made it.")
    return said, False


def advice_of(decision: Decision) -> str:
    if decision.why:
        return f"{decision.why}. Then run `sudo spoolwarden datastore verify`"
    if decision.none:
        return "no restore is unfinished"
    if len(decision.words) == 2:
        return dm.ACTIONS[dm.RESTORE_INTERRUPTED]
    return f"The only way on is `sudo spoolwarden restore --{decision.words[0]}`"


def decide_now(connect=None) -> Decision:
    """`decide` on the facts as they are; a PostgreSQL that cannot be asked holds."""
    from . import command

    if not helper_client.root_process():    # the journal and the databases are root's: both words are named
        return Decision((RESUME, ABANDON))
    try:
        return decide(look(connect or command.connect))
    except Exception as exc:  # noqa: BLE001 - whatever keeps the facts from being read, the Hub is held and told so
        return Decision((), why=f"PostgreSQL does not answer, or the facts cannot be read ({type(exc).__name__}), so it "
                        "cannot be told which word goes on: make it answer")


def advice(connect: Any = None) -> str:
    """The way on, naming only what goes on."""
    return advice_of(decide_now(connect))


def database_trace(connect=None) -> str:
    """For a boot without a record: "restore" with a scratch database of this Hub there, "kept" with a kept one, ""
    with neither or when it cannot be asked (no restore file says one is open then)."""
    from . import command

    try:
        live = conninfo.load_config().dbname
        with contextlib.closing((connect or command.connect)("postgres", True)) as admin:
            names = swap.database_names(admin)
    except Exception:  # noqa: BLE001 - a Hub whose database cannot be asked keeps the rules it had
        return ""
    _live, scratch, kept = _names_of(live)
    return "restore" if scratch in names else "kept" if kept in names else ""
