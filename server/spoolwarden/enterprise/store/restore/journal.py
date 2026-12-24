"""The restore journal of a converted Hub (T08-2, plan DB-01-T08 5.2 and section 13).

A root-only file beside the mode record. A step's intent is on the disk before the step, and its completion only after
it was seen to hold, so a run that was stopped knows what may be half done. Data is only ever loaded into the scratch
database: a repeated load drops and recreates it first, so nothing is replayed into a live database."""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .... import datastore_mode as dm

NAME = "restore-journal.xml"    # in the record's folder
# in the order they happen; the two renames of the swap are steps of their own
PHASES = ("verified", "scratch-created", "loaded", "target-verified", "rename-live", "rename-scratch", "swapped",
          "rebound")
_NUMBERS = ("start_generation", "start_epoch")   # fields read back as integers


class Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code          # fixed word for tests and the command
        self.message = message    # one sentence for the owner


@dataclass(frozen=True)
class Journal:
    archive_sha256: str         # the archive this restore reads
    archive_cutover_id: str     # the installation the archive came from
    start_mode: str             # the record's mode when the restore began
    start_cutover_id: str       # the record's cutover id then; "" on a new machine
    start_generation: int       # the record's generation then
    live_db: str                # the database the Hub uses
    scratch_db: str             # where the archive is loaded and verified
    kept_db: str                # the name the old database gets
    phase: str = "verified"     # the newest step begun
    done: bool = False          # whether that step was seen to hold
    start_epoch: int = 0        # the record's epoch then; the re-bind writes a higher one
    host_files: bool = False    # the owner asked for --with-host-files: kept after the staged files are gone
    abandoning: bool = False    # an abandon began: from then on only an abandon goes on
    target_epoch: int = -1      # the loaded dump's epoch on a new machine; -1: not noted
    restore_id: str = ""        # what the databases' marks name this restore by; "": begun by an earlier release


def path() -> Path:
    return dm.record_path().parent / NAME


