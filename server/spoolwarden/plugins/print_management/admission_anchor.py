"""Machine-local authority for the production admission epoch; only the owner may rotate it."""
from contextlib import contextmanager
import os
import stat
from uuid import UUID, uuid4

from ... import config, perms, safe_fs
from ...enterprise.store.repos import production_control


def _trusted_owner():
    return 0


@contextmanager
def _folder():
    if os.name != "posix":
        raise OSError("production admission requires a protected POSIX settings directory")
    path = config.paths().etc
    fd = safe_fs.open_dir_of(path)
    try:
        found = os.fstat(fd)
        if found.st_uid != _trusted_owner() or stat.S_IMODE(found.st_mode) & 0o022:
            raise PermissionError("production admission settings directory is not protected")
        yield fd
    finally:
        os.close(fd)


def read():
    """Return the local UUID, or None if absent. Invalid/untrusted files raise OSError."""
    try:
        with _folder() as folder:
            fd = safe_fs.open_file(folder, config.PRINT_ADMISSION_ANCHOR, os.O_RDONLY)
            with os.fdopen(fd, "rb") as stream:
                found = os.fstat(stream.fileno())
                if found.st_uid != _trusted_owner() or stat.S_IMODE(found.st_mode) not in (0o600, 0o640):
                    raise PermissionError("production admission anchor is not protected")
                raw = stream.read(38)
    except FileNotFoundError:
        return None
    try:
        value = UUID(raw.decode("ascii").strip())
        if value.version != 4 or raw != (str(value) + "\n").encode("ascii"):
            raise ValueError
        return value
    except (UnicodeError, ValueError) as exc:
        raise OSError("invalid production admission anchor") from exc


