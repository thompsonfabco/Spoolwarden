"""Print files are removed a set number of days after their last use (D782). Only the bytes go."""
from datetime import datetime, timedelta, timezone
import stat

from ... import config, event_sink
from ...datastore_mode import guard_store
from ...enterprise import store
from ...enterprise.auth import helper_client
from ...enterprise.store.repos import production_retention as retention
from . import artifact_snapshot, artifact_store, service


MIN_DAYS = 7  # Fewest days a person can set, so that a slip does not remove last week's files.
MAX_DAYS = 3650  # Ten years.
LIMITS = f"0 (keep for ever) or {MIN_DAYS} to {MAX_DAYS} days"  # The values the setting takes, in words.
TASK = "production_artifact_seal"  # The database task the run works under, as the upload clean-up does.


def valid(days) -> bool:
    return type(days) is int and (days == 0 or MIN_DAYS <= days <= MAX_DAYS)


def status(row) -> dict:
    """The setting, the last run and when the next one is due, from a row `retention.read` gave."""
    days, last, files, size = row or (0, None, 0, 0)
    now = datetime.now(timezone.utc)
    due = None if not days else max(last + timedelta(days=1), now) if last else now
    return {"keep_days": days, "last_run": last.isoformat() if last else None, "last_files": files,
            "last_bytes": size, "next_run": due.isoformat() if due else None}


def current() -> dict:
    """`status` read by this process: the command line as root has the helper's role only, the Hub the service's."""
    if helper_client.root_process():
        with store.get("helper").write.helper() as tx:
            return status(retention.read_as_helper(tx))
    with store.get("service").write.task(TASK) as tx:
        return status(retention.read(tx))


def preview(days) -> dict:
    """What the next run would remove with `days` set."""
    found = []
    if days:
        with store.get("service").write.task(TASK) as tx:
            found = retention.candidates(tx, days)
        if artifact_store.in_database():
            found = [row for row in found if row[2]]
        else:
            objects = config.paths().state / "production" / "artifacts"
            found = [row for row in found if _whole(objects / row[0], row[1])]
    return {"files": len(found), "bytes": sum(row[1] for row in found)}


def _whole(path, size) -> bool:
    """The file is there as it was stored: a lost or cut one stays for the integrity check to report."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == size


def _remove(write, objects, digest):
    """Remove the file of a digest marked cleaned, unless an upload of the same file has taken its place."""
    with write.task(TASK) as tx:
        if retention.still(tx, digest):
            guard_store("O40", objects, backend="file")
            (objects / digest).unlink(missing_ok=True)
            artifact_store._sync_dir(objects)


def run():
    """The daily clean-up, one file in each transaction: a run that stops goes on the next time."""
    cfg = config.load()
    if not service.capability_enabled("manual_execution", cfg, during_drain=True):
        return
    write = store.get("service").write
    objects = None
    if not artifact_store.in_database():
        _, objects = artifact_store._directories()
        with write.task(TASK) as tx:
            left = retention.marked(tx)
        for digest in left:     # marked by a run that stopped before the file was removed
            if (objects / digest).exists():
                with artifact_snapshot.snapshot_lock(config.paths().state):
                    _remove(write, objects, digest)
    with write.task(TASK) as tx:
        if not retention.begin(tx):
            return
    with write.task(TASK) as tx:
        found = retention.candidates(tx)
    files = size = 0
    for digest, length, stored in found:
        if objects is None:
            if not stored:
                continue
            with write.task(TASK) as tx:
                taken = retention.take(tx, digest, False)
        else:
            # A backup holds the same lock: it sees the file and its record, or neither.
            with artifact_snapshot.snapshot_lock(config.paths().state):
                if not _whole(objects / digest, length):
                    continue
                with write.task(TASK) as tx:
                    taken = retention.take(tx, digest, True)
                if taken:
                    _remove(write, objects, digest)
        if taken:
            files, size = files + 1, size + length
    event_sink.emit("extension.print_management.files_cleaned", {"type": "hub", "id": "print_management"},
                    {"files": files, "bytes": size})


def status_rows():
    """The Overview's and `spoolwarden status`'s line about the setting."""
    from ...alerts_api import size_text
    from ...status import OK, Row

    now = current()
    text = "Print files are kept for ever"
    if now["keep_days"]:
        text = f"Print files are removed {now['keep_days']} days after their last use"
        if now["last_run"]:
            text += (f"; last clean-up {now['last_run'][:10]}: {now['last_files']} files, "
                     f"{size_text(now['last_bytes'])}")
        text += f"; next clean-up {now['next_run'][:10]}"
    yield Row(OK, text, group="Hub", key="extension.print_management.file_cleanup")