def save(journal: Journal, target: Path | None = None) -> None:
    """Whole or not at all, root only, on the disk on return."""
    target = target or path()
    root = ET.Element("restore", {k: str(v) for k, v in asdict(journal).items()})
    pending = target.with_name(target.name + ".tmp")
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
        ET.ElementTree(root).write(handle, encoding="utf-8", xml_declaration=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(pending, target)
    if os.name != "nt":
        folder = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def load(target: Path | None = None) -> Journal | None:
    """None without a journal. A damaged one is refused: it may stand for a half-done swap."""
    target = target or path()
    try:
        found = dict(ET.parse(target).getroot().attrib)
        for name in _NUMBERS:
            found[name] = int(found[name])
        found["target_epoch"] = int(found.get("target_epoch", -1))
        found["done"] = {"True": True, "False": False}[found["done"]]
        for name in ("host_files", "abandoning"):     # not in a journal of an earlier release
            found[name] = {"True": True, "False": False}[found.get(name, "False")]
        journal = Journal(**found)
        if journal.phase not in PHASES:
            raise ValueError("unknown phase")
    except FileNotFoundError:
        return None
    except (OSError, ET.ParseError, KeyError, TypeError, ValueError) as exc:
        raise Refused("journal", f"the restore journal {target} cannot be read, so nothing is changed: `sudo "
                      "spoolwarden datastore verify` says which word writes it again") from exc
    return journal


def intend(journal: Journal, phase: str, target: Path | None = None) -> Journal:
    """Before a step. Steps follow each other; the one begun last may be begun again."""
    here, there = PHASES.index(journal.phase), PHASES.index(phase)
    if there != here and not (there == here + 1 and journal.done):
        raise Refused("order", f"{phase} does not follow {journal.phase}{'' if journal.done else ' (not finished)'}")
    journal = replace(journal, phase=phase, done=False)
    save(journal, target)
    return journal


def completed(journal: Journal, target: Path | None = None) -> Journal:
    """After a step was seen to hold."""
    journal = replace(journal, done=True)
    save(journal, target)
    return journal


def abandoning(journal: Journal, target: Path | None = None) -> Journal:
    """Before the first change of an abandon."""
    journal = replace(journal, abandoning=True)
    save(journal, target)
    return journal


def recheck(journal: Journal, archive_sha256: str | None, state: dm.ModeState) -> None:
    """Before resume or abandon, under the record lock (AT08-9): the same archive and the same installation as at the
    start. After the first rename the boot check may have said RECOVERY_REQUIRED; nothing else may have changed."""
    if archive_sha256 is not None and archive_sha256 != journal.archive_sha256:
        raise Refused("archive", "this is not the archive the unfinished restore reads")
    allowed = [journal.start_mode]
    held = state.record is not None and state.record.reason == dm.RESTORE_INTERRUPTED    # this restore's own mark
    if held or PHASES.index(journal.phase) >= PHASES.index("rename-live"):
        allowed.append(dm.RECOVERY_REQUIRED)
    if journal.phase in ("swapped", "rebound"):
        allowed.append(dm.ENTERPRISE_PG)        # the new record of the re-bind
    if state.mode not in allowed:
        raise Refused("mode", f"the record says {state.mode}; the restore began under {journal.start_mode}. Nothing "
                      "is changed")
    record = state.record
    rebinding = journal.phase in ("swapped", "rebound")
    # A boot after a rename may have written RECOVERY_REQUIRED, which counts the generation up.
    booted = state.mode == dm.RECOVERY_REQUIRED != journal.start_mode
    if record is not None and not rebinding and (
            record.cutover_id.replace("-", "") != journal.start_cutover_id.replace("-", "")
            or record.generation != journal.start_generation
            and not (booted and record.generation > journal.start_generation)):
        raise Refused("binding", "the record names another installation or generation than at the start of the "
                      "restore. Nothing is changed")


def _move(mode: str, *, only_held: bool = False, **fields: str) -> None:
    """Write `mode` over the record, under the record lock and on the disk on return. The generation stays: it is the
    database row's. With `only_held`, a record this restore does not hold is left as it is."""
    if dm.read_mode().record is None:
        return      # no record reads as RECOVERY_REQUIRED already
    with dm.record_lock():
        dm.forget_cache()
        record = dm.read_mode().record
        if record is None or only_held and record.reason != dm.RESTORE_INTERRUPTED:
            return
        dm.write_record(replace(dm.transition(record, mode, **fields), generation=record.generation))


def hold(journal: Journal) -> None:
    """Before the first rename (D617): RECOVERY_REQUIRED, and it stays until `release`."""
    _move(dm.RECOVERY_REQUIRED, reason=dm.RESTORE_INTERRUPTED, earlier_mode=journal.start_mode)


def release(mode: str) -> None:
    """The final mode, once a resume or an abandon has passed its own checks."""
    _move(mode, only_held=True)


def swap_state(journal: Journal, databases: set[str]) -> str:
    """Where the two renames stand, from the databases there are: "before", "half" or "done"."""
    live, scratch, kept = (name in databases for name in (journal.live_db, journal.scratch_db, journal.kept_db))
    states = {(True, True, False): "before", (False, True, True): "half", (True, False, True): "done"}
    found = states.get((live, scratch, kept))
    if found is None and not kept and live and PHASES.index(journal.phase) < PHASES.index("loaded"):
        return "before"     # the scratch database is not made yet
    if found is None:
        raise Refused("databases", "the databases are not as the restore left them, so nothing is renamed or dropped: "
                      f"live {live}, scratch {scratch}, kept {kept}")
    return found


def abandon_steps(journal: Journal, databases: set[str], *, bound: bool) -> tuple[str, ...]:
    """What gives the installation back. `bound`: the new record and the restored database's row already agree; from
    then on the restore only goes forward, whatever the journal says."""
    if bound or (journal.phase == "rebound" and journal.done):
        raise Refused("bound", "the restored database is bound to this Hub: run `restore --resume`; it cannot be "
                      "abandoned")
    if databases & {journal.live_db, journal.scratch_db, journal.kept_db} == {journal.live_db}:
        return ()       # only the Hub's own database is there: nothing to give back or drop
    if databases & {journal.live_db, journal.scratch_db, journal.kept_db} == {journal.kept_db}:
        return ("name-kept-live",)    # the loaded database is gone or is none of this restore's
    state = swap_state(journal, databases)
    drop = ("drop-scratch",) if journal.scratch_db in databases else ()
    if state == "before":
        return drop
    if state == "half":
        return ("name-kept-live", *drop)
    return ("name-live-scratch", "name-kept-live", "drop-scratch")
