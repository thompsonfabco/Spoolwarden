"""Bounded quarantine uploads and immutable, scoped artifact publication."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import threading
from uuid import UUID

from ... import config, moved_store
from ...datastore_mode import guard_store
from ...enterprise import store
from ...enterprise.store.errors import StoreBusy, StoreUnavailable
from ...enterprise.store.repos import production_uploads as uploads
from . import artifact_parser, artifact_snapshot, service
from .companion import auth as companion_auth


CHUNK_BYTES = 1024 * 1024  # Maximum buffered request chunk and hash read size.
MAX_BYTES = 512 * CHUNK_BYTES  # Default maximum declared artifact size.
_PUBLISH_BASE = 5  # Seconds every publish statement gets: the service role's own statement limit.
# Measured on a Hub in a virtual machine: a 90 MB file was refused at 10 s on a slow disk and finalized in 11 s on
# another run. 2 MiB a second gives that file 48 s, over four times the measured time.
_PUBLISH_BYTES_PER_SECOND = 2 * CHUNK_BYTES  # One further second for each this many bytes, or part, to copy.
_PUBLISH_CEILING = 300  # Most seconds one publish statement gets: the largest file (512 MiB) needs 261.
_TIMED_OUT = ("This Hub did not finish checking the file in time, probably because it was busy. Send it again later. "
              "If this keeps happening, split it into smaller print files.")  # Words for a check out of wall time.
_PUBLISH_LATE = ("This Hub did not save the file in time, probably because it was busy. Send it again later. "
                 "If this keeps happening, split it into smaller print files.")  # Words for a save out of time.
# A transaction that copies a large artifact holds one of the service's write connections for many seconds. Only so many
# do so at once in one process; the pool's other connections stay free for every other request.
_LARGE_BYTES = 32 * CHUNK_BYTES  # a file up to this size is copied within a second or so and waits for no turn
_LARGE_AT_ONCE = 2  # of the four write connections
_LARGE_WAIT = 120   # seconds one waits for its turn before it answers that the database is busy
_LARGE_TURNS = threading.BoundedSemaphore(_LARGE_AT_ONCE)  # one held for each such transaction
_SCAN_LOCK = threading.Lock()  # Advance the local scratch sweep once per batch across racing intake requests.
_scan_path = None  # The scratch directory associated with the current incremental sweep.
_scan_iter = None  # Bounded directory iterator, closed at end of scan or state-root change.


class UploadError(Exception):
    """An intake refusal with a stable public code."""

    def __init__(self, status, code, message=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message  # Words for this one refusal, where the code covers other cases too.


class PayloadDamaged(UploadError):
    """Stored bytes do not match their checksum. They are never served, parsed or published."""

    def __init__(self):
        super().__init__(503, "storage_unavailable")


def in_database():
    """True when the payloads live in PostgreSQL. The files are then not read, whatever the database answers."""
    return moved_store.in_database("O40") and moved_store.in_database("O41a")


def _write_tx(proof, callback, *, project=None):
    if sys.platform != "linux":
        raise UploadError(503, "inspection_unavailable")
    service.require_capability("manual_execution")
    if isinstance(proof, companion_auth.PrincipalProof):
        if proof.principal_kind == "service_account" and not service.capability_enabled("companion_submission"):
            raise store.PermissionDenied("companion submission disabled")
        return companion_auth.scoped_write_tx(
            proof,
            action="production.jobs.submit",
            min_level=2,
            op="submit",
            project=project,
            callback=lambda tx, _actor: callback(tx),
        )
    token, user_id = proof
    with store.get("service").write.user(token, expected_user_id=user_id) as (tx, _):
        return callback(tx)


@contextmanager
def large_turn(size):
    """For an artifact of `size` bytes: wait for a turn to copy a large one whole. Taken before the transaction opens,
    so a waiter holds no connection."""
    if size <= _LARGE_BYTES:
        yield
        return
    if not _LARGE_TURNS.acquire(timeout=_LARGE_WAIT):
        raise StoreBusy()
    try:
        yield
    finally:
        _LARGE_TURNS.release()


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _directories():
    root = config.paths().state
    parent = root / "production"
    quarantine, objects = parent / "quarantine", parent / "artifacts"
    guard_store("O40", objects, backend="file")
    guard_store("O41a", quarantine, backend="file")
    _private_dirs(root, parent, quarantine, objects)
    return quarantine, objects


def _scratch_dir():
    """Local parser and reader scratch of the database mode (the quarantine folder): nothing in it is authority."""
    root = config.paths().state
    parent = root / "production"
    _private_dirs(root, parent, parent / "quarantine")
    return parent / "quarantine"


def _private_dirs(root, *directories):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in directories:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            _sync_dir(directory.parent)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022:
            raise UploadError(503, "storage_unavailable")


def _locked(tx, upload_id):
    row = uploads.locked(tx, upload_id)
    if not row:
        raise UploadError(404, "not_found")
    return row


def _reply(upload_id, offset, state, artifact_id=None, disposition=None):
    result = {"upload_id": str(upload_id), "offset": offset, "state": state}
    if artifact_id:
        result.update(artifact_id=str(artifact_id), disposition=disposition)
    return result


def _stream(path, writable=False):
    fd = os.open(path, (os.O_RDWR if writable else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise UploadError(503, "storage_unavailable")
    return os.fdopen(fd, "r+b" if writable else "rb")


def _checksum(stream):
    digest = hashlib.sha256()
    stream.seek(0)
    for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
        digest.update(chunk)
    stream.seek(0)
    return digest.hexdigest()


def _reap_one(upload_id, quarantine, objects, *, locked: bool = False, sweeping: bool = False):
    """`sweeping`: never wait for an upload in work; what is held is left for a later sweep."""
    guard_store("O41a", quarantine, backend="file")
    guard_store("O40", objects, backend="file")
    # The same digest lock protects object promotion. Only discard a newly linked orphan of this scratch inode.
    wait = {"wait": False} if sweeping else {}
    with nullcontext() if locked else artifact_snapshot.snapshot_lock(config.paths().state, **wait) as held:
        if sweeping and not held:
            return
        with store.get("service").write.task("production_artifact_seal") as tx:
            if sweeping and not uploads.claim(tx, upload_id):
                return
            path = quarantine / str(upload_id)
            outcome = uploads.reap(tx, upload_id, path.exists())
            if not outcome:
                return
            guard_store("O41a", quarantine, backend="file")
            guard_store("O40", objects, backend="file")
            if outcome[1]:
                obj = objects / outcome[1]
                try:
                    same = os.path.samestat(path.lstat(), obj.lstat())
                except FileNotFoundError:
                    same = False
                if same and outcome[2]:
                    return
                if same:
                    obj.unlink()
                    _sync_dir(objects)
            path.unlink(missing_ok=True)
            _sync_dir(quarantine)


def open_stored(tx, digest, size):
    """A verified, unnamed local copy of one stored blob, positioned at its start."""
    stream = tempfile.TemporaryFile(dir=_scratch_dir())
    try:
        whole, length, seq, count = hashlib.sha256(), 0, 0, 1
        while seq < count:
            row = uploads.blob_chunk(tx, digest, seq)
            if not row or hashlib.sha256(row[0]).hexdigest() != row[1]:
                raise PayloadDamaged()
            whole.update(row[0])
            stream.write(row[0])
            length, seq, count = length + len(row[0]), seq + 1, row[2]
        if length != size or whole.hexdigest() != digest:
            raise PayloadDamaged()
        stream.seek(0)
    except BaseException:
        stream.close()
        raise
    return stream


def _discard(upload_id, *, sweeping: bool = False):
    with store.get("service").write.task("production_artifact_seal") as tx:
        gone = (not sweeping or uploads.claim(tx, upload_id)) and uploads.discard(tx, upload_id)
    if gone:
        (_scratch_dir() / str(upload_id)).unlink(missing_ok=True)


def _sweep(quarantine, objects):
    """`objects` is None in the database mode: `quarantine` then holds only local scratch."""
    global _scan_path, _scan_iter
    with store.get("service").write.task("production_artifact_seal") as tx:
        candidates = uploads.expired(tx)
    with _SCAN_LOCK:
        if _scan_path != quarantine and _scan_iter is not None:
            _scan_iter.close()
            _scan_iter = None
        if objects is not None:
            guard_store("O41a", quarantine, backend="file")
        if _scan_iter is None:
            _scan_path = quarantine
            _scan_iter = os.scandir(quarantine)
        for _ in range(12):
            item = next(_scan_iter, None)
            if item is None:
                _scan_iter.close()
                _scan_iter = None
                break
            try:
                ident = UUID(item.name)
            except ValueError:
                continue
            if str(ident) == item.name:
                candidates.append(ident)
    for ident in dict.fromkeys(candidates):
        if objects is None:
            _discard(ident, sweeping=True)
        else:
            _reap_one(ident, quarantine, objects, sweeping=True)


def sweep_expired():
    """Bounded maintenance for a locally enabled manual profile, including its drain period."""
    if sys.platform != "linux":
        return
    cfg = config.load()
    if not service.capability_enabled("manual_execution", cfg, during_drain=True):
        return
    database = in_database()
    # In the database mode, expired uploads are there whether or not this host has ever made the scratch folder.
    if not database and not (config.paths().state / "production" / "quarantine").is_dir():
        return
    service.require_capability("core", during_drain=True)
    _sweep(*((_scratch_dir(), None) if database else _directories()))


def create(proof, *, size, sha256, filename, project=""):
    if (type(size) is not int or not 1 <= size <= MAX_BYTES or not isinstance(sha256, str)
            or not re.fullmatch("[a-f0-9]{64}", sha256) or not isinstance(filename, str)
            or not 1 <= len(filename) <= 200 or not filename.isprintable() or "/" in filename or chr(92) in filename
            or Path(filename).suffix.lower() not in {".gcode", ".3mf"}
            or not isinstance(project, str) or len(project) > 160):
        raise UploadError(422, "invalid_declaration")

    def _check_budget(tx):
        if not uploads.guard(tx, "budget"):
            raise UploadError(403, "denied")

    _write_tx(proof, _check_budget, project=project)
    database = in_database()
    quarantine, objects = (_scratch_dir(), None) if database else _directories()
    # Recover expired disk space before reserving, so a failed cleanup never loses an already-committed upload ID.
    _sweep(quarantine, objects)

    def _reserve(tx):
        if not uploads.guard(tx, "budget"):
            raise UploadError(403, "denied")
        if not database:
            guard_store("O41a", quarantine, backend="file")
        reserved = uploads.reserve(tx, size, sha256, filename, project, shutil.disk_usage(quarantine).free)
        if not reserved:
            raise UploadError(403, "denied")
        if reserved[0] == "quota":
            raise UploadError(429, "upload_quota")
        ident = reserved[1]
        if database:
            return ident
        # A concurrent sweep must wait until the row is visible before deciding this UUID is an orphan.
        if not uploads.guard(tx, "scratch", ident):
            raise UploadError(409, "upload_closed")
        guard_store("O41a", quarantine, backend="file")
        fd = os.open(quarantine / str(ident), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        _sync_dir(quarantine)
        return ident

    ident = _write_tx(proof, _reserve, project=project)
    return _reply(ident, 0, "open")


def append(proof, upload_id, *, offset, data):
    if type(offset) is not int or offset < 0 or not isinstance(data, bytes) or not 1 <= len(data) <= CHUNK_BYTES:
        raise UploadError(422, "invalid_chunk")

    def _append(tx):
        row = _locked(tx, upload_id)
        if row["state"] != "open" or offset != row["received"] or offset+len(data) > row["byte_length"]:
            raise UploadError(409, "offset_conflict")
        if in_database():
            if not uploads.put_chunk(tx, upload_id, offset, data):
                raise UploadError(409, "offset_conflict")
            return
        quarantine, _ = _directories()
        guard_store("O41a", quarantine, backend="file")
        with _stream(quarantine / str(upload_id), writable=True) as output:
            if os.fstat(output.fileno()).st_size < offset:
                raise UploadError(503, "storage_unavailable")
            # A failed DB commit can leave a durable suffix. The committed offset identifies the writable prefix.
            output.truncate(offset)
            output.seek(offset)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if not uploads.advance(tx, upload_id, offset, len(data)):
            raise UploadError(409, "offset_conflict")

    _write_tx(proof, _append)
    return _reply(upload_id, offset+len(data), "open")


def cancel(proof, upload_id):
    database = in_database()
    quarantine, objects = (None, None) if database else _directories()

    def _cancel(tx):
        row = _locked(tx, upload_id)
        if not uploads.cancel(tx, upload_id):
            raise UploadError(409, "upload_closed")
        return row

    row = _write_tx(proof, _cancel)
    if database:
        _discard(upload_id)
    else:
        _reap_one(upload_id, quarantine, objects)
    return _reply(upload_id, row["received"], "cancelled")


def _publish(tx, upload_id, path, objects, digest, stream):
    if not uploads.guard(tx, "blob", upload_id):
        raise UploadError(409, "upload_closed")
    guard_store("O40", objects, backend="file")
    guard_store("O41a", path.parent, backend="file")
    # A hard link is atomic, never overwrites an existing digest, and keeps data on the same filesystem.
    os.fchmod(stream.fileno(), 0o400)
    os.fsync(stream.fileno())
    try:
        os.link(path, objects / digest, follow_symlinks=False)
    except FileExistsError:
        with _stream(objects / digest) as existing:
            if _checksum(existing) != digest:
                raise UploadError(503, "storage_unavailable")
    _sync_dir(objects)


@contextmanager
def _inspection_slot(stream, quarantine, *, files=True):
    try:
        import fcntl
    except ImportError as exc:
        raise UploadError(503, "inspection_unavailable") from exc

    # Independent Hub processes share these flock locks. Process exit releases them without stale lease cleanup.
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise UploadError(409, "inspection_in_progress") from None
    slot = None
    try:
        for index in range(4):
            if files:
                guard_store("O41a", quarantine, backend="file")
            fd = os.open(quarantine / f".parser-slot-{index}", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except BaseException:
                os.close(fd)
                raise
            slot = fd
            break
        if slot is None:
            raise UploadError(429, "inspection_busy")
        yield
    finally:
        if slot is not None:
            os.close(slot)
        fcntl.flock(stream, fcntl.LOCK_UN)


def _ready(row, upload_id):
    if row["state"] == "finalized":
        return _reply(upload_id, row["received"], "finalized", row["artifact_id"], row["disposition"])
    if row["state"] == "rejected":
        raise UploadError(422, "artifact_rejected")
    if row["state"] not in {"open", "verified"} or row["received"] != row["byte_length"]:
        raise UploadError(409, "upload_incomplete")


def _unchecked(exc):
    """The refusal when the check could not run to a verdict. The upload stays open."""
    late = isinstance(exc, artifact_parser.InspectionTimedOut)
    return UploadError(503, "inspection_unavailable", _TIMED_OUT if late else None)


def _publish_seconds(size):
    """Statement time for copying an upload into its blob: more for a larger file, never more than the ceiling."""
    return min(_PUBLISH_CEILING, _PUBLISH_BASE - (-size // _PUBLISH_BYTES_PER_SECOND))


def _admit(proof, upload_id, row, manifest, release, refusal):
    """Attest the parser verdict and commit the artifact; `release` removes what the upload no longer needs.

    Without a manifest the upload is closed for good and `refusal` is the code the sender gets."""
    manifest_hash = None
    if manifest is not None:
        manifest_hash = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with store.get("service").write.task("production_artifact_seal") as tx:
        attested = uploads.attest(tx, upload_id, row["digest"], manifest, manifest_hash)
    if manifest is None and attested:
        release()
        raise UploadError(422, refusal)
    # Recheck the session, grant, project membership and activation after parser work and immediately before admission.

    def _commit_tx(tx):
        artifact_id = uploads.commit(tx, upload_id)
        committed = _locked(tx, upload_id) if artifact_id is not None else None
        return artifact_id, committed

    artifact_id, committed = _write_tx(proof, _commit_tx)
    if artifact_id is None:
        release()
        raise UploadError(409, "upload_closed")
    release()
    return _reply(upload_id, row["received"], "finalized", artifact_id, committed["disposition"])


def _finalize_database(proof, upload_id):
    def _begin(tx):
        row = _locked(tx, upload_id)
        return _ready(row, upload_id), row

    previous, row = _write_tx(proof, _begin)
    if previous:
        return previous
    quarantine = _scratch_dir()
    path = quarantine / str(upload_id)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    # The flock on the scratch file and the parser slots exclude a second parser on this host, as for the files.
    with os.fdopen(fd, "r+b") as scratch, _inspection_slot(scratch, quarantine, files=False):
        def _copy(tx):
            done = _ready(_locked(tx, upload_id), upload_id)
            if done:
                return done
            scratch.seek(0)
            scratch.truncate()
            offset = 0
            while offset < row["byte_length"]:
                piece = uploads.read_chunk(tx, upload_id, offset)
                if not piece or hashlib.sha256(piece[0]).hexdigest() != piece[1]:
                    raise PayloadDamaged()
                scratch.write(piece[0])
                offset += len(piece[0])
            scratch.flush()
            return None

        with large_turn(row["byte_length"]):
            previous = _write_tx(proof, _copy)
        if previous:
            path.unlink(missing_ok=True)
            return previous
        manifest, refusal = None, "artifact_rejected"
        with _stream(path) as stream:
            if os.fstat(stream.fileno()).st_size == row["byte_length"] and _checksum(stream) == row["digest"]:
                try:
                    manifest = artifact_parser.inspect_file(stream, row["filename"])
                except artifact_parser.InspectionTooLarge:
                    refusal = "inspection_too_large"  # Final: a new try is a new upload.
                except artifact_parser.ParserUnavailable as exc:
                    raise _unchecked(exc) from exc
                except ValueError:
                    pass

        def _publish_tx(tx):
            done = _ready(_locked(tx, upload_id), upload_id)
            if done or manifest is None:
                return done
            outcome = uploads.publish(tx, upload_id, _publish_seconds(row["byte_length"]))
            if outcome == "damaged":
                raise PayloadDamaged()
            if outcome != "published":
                raise UploadError(409, "upload_closed")
            return None

        try:
            with large_turn(row["byte_length"]):
                previous = _write_tx(proof, _publish_tx)
        except StoreUnavailable as exc:
            if exc.reason != "57014":  # query_canceled: the statement ran out of its time and stored nothing
                raise
            raise UploadError(503, "storage_unavailable", _PUBLISH_LATE) from exc
        if previous:
            return previous
        return _admit(proof, upload_id, row, manifest, lambda: _discard(upload_id), refusal)


def finalize(proof, upload_id):
    if in_database():
        return _finalize_database(proof, upload_id)

    def _begin(tx):
        row = _locked(tx, upload_id)
        previous = _ready(row, upload_id)
        if previous:
            return previous, None, None, None, None
        quarantine, objects = _directories()
        return None, row, quarantine, objects, quarantine / str(upload_id)

    previous, row, quarantine, objects, path = _write_tx(proof, _begin)
    if previous:
        return previous
    guard_store("O41a", quarantine, backend="file")
    # A complete file cannot accept any more chunks. Keep its inode open while parsing outside database locks.
    try:
        stream = _stream(path)
    except FileNotFoundError:
        previous = _write_tx(proof, lambda tx: _ready(_locked(tx, upload_id), upload_id))
        if previous:
            return previous
        raise UploadError(503, "storage_unavailable")
    manifest, refusal = None, "artifact_rejected"
    lock_cm = artifact_snapshot.snapshot_lock(config.paths().state)
    lock_entered = False
    try:
        with stream, _inspection_slot(stream, quarantine):
            info = os.fstat(stream.fileno())
            if info.st_size == row["byte_length"] and _checksum(stream) == row["digest"]:
                try:
                    manifest = artifact_parser.inspect_file(stream, row["filename"])
                except artifact_parser.InspectionTooLarge:
                    refusal = "inspection_too_large"  # Final: a new try is a new upload.
                except artifact_parser.ParserUnavailable as exc:
                    raise _unchecked(exc) from exc
                except ValueError:
                    pass
            with large_turn(row["byte_length"]):  # before the snapshot lock, so a waiter holds no backup back
                lock_cm.__enter__()
                lock_entered = True

                def _publish_tx(tx):
                    previous_inner = _ready(_locked(tx, upload_id), upload_id)
                    if previous_inner:
                        return previous_inner
                    guard_store("O41a", quarantine, backend="file")
                    guard_store("O40", objects, backend="file")
                    if not os.path.samestat(info, path.lstat()):
                        raise UploadError(503, "storage_unavailable")
                    if manifest is not None:
                        _publish(tx, upload_id, path, objects, row["digest"], stream)
                    return None

                previous = _write_tx(proof, _publish_tx)
            if previous:
                return previous
        return _admit(proof, upload_id, row, manifest,
                      lambda: _reap_one(upload_id, quarantine, objects, locked=True), refusal)
    finally:
        if lock_entered:
            lock_cm.__exit__(*sys.exc_info())
