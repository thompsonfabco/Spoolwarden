"""The restore of the database in ENTERPRISE_PG, step by step under the journal (T08-2, DB-01-T08 5.2): scratch
database, load and proof, nothing left to send, swap by rename, the archive's files (files.py), re-bind above both
high-waters.

The admission, never-wider (bound_live.py), privilege and audit-chain checks are in; the command stays closed. The
caller keeps the services stopped and puts the decrypted archive at `work_dir`/files.ARCHIVE. `connect(database_name, autocommit)` gives root's superuser connection."""
from __future__ import annotations

import contextlib
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from .... import datastore_mode as dm, hostlayout
from ....backup import restore_flow
from .. import audit_spool, conversion_freeze, datastore_rebind
from ..types import DumpManifest
from ..render import rls_policies
from . import bound_live, files
from . import journal as restore_journal
from . import key_check
from . import load as restore_load
from . import marks, swap, target, verifier
from .journal import Journal, Refused

Connect = Callable[[str, bool], Any]     # (database name, autocommit) to a superuser connection
NOTES = "restore-notes.txt"              # beside the journal: what was switched off, so a resumed restore says it too
_ADMIN_DB = "postgres"                   # the maintenance database the renames are made from
# the refusal of another installation's archive, with the way a Hub is moved (D730 1); nothing is guessed about this one
OTHER_INSTALLATION = ("the archive is of another installation; nothing was changed. Enterprise switched on by hand on a "
                      "new machine makes a database of its own there, which is another installation. To move a Hub, run "
                      "`sudo ./install.sh --modules server,enterprise --restore BACKUP --password-file FILE` on a "
                      "machine with no Hub installed: it sets Enterprise up and makes no database of its own first")


def _notes() -> Path:
    return restore_journal.path().parent / NOTES


def _services_stopped() -> None:
    """Refused while a unit that writes, or a job of the Hub, runs."""
    units = (*dm.freeze_units(), *conversion_freeze._JOBS)
    active = [unit for unit in units if conversion_freeze._is_active(unit)]
    if active:
        raise Refused("services", "stop these first, then run this again: " + ", ".join(active))


@contextlib.contextmanager
def _drains_excluded():
    """No audit drain writes into a database that is being replaced (D149); held to the end of the restore."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(audit_spool.restore_guard())
        except OSError:
            raise Refused("audit", "cannot exclude an audit drain; run this again when the Hub is idle") from None
        yield


def _no_unresolved_folders() -> None:
    """Refused while an earlier file restore has left its old or new folders: their data is kept (D189)."""
    here = dict(restore_flow.roots())  # name in the backup -> folder on this machine
    try:
        with contextlib.ExitStack() as held:
            restore_flow._restore_slots(here, SimpleNamespace(items=[]), held)
    except (restore_flow.BackupError, OSError):
        raise Refused("folders", restore_flow._leftover_advice(here) or (
            "unresolved or unverified folders of an earlier restore; keep them for recovery "
            "and clear them first. Nothing was changed")) from None


def _admit(connect: Connect, record, *, disaster: bool = False) -> int:
    """Before the first write and again before the swap, under the transition lock: the services are stopped, the
    Hub's database is still the one the record names, and no other restore is half done in it. The number of inventory
    changes still waiting to be sent: none, unless `disaster`."""
    _services_stopped()
    _no_unresolved_folders()
    with contextlib.closing(connect(record.database_name, True)) as conn, conn.cursor() as cur:
        system, cutover, _generation, _epoch = datastore_rebind._read(cur)
        if (system, str(cutover).replace("-", "")) != (record.system_identifier, record.cutover_id.replace("-", "")):
            raise Refused("target", "the database is not the one the record names; nothing was changed")
        cur.execute("SELECT to_regclass('restore_state.restore_pending')")
        if cur.fetchone()[0] is not None:
            cur.execute("SELECT EXISTS (SELECT 1 FROM restore_state.restore_pending)")
            if cur.fetchone()[0]:
                raise Refused("pending", "an earlier restore of this database is unfinished: `spoolwarden enterprise "
                              "db restore --resume` or `--abandon` first")
        cur.execute("SELECT spool_id FROM inventory.save_intent WHERE link_state = 'pending' ORDER BY spool_id")
        saves = [str(row[0]) for row in cur.fetchall()]
        if saves:
            raise Refused("saves", "Weigh Station saves have not finished for spool " + ", ".join(saves) + ". Start "
                          f"the inventory service (`sudo systemctl start {hostlayout.INVENTORY_UNIT}`). `sudo "
                          "spoolwarden status` shows each save with its `sudo spoolwarden inventory end-save <number>` "
                          "(the save's own number, not the spool's; a save is listed five minutes after its spool was "
                          "made). Run those, stop the service again (`sudo systemctl stop "
                          f"{hostlayout.INVENTORY_UNIT}`), then run this again. Nothing was changed")
        cur.execute("SELECT count(*) FROM ops.inventory_outbox WHERE state = 'pending' AND not_sent_at IS NULL")
        waiting = cur.fetchone()[0]
        if waiting and not disaster:
            raise Refused("outbox", f"{waiting} inventory change(s) are still waiting to be sent: let the Hub send them, "
                          "then restore again; nothing was changed")
        return waiting


def _unfinished() -> Journal:
    journal = restore_journal.load()
    if journal is None:
        raise Refused("none", "no restore is unfinished")
    return journal


def _none_unfinished() -> None:
    """Before a new restore: an unfinished one is named with the way that goes on."""
    journal = restore_journal.load()
    if journal is None:
        return
    from . import situation

    state = "being abandoned" if journal.abandoning else "unfinished"
    raise Refused("journal", f"a restore is {state}, so nothing new is begun. {situation.advice()}")


def _not_abandoning(journal: Journal) -> None:
    if journal.abandoning:
        raise Refused("abandoning", "this restore is being abandoned, so it is not resumed: run `sudo spoolwarden "
                      "restore --abandon`")


def _proven_swapped(admin, journal: Journal) -> None:
    """Before the re-bind: the restored database has the Hub's name and the old one is kept."""
    if restore_journal.swap_state(journal, swap.database_names(admin)) != "done":
        raise Refused("databases", "the restored database does not have the Hub's name, so nothing is bound: run `sudo "
                      "spoolwarden restore --abandon`, then restore again")