def rotate():
    """Atomically install and sync a new host epoch. A restore never supplies its value."""
    if os.name != "posix" or os.geteuid() != _trusted_owner():
        raise PermissionError("changing the production admission epoch requires root")
    value = uuid4()
    name = config.PRINT_ADMISSION_ANCHOR
    tmp = name + "." + uuid4().hex + ".tmp"
    with _folder() as folder:
        fd = safe_fs.open_file(folder, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write((str(value) + "\n").encode("ascii"))
                file.flush()
                perms.apply("etc/" + name, file.fileno())
                os.fsync(file.fileno())
            safe_fs.replace(folder, tmp, name)
            syncfd = safe_fs.reopen_dir(folder)
            try:
                os.fsync(syncfd)
            finally:
                os.close(syncfd)
        finally:
            try:
                os.unlink(tmp, dir_fd=folder)
            except FileNotFoundError:
                pass
    return value


def prepare(cur, *, recover=False):
    """Inside an owner transaction, provision a fresh installation or explicitly fence recovery."""
    if os.name != "posix" or os.geteuid() != _trusted_owner():
        raise PermissionError("changing the production admission epoch requires root")
    cur.execute("SELECT admission_epoch,admission_open,recovery_hold FROM production.control WHERE singleton FOR UPDATE")
    mirror, opened, held = cur.fetchone()
    if not recover:
        local = read()
        if local is not None and mirror == local:
            return local
        if local is not None or mirror is not None or opened or held:
            raise PermissionError("admission epoch requires guarded recovery")
    value = rotate()
    cur.execute("UPDATE production.control SET admission_epoch=%s,admission_open=false,recovery_hold=%s WHERE singleton",
                (value, held or recover))
    if recover:
        _hold_work(cur)
    return value


def open_intake(cur):
    """Open only a locally provisioned, disarmed host that has no recovery hold."""
    epoch = prepare(cur)
    cur.execute("UPDATE production.control SET admission_open=true WHERE singleton "
                "AND admission_epoch=%s AND NOT recovery_hold RETURNING admission_epoch", (epoch,))
    if cur.fetchone() is None:
        raise PermissionError("manual intake remains closed during recovery")


def close_intake(cur):
    """Close manual job intake while leaving recovery_hold unchanged."""
    cur.execute("UPDATE production.control SET admission_open=false WHERE singleton")


def clear_recovery_hold(cur, *, evidence: str):
    """Root-only clearance of production.control.recovery_hold once all uncertain work is resolved."""
    if os.name != "posix" or os.geteuid() != _trusted_owner():
        raise PermissionError("clearing the production recovery hold requires root")
    if not isinstance(evidence, str):
        raise ValueError("recovery clearance evidence must be a string")
    cleaned = evidence.strip()
    if not cleaned or len(cleaned) > 512:
        raise ValueError("recovery clearance evidence must be 1..512 non-blank characters")
    try:
        local = read()
    except OSError as exc:
        raise PermissionError("production admission anchor is invalid or unreadable") from exc
    if local is None:
        raise PermissionError("production admission anchor is missing")
    cur.execute("SELECT admission_epoch,admission_open,recovery_hold FROM production.control WHERE singleton FOR UPDATE")
    row = cur.fetchone()
    if row is None:
        raise PermissionError("production control row is missing")
    mirror, opened, held = row
    if mirror is None or local != mirror:
        raise PermissionError("production admission anchor does not match database epoch")
    if not held or opened:
        raise PermissionError("recovery hold can only be cleared when recovery_hold is active and intake is closed")
    for tbl in ("attempt", "command_intent", "execution_claim", "material_reservation", "work_guard"):
        cur.execute(f"SELECT to_regclass('production.{tbl}') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute(f"SELECT EXISTS (SELECT 1 FROM production.{tbl} WHERE state='uncertain')")
            if cur.fetchone()[0]:
                raise PermissionError(f"cannot clear recovery hold while uncertain rows remain in production.{tbl}")
    cur.execute("UPDATE production.control SET recovery_hold=false WHERE singleton")
    production_control.record_recovery_hold_cleared(cur, f"clear_recovery_hold:{uuid4().hex}", cleaned)


def _hold_work(cur):
    cur.execute("UPDATE production.control SET event_epoch=gen_random_uuid(),last_sequence=0 WHERE singleton")
    cur.execute("UPDATE production.readiness SET invalidated_at=clock_timestamp() "
                "WHERE consumed_at IS NULL AND invalidated_at IS NULL")
    cur.execute("SELECT to_regprocedure('production.fence_managed_recovery()') IS NOT NULL,"
                "EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='production.job'::regclass "
                "AND attname='request_payload' AND NOT attisdropped)")
    has_fence, managed_schema = cur.fetchone()
    if managed_schema and not has_fence:
        raise OSError("the installed job recovery guard is missing")
    legacy_command = legacy_attempt = legacy_plate = ""
    if managed_schema:
        cur.execute("SELECT production.fence_managed_recovery()")
        legacy_command = (" AND EXISTS (SELECT 1 FROM production.attempt a JOIN production.plate p USING(plate_id) "
                          "JOIN production.job j USING(job_id) WHERE a.attempt_id=i.attempt_id AND j.request_payload IS NULL)")
        legacy_attempt = (" AND EXISTS (SELECT 1 FROM production.plate p JOIN production.job j USING(job_id) "
                          "WHERE p.plate_id=a.plate_id AND j.request_payload IS NULL)")
        legacy_plate = " AND EXISTS (SELECT 1 FROM production.job j WHERE j.job_id=p.job_id AND j.request_payload IS NULL)"
    cur.execute("UPDATE production.command_intent i SET state=CASE WHEN i.state IN ('pending','claimed') "
                "AND EXISTS (SELECT 1 FROM production.command_outbox o WHERE o.command_id=i.command_id "
                "AND o.send_admitted_at IS NULL AND o.acknowledged_at IS NULL) THEN 'cancelled' ELSE 'uncertain' END "
                "WHERE i.state IN ('pending','claimed','send_admitted','acknowledged')" + legacy_command)
    cur.execute("UPDATE production.command_outbox SET lease_until=NULL,lease_owner=NULL "
                "WHERE lease_until IS NOT NULL OR lease_owner IS NOT NULL")
    cur.execute("UPDATE production.execution_claim SET state='uncertain' WHERE state='active'")
    cur.execute("UPDATE production.material_reservation SET state='uncertain' WHERE state='held'")
    cur.execute("UPDATE production.attempt a SET state='uncertain',revision=revision+1 "
                "WHERE state IN ('staging','staged','starting','running','paused')" + legacy_attempt)
    cur.execute("UPDATE production.plate p SET state='held',revision=revision+1 "
                "WHERE state IN ('queued','assigned','executing')" + legacy_plate)
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='production.printer_guard'::regclass "
        "AND attname='ready_snapshot' AND NOT attisdropped)"
    )
    if cur.fetchone()[0]:
        cur.execute(
            "UPDATE production.printer_guard "
            "SET ready_snapshot=NULL,ready_session=NULL,ready_sample=NULL,ready_report=NULL,idle_epoch=idle_epoch+1"
        )
    cur.execute("SELECT to_regclass('production.work_guard') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("UPDATE production.work_guard SET state='uncertain' WHERE state='active'")


def restored(cur, *, serving_host):
    """A different target of a drill can never affect the active installation."""
    cur.execute("UPDATE production.control SET admission_open=false,recovery_hold=true,admission_epoch=NULL WHERE singleton")
    if serving_host:
        prepare(cur, recover=True)
    else:
        _hold_work(cur)


def provision_command(args):
    from ... import output
    from ...cli import context
    from ...enterprise.store import StoreError, admin_ops
    from . import service

    if not context._require_root():
        return 1
    if args.recover and args.open_intake:
        output.error("Recovery and opening manual intake are separate operations.")
        return 1
    from ...modules import ModuleError

    try:
        service.require_capability("manual_execution")
    except ModuleError as exc:
        if str(exc) != "print management is draining":
            raise
        output.error(f"Print management is draining. End the drain first: {service.END_DRAIN_COMMAND}")
        return 1
    try:
        with admin_ops.open_owner_connection() as conn, conn.cursor() as cur:
            if args.open_intake:
                open_intake(cur)
            else:
                prepare(cur, recover=args.recover)
    except OSError as exc:
        output.error(str(exc))
        return 1
    except StoreError:
        output.error("The Enterprise owner connection is unavailable or a restore is pending.")
        return 1
    if args.open_intake:
        output.out("Manual job intake is open.")
    else:
        output.out("Admission recovery hold is active." if args.recover else "Local admission epoch verified.")
    return 0