def _proven_bound(journal: Journal, admin) -> None:
    """Before a restore says it worked: the restored database is marked bound and the record names it."""
    record = dm.read_mode().record
    if (record is None or record.mode != dm.ENTERPRISE_PG and record.reason != dm.RESTORE_INTERRUPTED
            or record.database_name != journal.live_db or not record.cutover_id
            or not marks.is_bound(admin, journal.live_db, journal.restore_id)):
        raise Refused("binding", "the record does not show the restored database as bound, so the restore is not "
                      "finished: run `sudo spoolwarden restore --resume`")


def _proven_abandoned(admin, journal: Journal) -> None:
    """Before an abandon says it worked: only the Hub's database is left, and the record names it."""
    left = swap.database_names(admin) & {journal.live_db, journal.scratch_db, journal.kept_db}
    if not marks.mine(admin, journal.scratch_db, journal.restore_id):    # not this restore's: left where it is
        left -= {journal.scratch_db}
    record = dm.read_mode().record
    if left != {journal.live_db} or not files.is_new_machine(journal) and (
            record is None or record.database_name != journal.live_db):
        raise Refused("databases", "the database from before the restore is not back alone, so the restore is not "
                      "abandoned yet: run `sudo spoolwarden restore --abandon` again")


def _record_bound(connect: Connect, journal: Journal) -> None:
    """The bind is in the database already: the record names it, when a stop or a loss left it saying something else."""
    with contextlib.closing(connect(journal.live_db, False)) as conn, conn.cursor() as cur:
        system, cutover, generation, epoch = datastore_rebind._read(cur)
    cutover = str(cutover)
    dm.forget_cache()
    with dm.record_lock():
        current = dm.read_mode().record
        same = current is not None and current.cutover_id.replace("-", "") == cutover.replace("-", "")
        if same and current.database_name == journal.live_db and current.epoch >= epoch \
                and (current.reason == dm.RESTORE_INTERRUPTED or current.mode == dm.ENTERPRISE_PG):
            return
        record = dm.transition(current, dm.RECOVERY_REQUIRED, reason=dm.RESTORE_INTERRUPTED,
                               earlier_mode=journal.start_mode, database_name=journal.live_db, cutover_id=cutover,
                               system_identifier=system, epoch=max(epoch, current.epoch) if same else epoch)
        dm.write_record(replace(record, generation=generation))
    dm.forget_cache()


def _forget() -> None:
    _notes().unlink(missing_ok=True)
    files.forget_closing()
    restore_journal.path().unlink(missing_ok=True)


def refuse_taken_names(admin, live: str) -> None:
    """The names a new restore of `live` gives the old database and its scratch one are free."""
    _no_kept(admin, SimpleNamespace(kept_db=f"{live}_before_restore"))
    scratch = f"{live}_restore"
    if scratch in swap.database_names(admin):     # not ours: it would be dropped
        raise Refused("databases", f"there is already a database {scratch}: rename or drop it, then restore again")


def _no_kept(admin, journal: Journal) -> None:
    """Before a new restore: the name the old database gets is free. A mark says whether an earlier restore kept it."""
    if journal.kept_db not in swap.database_names(admin):
        return
    kept = marks.of(admin, journal.kept_db)
    if kept is not None and kept.role == marks.KEPT:
        raise Refused("kept", f"the database {journal.kept_db} of an earlier restore is still there: once that "
                      "restore is confirmed, remove it with `sudo spoolwarden restore --drop-kept`, then restore again")
    raise Refused("databases", f"there is already a database {journal.kept_db} that no restore kept: rename or drop it, "
                  "then restore again")


def start(connect: Connect, dump_file: Path, manifest: DumpManifest, work_dir: Path, *,
          disaster: bool = False, with_host_files: bool = False) -> list[str]:
    """Restore `dump_file` (already opened) over this installation's database; the lines are for the owner. A failure
    before the first rename drops the scratch database and leaves the Hub's own untouched."""
    with dm.transition_lock(), _drains_excluded():
        _none_unfinished()
        record = dm.read_mode().record
        if record is None or record.mode != dm.ENTERPRISE_PG:
            raise Refused("mode", "this restores the database of a Hub on PostgreSQL; nothing was changed")
        if str(manifest.cutover_id).replace("-", "") != record.cutover_id.replace("-", ""):
            raise Refused("binding", OTHER_INSTALLATION)
        waiting = _admit(connect, record, disaster=disaster)     # inventory changes a disaster restore leaves unsent
        live = record.database_name
        journal = Journal(manifest.sha256, str(manifest.cutover_id), record.mode, record.cutover_id,
                          record.generation, live, f"{live}_restore", f"{live}_before_restore", start_epoch=record.epoch,
                          host_files=with_host_files, restore_id=uuid.uuid4().hex)
        with contextlib.closing(connect(_ADMIN_DB, True)) as admin:
            _no_kept(admin, journal)
            from . import situation

            found = situation.row(connect, admin, live)     # the row may be ahead of the record
            journal = replace(journal, start_epoch=max(record.epoch, found.epoch if found else 0))
            if journal.scratch_db in swap.database_names(admin):     # not ours: it would be dropped
                raise Refused("databases", f"there is already a database {journal.scratch_db}: rename or drop it, then "
                              "restore again")
            live_now = bound_live.capture(work_dir, disaster=disaster)     # before anything is replaced
            live_now["devices"] = bound_live.read_devices(connect, live) if not disaster else None
            if disaster:
                live_now["reader_counter"] = bound_live.read_counter(connect, live)
            journal = restore_journal.completed(journal)
            try:
                # nothing live changes; staged beside the journal
                files.prepare(journal, manifest, work_dir, with_host_files=with_host_files)
                marks.put(admin, live, marks.Mark(journal.restore_id, marks.KEPT, marks.LOADED))
                journal = restore_journal.intend(journal, "scratch-created")
                swap.create_scratch(admin, journal.scratch_db, journal.restore_id)
                with contextlib.closing(connect(journal.scratch_db, False)) as scratch:
                    swap.lock_down_scratch(scratch)
                    scratch.commit()
                    journal = restore_journal.completed(journal)
                    journal = restore_journal.intend(journal, "loaded")
                    restore_load.load(scratch, dump_file, manifest, work_dir,     # proves what it loaded
                                      live_ids=live_now["identity_values"])
                    narrowed = bound_live.apply(scratch, live_now, manifest, dump_file, work_dir)
                    key_check.check_key_opens(scratch, manifest)    # after: it also removes what was carried in
                    journal = restore_journal.completed(journal)
                    journal = restore_journal.intend(journal, "target-verified")
                    lines = narrowed + target.make_inert(scratch, work_dir / "artifacts").lines()
                    if waiting:
                        lines.append(f"Inventory changes that were still waiting to be sent: {waiting}. They were not "
                                     "sent and are not in the restored database's queue.")
                    with scratch.transaction(), scratch.cursor() as cur:
                        verifier.verify_audit_chain(cur)
                        restore_load._as_owner(cur)     # as the superuser every policy reads as different
                        rls_policies.check_rls_gate(scratch)        # privileges and row security as this release has them
                _notes().write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
                marks.put(admin, journal.scratch_db, marks.Mark(journal.restore_id, marks.SCRATCH, marks.LOADED))
                journal = restore_journal.completed(journal)
                _admit(connect, record, disaster=disaster)     # again, before the swap
                bound_live.unchanged(work_dir, live_now, connect, live)
            except BaseException:
                files.undo(journal)                 # staged files hold secrets
                swap.abandon(admin, journal, bound=False)
                marks.put(admin, live, None)
                _forget()
                raise
            return _forward(admin, journal, connect)


def _forward(admin, journal: Journal, connect: Connect | None = None) -> list[str]:
    """From a proven scratch database to the bound one. Each call takes the record as it now stands, so a stop, a
    record marked stale meanwhile or a half-written one is taken up by the next call."""
    if journal.phase in ("target-verified", "rename-live", "rename-scratch"):
        _services_stopped()
    restore_journal.hold(journal)       # on the disk before the first rename (D617)
    if journal.phase in ("target-verified", "rename-live", "rename-scratch"):
        journal = swap.swap(admin, journal)
    if journal.phase == "swapped" and not journal.done:    # stopped between its two journal writes
        journal = restore_journal.completed(journal)
    swap.open_database(admin, journal.live_db)      # a stop may have left it closed, whatever the phase says
    bound = marks.is_bound(admin, journal.live_db, journal.restore_id)
    if not bound:       # bound: the restore only goes forward, also when the kept database was dropped by hand
        _proven_swapped(admin, journal)
    files.apply(journal, bound=bound)    # before the journal says "rebound": from then on it places nothing
    journal = restore_journal.intend(journal, "rebound")
    if bound:
        _record_bound(connect, journal)
    else:       # the mark does not say bound, so it is bound: above the record, the dump and the kept database
        from . import situation

        kept = situation.row(connect, admin, journal.kept_db)
        datastore_rebind.bind_above(journal.live_db, dm.read_mode().record, same_cluster=True, hold=True,
                                    above=kept.epoch if kept else 0,
                                    mark=marks.Mark(journal.restore_id, marks.LIVE, marks.BOUND))
    bound_live.fence(connect, journal.live_db)
    journal = restore_journal.completed(journal)
    _proven_bound(journal, admin)
    newer = files.closing_lines(journal, abandoned=False)
    lines = _notes().read_text(encoding="utf-8").splitlines() if _notes().exists() else []
    files.finish(journal)
    restore_journal.release(dm.ENTERPRISE_PG)       # every check has passed
    marks.put(admin, journal.live_db, marks.Mark(journal.restore_id, marks.LIVE, marks.DONE))
    _forget()
    return lines + newer + [f"The database from before the restore is kept as {journal.kept_db}."]


def resume(connect: Connect, archive_sha256: str | None = None) -> list[str]:
    if files.is_new_machine(_unfinished()):       # it takes the lock itself; there is no record to re-bind
        return files.resume_new(connect, archive_sha256)
    with dm.transition_lock(), _drains_excluded():
        journal = _unfinished()
        _not_abandoning(journal)
        restore_journal.recheck(journal, archive_sha256, dm.read_mode())
        if journal.phase in ("verified", "scratch-created", "loaded") or (journal.phase == "target-verified"
                                                                          and not journal.done):
            raise Refused("load", "the restore stopped while loading, and a load is never continued: `restore "
                          "--abandon`, then restore again")
        with contextlib.closing(connect(_ADMIN_DB, True)) as admin:
            if journal.phase not in ("swapped", "rebound") \
                    and restore_journal.swap_state(journal, swap.database_names(admin)) == "before":
                raise Refused("stale", "the restore stopped before the Hub's database was replaced, and the Hub may "
                              "have written to it since: `restore --abandon`, then restore again")
            return _forward(admin, journal, connect)


def abandon(connect: Connect) -> list[str]:
    """Back to the database from before the restore; the lines are for the owner. Refused once the restored one is
    bound."""
    with dm.transition_lock(), _drains_excluded():
        journal = _unfinished()
        restore_journal.recheck(journal, None, dm.read_mode())
        _services_stopped()
        from . import situation
        # the databases decide, not the notes (D739): a live one marked bound stays
        bound = situation.decide(situation.look(connect)).bound
        with contextlib.closing(connect(_ADMIN_DB, True)) as admin:
            restore_journal.abandon_steps(journal, swap.database_names(admin), bound=bound)    # refuses first
            journal = restore_journal.abandoning(journal)     # on the disk before the first change
            files.give_back(journal)
            swap.abandon(admin, journal, bound=bound)
            _proven_abandoned(admin, journal)
            newer = files.closing_lines(journal, abandoned=True)
            files.finish(journal)           # the copies stay until every check has passed
            restore_journal.release(journal.start_mode)     # exactly what was here before
            marks.put(admin, journal.live_db, None)
        _forget()
        return newer
