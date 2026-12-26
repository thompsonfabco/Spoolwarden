"""Opt-in offline submission queue and explicit folder watcher for companion CLI."""
from __future__ import annotations

import contextlib
import errno
import os
import time
import uuid
from pathlib import Path
from typing import Callable

from . import client, submit_client, submit_store
from .store import win_long_path

DEFAULT_WATCH_EXTENSIONS = frozenset({".gcode", ".bgcode", ".3mf"})  # supported printable artifact suffixes
TEMP_SUFFIXES = frozenset({".tmp", ".part", ".crdownload", ".swp"})  # in-progress export suffixes skipped by watcher
STOPS_EVERY_FILE = (401, 403)  # sign-in lost, pairing or device revoked, not allowed: the watcher ends
FILE_REFUSED = (400, 413, 422)  # the Hub refuses this content: the watcher does not send it again
LATER_CODES = ("inspection_too_large",)  # among FILE_REFUSED's statuses, the codes where a later try may work
NAME_CODES = ("invalid_declaration",)  # refusals about the file's name: another name may send the same content
WATCH_RETRY_SECONDS = 60.0  # wait after the first failed try of a file; each further one waits twice as long
WATCH_RETRY_MAX_SECONDS = 3600.0  # longest wait between two tries of a file
ONCE_ROUND_SECONDS = 0.6  # pause between the two rounds of `watch --once`: longer than a file takes to settle
WATCH_GIVE_UP_TRIES = 30  # after this many failed tries in a row (about a day of trying) a content is left
UNASKED_SECONDS = 86400.0  # an upload nobody asked for this long is cancelled and forgotten
TOUCH_SECONDS = 600.0  # how stale an upload's "asked" time gets before it is written again
CANCELS_PER_ROUND = 4  # unasked uploads cancelled in one tidy round
FILE_FAULTS = (400, 409, 413, 422)  # statuses that speak about the file; only such a try counts towards giving up
NO_ROOM_ERRNOS = (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))  # a full disk is not the file's fault
NO_ROOM_WINERRORS = (39, 112)  # the same on Windows


class ConfirmationRequired(Exception):
    """Raised when a file or target change requires explicit user confirmation."""


class WatchNotStarted(Exception):
    """The watch did not start; the text says why."""


class FileChanged(Exception):
    """The file no longer holds the content that was looked at."""


class _FolderUnread(Exception):
    """The watched folder cannot be listed."""


def _resolve_destination(
    destination: str = "hub",
    pool_id: str | None = None,
    printer_id: str | None = None,
) -> tuple[str, str]:
    """Resolve canonical (destination, destination_kind) from explicit pool/printer or destination."""
    if pool_id:
        return pool_id, "pool"
    if printer_id:
        return printer_id, "printer"
    if destination and destination != "hub":
        return destination, "pool"
    return "hub", "hub"


def _destination_args(
    destination: str,
    pool_id: str | None = None,
    printer_id: str | None = None,
    *,
    destination_kind: str | None = None,
) -> tuple[str | None, str | None]:
    if pool_id:
        return pool_id, None
    if printer_id:
        return None, printer_id
    if destination and destination != "hub":
        if destination_kind == "printer":
            return None, destination
        return destination, None
    return None, None


def _extract_context_fields(ctx_resp: dict, *, now: float | None = None) -> tuple[str, str, str, str]:
    context_id = client.hub_text(ctx_resp.get("admission_context_id") or ctx_resp.get("context_id") or "")
    epoch = client.hub_text(ctx_resp.get("admission_epoch") or ctx_resp.get("epoch") or "")
    key = client.hub_text(ctx_resp.get("idempotency_key") or uuid.uuid4())
    issued_at = (
        submit_store.utc_now_iso(now)
        if now is not None
        else client.hub_text(ctx_resp.get("context_issued_at") or ctx_resp.get("issued_at")
                             or submit_store.utc_now_iso())
    )
    if not context_id or not epoch:
        raise client.ApiError(200, "bad_response", "missing admission_context_id or admission_epoch")
    return context_id, epoch, key, issued_at


def _find_duplicate_or_conflict(
    records: list[submit_store.SubmitRecord],
    *,
    filename: str,
    artifact_sha256: str,
    project_id: str,
    destination: str,
) -> tuple[submit_store.SubmitRecord | None, str | None]:
    active = [r for r in records if r.status not in ("submitted", "superseded")]
    for rec in active:
        if (
            rec.artifact_sha256 == artifact_sha256
            and rec.project_id == project_id
            and rec.destination == destination
        ):
            return rec, None
    for rec in active:
        if rec.filename == filename and rec.destination == destination and rec.artifact_sha256 != artifact_sha256:
            return None, f"staged file '{filename}' changed content for destination '{destination}'"
        if rec.artifact_sha256 == artifact_sha256 and rec.destination != destination:
            return None, f"artifact '{filename}' is already queued for '{rec.destination}' instead of '{destination}'"
    return None, None


def enqueue(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient | None,
    file_path: Path,
    *,
    project_id: str = "",
    destination: str = "hub",
    pool_id: str | None = None,
    printer_id: str | None = None,
    context: dict | None = None,
    confirm: bool = False,
    confirm_change: Callable[[str], bool] | None = None,
    max_items: int = submit_store.DEFAULT_QUEUE_MAX_ITEMS,
    max_bytes: int = submit_store.DEFAULT_QUEUE_MAX_BYTES,
    now: float | None = None,
    watching: bool = False,
    looked_at: str = "",
    folder: str = "",
) -> submit_store.SubmitRecord:
    """Stage an artifact for offline-resilient submission with duplicate suppression and change confirmation."""
    src = Path(file_path)
    if not win_long_path(src).is_file():
        raise FileNotFoundError(f"artifact not found: {src}")
    dest, dest_kind = _resolve_destination(destination, pool_id=pool_id, printer_id=printer_id)
    sha256_hex, size_bytes = submit_store.sha256_file(src)
    if looked_at and sha256_hex != looked_at:
        raise FileChanged(src.name)
    lock = (contextlib.nullcontext() if sc is None else  # held from the look for a duplicate to the written item
            submit_store.content_lock(dirs, sc.account_key(), sha256_hex, project_id))
    with lock:
        submit_store.drop_used_uploads(dirs)
        if watching:  # a watch orders a content once, whatever became of the item; only a person orders it again
            for rec in submit_store.list_records(dirs):
                if (rec.artifact_sha256, rec.project_id, rec.destination) == (sha256_hex, project_id, dest):
                    return rec
        return _enqueue_locked(dirs, sc, src, sha256_hex, size_bytes, project_id=project_id, dest=dest,
                               dest_kind=dest_kind, context=context, confirm=confirm, confirm_change=confirm_change,
                               max_items=max_items, max_bytes=max_bytes, now=now, folder=folder)


def _enqueue_locked(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient | None,
    src: Path,
    sha256_hex: str,
    size_bytes: int,
    *,
    project_id: str,
    dest: str,
    dest_kind: str,
    context: dict | None,
    confirm: bool,
    confirm_change: Callable[[str], bool] | None,
    max_items: int,
    max_bytes: int,
    now: float | None,
    folder: str,
) -> submit_store.SubmitRecord:
    """enqueue's work; the caller holds the content's lock."""
    existing, conflict_reason = _find_duplicate_or_conflict(
        submit_store.list_records(dirs),
        filename=src.name,
        artifact_sha256=sha256_hex,
        project_id=project_id,
        destination=dest,
    )
    if existing is not None:
        return existing
    if conflict_reason is not None and not confirm:
        if confirm_change is None or not confirm_change(conflict_reason):
            raise ConfirmationRequired(conflict_reason)

    artifact_id: str | None = None
    if context is not None:
        context_id, epoch, key, issued_at = _extract_context_fields(context, now=now)
        artifact_id = context.get("artifact_id")
    else:
        if sc is None:
            raise ValueError("either a SubmitClient or pre-issued admission context is required")
        submit_store.check_room(dirs, size_bytes, max_items, max_bytes)  # asked before the file is sent
        fin = sc.upload_file(src, sha256=sha256_hex, project=project_id, remember=dirs)
        artifact_id = client.hub_text(fin.get("artifact_id") or "")
        if not artifact_id:
            raise client.ApiError(200, "bad_response", "missing artifact_id after upload finalize")
        context_id, epoch, key, issued_at = _context_for(dirs, sc, sha256_hex, project_id, dest, dest_kind,
                                                         artifact_id, now=now, folder=folder)

    rec = submit_store.stage_submission(
        dirs,
        src,
        artifact_sha256=sha256_hex,
        size_bytes=size_bytes,
        idempotency_key=key,
        admission_context_id=context_id,
        admission_epoch=epoch,
        context_issued_at=issued_at,
        project_id=project_id,
        destination=dest,
        destination_kind=dest_kind,
        max_items=max_items,
        max_bytes=max_bytes,
        artifact_id=artifact_id,
        now=now,
        once=True,
    )
    if context is None:
        submit_store.drop_upload(dirs, sc.account_key(), sha256_hex, project_id)
    return rec


def _context_for(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient,
    sha256: str,
    project: str,
    dest: str,
    dest_kind: str,
    artifact_id: str,
    *,
    now: float | None = None,
    folder: str = "",
) -> tuple[str, str, str, str]:
    """The admission context of a stored upload: made once, kept in its row and used again.

    A Hub that does not take the submission marks the row `refused` for this destination, and in the same write for
    the watched folder that asked."""
    account, where = sc.account_key(), f"{dest_kind}:{dest}"
    row = submit_store.find_upload(dirs, account, sha256, project) or {
        "account": account, "sha256": sha256, "project": project, "upload_id": "", "offset": 0,
        "artifact_id": artifact_id, "made": submit_store.wall(), "asked": submit_store.wall()}
    kept = row.get("context")
    kept = kept if isinstance(kept, dict) and kept.get("destination") == where else {}
    if kept.get("admission_context_id"):
        return _extract_context_fields(kept, now=now)
    key = str(kept.get("idempotency_key") or uuid.uuid4())  # written first: a lost answer is asked with it again
    submit_store.put_upload(dirs, {**row, "context": {"destination": where, "idempotency_key": key}})
    p_id, pr_id = _destination_args(dest, destination_kind=dest_kind)
    try:
        answer = sc.create_admission_context(artifact_id, project_id=project, pool_id=p_id, printer_id=pr_id,
                                             idempotency_key=key)
    except submit_client.ReconciliationRequired as exc:
        # With an id the kept key has gone stale: a new one next time. Without, the destination is not taken.
        stale = exc.reconciliation_id is not None
        submit_store.put_upload(dirs, {**row, "context": None} if stale else
                                {**row, "refused": where, "folder": row.get("folder") or folder,
                                 "context": {"destination": where, "idempotency_key": key}})
        raise
    fields = _extract_context_fields(answer, now=now)
    made = dict(zip(("admission_context_id", "admission_epoch", "idempotency_key", "context_issued_at"), fields))
    submit_store.put_upload(dirs, {**row, "refused": "", "context": {"destination": where, **made}})
    return fields


def _refusal(code: str, exc: client.ApiError) -> str:
    """A refusal as the journal keeps it. The Hub's words go inside last_error: released clients reject new fields."""
    return f"{code}: {exc.message}" if exc.message else code


def process_item(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient,
    queue_id: str,
    *,
    now: float | None = None,
) -> submit_store.SubmitRecord:
    """Process one queued submission while strictly preserving original context, epoch, and idempotency key."""
    rec = submit_store.get_record(dirs, queue_id)
    if rec is None:
        raise KeyError(f"unknown queue_id {queue_id}")
    if rec.status in ("submitted", "superseded", "reconciliation_required"):
        return rec

    try:
        overdue = "context_expired_30d" if submit_store.is_expired(rec, now=now) else ""
    except ValueError:  # an issue date that is none, as an older version may have kept it
        overdue = "context_date_unreadable"
    if overdue:
        def _mark_expired(r: submit_store.SubmitRecord) -> None:
            r.status = "reconciliation_required"
            r.last_error = overdue

        return submit_store.update_record(dirs, queue_id, _mark_expired, now=now)

    staged = Path(rec.staged_path)
    if not win_long_path(staged).is_file():
        def _mark_missing(r: submit_store.SubmitRecord) -> None:
            r.status = "failed"
            r.last_error = "staged_artifact_missing"

        return submit_store.update_record(dirs, queue_id, _mark_missing, now=now)

    try:
        artifact_id = rec.artifact_id
        if not artifact_id:
            with submit_store.content_lock(dirs, sc.account_key(), rec.artifact_sha256, rec.project_id):
                fin = sc.upload_file(staged, sha256=rec.artifact_sha256, project=rec.project_id, remember=dirs)
            artifact_id = client.hub_text(fin.get("artifact_id") or "")
            if not artifact_id:
                raise client.ApiError(200, "bad_response", "missing artifact_id after upload finalize")

            def _mark_uploaded(r: submit_store.SubmitRecord) -> None:
                r.artifact_id = artifact_id
                r.status = "uploaded"

            rec = submit_store.update_record(dirs, queue_id, _mark_uploaded, now=now)
            submit_store.drop_upload(dirs, sc.account_key(), rec.artifact_sha256, rec.project_id)

        p_id, pr_id = _destination_args(rec.destination, destination_kind=rec.destination_kind)
        resp = sc.submit_job(
            artifact_id=artifact_id,
            admission_context_id=rec.admission_context_id,
            admission_epoch=rec.admission_epoch,
            idempotency_key=rec.idempotency_key,
            project_id=rec.project_id,
            pool_id=p_id,
            printer_id=pr_id,
        )

        def _mark_submitted(r: submit_store.SubmitRecord) -> None:
            r.status = "submitted"
            r.attempts += 1
            r.last_error = None
            if resp.get("job_id"):
                r.job_id = client.hub_text(resp["job_id"])

        sent = submit_store.update_record(dirs, queue_id, _mark_submitted, now=now)
        submit_store.drop_copy(dirs, sent)
        return sent

    except submit_store.AlreadySending as exc:
        words = f"busy: {exc}"

        def _mark_busy(r: submit_store.SubmitRecord) -> None:
            r.last_error = words

        return submit_store.update_record(dirs, queue_id, _mark_busy, now=now)

    except submit_client.ReconciliationRequired as exc:
        def _mark_reconcile(r: submit_store.SubmitRecord) -> None:
            r.status = "reconciliation_required"
            r.attempts += 1
            r.reconciliation_id = None if exc.reconciliation_id is None else client.hub_text(exc.reconciliation_id)
            r.last_error = _refusal(exc.code, exc)

        return submit_store.update_record(dirs, queue_id, _mark_reconcile, now=now)

    except (client.Offline, client.CertChanged) as exc:
        def _mark_retryable(r: submit_store.SubmitRecord) -> None:
            r.attempts += 1
            r.last_error = type(exc).__name__

        return submit_store.update_record(dirs, queue_id, _mark_retryable, now=now)

    except client.ApiError as exc:
        def _mark_api_err(r: submit_store.SubmitRecord) -> None:
            r.attempts += 1
            r.last_error = _refusal(f"{exc.status}:{exc.code}", exc)
            if exc.status in (403, 422):
                r.status = "failed"

        return submit_store.update_record(dirs, queue_id, _mark_api_err, now=now)


def retry_all(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient,
    *,
    now: float | None = None,
) -> list[submit_store.SubmitRecord]:
    """Retry all pending or uploaded items without replacing original contexts or keys."""
    out: list[submit_store.SubmitRecord] = []
    records = submit_store.list_records(dirs)
    submit_store.drop_sent_copies(dirs, records)
    for rec in records:
        if rec.status in ("pending", "uploaded"):
            out.append(process_item(dirs, sc, rec.queue_id, now=now))
    return out


def _cleaned(value: object) -> object:
    """A Hub answer with every text in it cleaned."""
    if isinstance(value, dict):
        return {client.hub_text(k): _cleaned(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_cleaned(v) for v in value]
    return client.hub_text(value) if isinstance(value, str) else value


def reconcile(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient,
    queue_id: str | None = None,
) -> list[dict]:
    """Fetch Hub reconciliation state for held items without creating new orders."""
    records = submit_store.list_records(dirs)
    targets = [r for r in records if (r.queue_id == queue_id if queue_id else r.status == "reconciliation_required")]
    results: list[dict] = []
    for rec in targets:
        resp = sc.get_submission_reconciliation(
            key=rec.idempotency_key,
            project=rec.project_id or None,
        )
        results.append({"queue_id": rec.queue_id, "idempotency_key": rec.idempotency_key, "hub": _cleaned(resp)})
    return results


def _users_file(dirs: submit_store.SubmitDirs, rec: submit_store.SubmitRecord) -> str:
    """The file an item was made from. An older version's new-order recorded the queue's copy of the item before."""
    path = rec.artifact_path
    while Path(path).parent == dirs.staged_dir:
        before = submit_store.get_record(dirs, Path(path).name.partition("_")[0])
        if before is None or before.artifact_path == path:
            break
        path = before.artifact_path
    return path


def new_order(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient,
    queue_id: str,
    *,
    confirm: bool = False,
    now: float | None = None,
) -> submit_store.SubmitRecord:
    """Explicitly supersede a held submission and create a new order with a fresh context and key."""
    if not confirm:
        raise ConfirmationRequired("explicit confirmation is required to create a new order")
    old = submit_store.get_record(dirs, queue_id)
    if old is None:
        raise KeyError(f"unknown queue_id {queue_id}")
    staged, own = Path(old.staged_path), _users_file(dirs, old)
    if not win_long_path(staged).is_file():  # deleted once sent: the file it was made from does, if unchanged
        staged = Path(own)
        if not win_long_path(staged).is_file() or submit_store.sha256_file(staged)[0] != old.artifact_sha256:
            raise FileNotFoundError(f"the queue no longer keeps {old.filename}, and {own} is gone or "
                                    "changed; send the file with 'spoolwarden-sync submit FILE'")

    p_id, pr_id = _destination_args(old.destination, destination_kind=old.destination_kind)
    artifact_id = old.artifact_id
    if not artifact_id:
        with submit_store.content_lock(dirs, sc.account_key(), old.artifact_sha256, old.project_id):
            fin = sc.upload_file(staged, sha256=old.artifact_sha256, project=old.project_id)
        artifact_id = client.hub_text(fin.get("artifact_id") or "")
    ctx_resp = sc.create_admission_context(artifact_id, project_id=old.project_id, pool_id=p_id, printer_id=pr_id)
    context_id, epoch, key, issued_at = _extract_context_fields(ctx_resp, now=now)

    new = submit_store.stage_submission(
        dirs,
        staged,
        artifact_sha256=old.artifact_sha256,
        size_bytes=old.size_bytes,
        idempotency_key=key,
        admission_context_id=context_id,
        admission_epoch=epoch,
        context_issued_at=issued_at,
        project_id=old.project_id,
        destination=old.destination,
        destination_kind=old.destination_kind,
        artifact_id=artifact_id,
        now=now,
        artifact_path=own,
        replaces=queue_id,
    )
    submit_store.drop_copy(dirs, old)
    return new


def remove(dirs: submit_store.SubmitDirs, queue_id: str) -> submit_store.SubmitRecord:
    """Take an item out of the queue unless it was sent. The row stays, so a watch does not order it again."""
    def _mark_removed(r: submit_store.SubmitRecord) -> None:
        if r.status not in ("submitted", "superseded"):
            r.status = "superseded"
            r.last_error = "removed"

    rec = submit_store.update_record(dirs, queue_id, _mark_removed)
    if rec.status == "superseded" and rec.artifact_id:  # the copy goes only once the Hub has the content
        submit_store.drop_copy(dirs, rec)
    return rec


def _cancel(dirs: submit_store.SubmitDirs, sc: submit_client.SubmitClient, account: str, sha256: str, project: str,
            wanted: Callable[[dict], bool]) -> bool:
    """Cancel and forget the upload of one content, unless it is being sent just now."""
    try:
        with submit_store.content_lock(dirs, account, sha256, project):
            row = submit_store.find_upload(dirs, account, sha256, project)
            if row is None or not wanted(row):
                return False
            sc.discard_upload(dirs, row)
            return True
    except submit_store.AlreadySending:
        return False


def _expire_uploads(dirs: submit_store.SubmitDirs, sc: submit_client.SubmitClient, asked: set[str],
                    project: str) -> None:
    """Note which uploads a file still asks for; cancel a few nobody asked for in a day."""
    mine, now, cancels = (sc.account_key(), project), submit_store.wall(), 0

    def age(row: dict) -> float:
        return now - (row["asked"] if isinstance(row.get("asked"), (int, float)) else 0.0)

    for row in submit_store.load_uploads(dirs):
        account, sha256, where = row.get("account"), row.get("sha256"), row.get("project")
        if (account, where) == mine and str(sha256) in asked:
            if age(row) > TOUCH_SECONDS:
                submit_store.patch_upload(dirs, account, sha256, where, asked=now)
        elif age(row) > UNASKED_SECONDS and cancels < CANCELS_PER_ROUND:
            cancels += 1
            try:
                _cancel(dirs, sc, account, sha256, where, lambda r: age(r) > UNASKED_SECONDS)
            except (client.Offline, client.ApiError) as exc:  # tried again at a later round
                if getattr(exc, "status", None) in STOPS_EVERY_FILE:
                    raise


def _cancel_open(dirs: submit_store.SubmitDirs, sc: submit_client.SubmitClient, asked: set[str], project: str) -> int:
    """Cancel this pairing's unfinished uploads that no file asks for any more; how many places that freed."""
    freed = 0
    for row in submit_store.load_uploads(dirs):
        if ((row.get("account"), row.get("project")) != (sc.account_key(), project) or row.get("sha256") in asked
                or not row.get("upload_id") or row.get("artifact_id")):
            continue
        try:
            freed += _cancel(dirs, sc, sc.account_key(), row.get("sha256"), project,
                             lambda r: not r.get("artifact_id"))
        except (client.Offline, client.ApiError):
            pass
    return freed


def _give_up(dirs: submit_store.SubmitDirs, sc: submit_client.SubmitClient, sha256: str, project: str) -> None:
    """Free the place a given-up content still holds at the Hub. What cannot be cancelled expires there."""
    with contextlib.suppress(client.Offline, client.ApiError):
        _cancel(dirs, sc, sc.account_key(), sha256, project, lambda r: not r.get("artifact_id"))


def _files_fault(exc: Exception) -> bool:
    """True when a failed try speaks about the file itself. No answer, a Hub that is busy, failing or out of room, a
    full disk and a destination the Hub does not take are asked about again for ever."""
    if isinstance(exc, submit_client.ReconciliationRequired):
        return False
    if isinstance(exc, client.ApiError):
        return exc.status in FILE_FAULTS and exc.code != "inspection_in_progress"
    if isinstance(exc, OSError):
        return exc.errno not in NO_ROOM_ERRNOS and getattr(exc, "winerror", None) not in NO_ROOM_WINERRORS
    return isinstance(exc, (ValueError, TypeError))


def watch_folder(
    dirs: submit_store.SubmitDirs,
    sc: submit_client.SubmitClient,
    folder: Path,
    *,
    project_id: str = "",
    destination: str = "hub",
    pool_id: str | None = None,
    printer_id: str | None = None,
    extensions: frozenset[str] = DEFAULT_WATCH_EXTENSIONS,
    poll_interval: float = 0.5,
    settle_seconds: float = 0.5,
    max_ticks: int | None = None,
    confirm: bool = False,
    seen_stats: dict[Path, tuple[int, int, float]] | None = None,
    say: Callable[[str], None] | None = None,
    retry_seconds: float = WATCH_RETRY_SECONDS,
) -> list[submit_store.SubmitRecord]:
    """Watch an explicit export folder, staging files only after atomic write completion.

    A refusal of one file is told once through `say` and the watch goes on; one that stops every file is raised.
    A content that failed is tried again after longer waits; after WATCH_GIVE_UP_TRIES tries that failed for the
    file's own sake it is left. While the Hub does not take a submission to the destination, one file is its question
    and no other file is sent; when that one is refused for itself, gone or unreadable, the next one asks. A refusal
    about the name holds for that name only. Each file is sent only as it was looked at right before. Trouble with
    the queue's files or the folder is said, sends nothing and is looked at again later."""
    watch_dir = Path(folder)
    say = say or (lambda _line: None)
    dest, dest_kind = _resolve_destination(destination, pool_id=pool_id, printer_id=printer_id)
    if seen_stats is None:
        seen_stats = {}
    enqueued: set[str] = set()  # contents the journal holds
    staged_records: list[submit_store.SubmitRecord] = []
    failed: dict[str, tuple[float, float, int]] = {}  # content -> (next try, wait, tries that were the file's fault)
    told: set[str] = set()  # contents whose waiting line is said
    bad_names: set[tuple[str, str]] = set()  # (file name, content) the Hub refused for the name
    troubles: set[str] = set()  # queue-file and folder troubles already said
    hashes: dict[Path, tuple[tuple[int, ...], str]] = {}  # path -> (size, times and file number; its sha256)
    next_tidy = quiet_until = 0.0  # when unasked uploads are next looked at; when work starts again after trouble

    def question() -> dict | None:
        mine = (sc.account_key(), project_id, f"{dest_kind}:{dest}")
        here = os.path.realpath(watch_dir)  # another folder's watch keeps its own question
        return next((r for r in submit_store.load_uploads(dirs)
                     if (r.get("account"), r.get("project"), r.get("refused")) == mine
                     and r.get("folder") in (None, "", here)), None)

    def release(sha_hex: str) -> None:
        submit_store.patch_upload(dirs, sc.account_key(), sha_hex, project_id, refused="", folder="")

    def held_back(name: str) -> str:
        """Why a new version of a queued file is not queued, and what ends that."""
        older = next((r for r in submit_store.list_records(dirs) if r.status not in ("submitted", "superseded")
                      and r.filename == name and r.destination == dest), None)
        if older is None:  # sent or removed since the look
            return "this new version is queued at the next look"
        remove_it = f"'spoolwarden-sync submit-queue remove {older.queue_id}'"
        if older.status in ("failed", "reconciliation_required"):
            return (f"this new version is not queued: the older one in the queue was not taken and is not sent again. "
                    f"Remove it with {remove_it}")
        return (f"this new version waits until the one already queued is sent ('spoolwarden-sync submit-queue retry') "
                f"or removed ({remove_it})")

    def attempt(entry: Path, sha_hex: str, held: dict | None, asked: set[str]) -> None:
        """Queue one file."""
        def queue() -> submit_store.SubmitRecord:
            if not confirm:  # a name that is held back is answered without reading the file again
                existing, reason = _find_duplicate_or_conflict(
                    submit_store.list_records(dirs), filename=entry.name, artifact_sha256=sha_hex,
                    project_id=project_id, destination=dest)
                if existing is None and reason is not None:
                    raise ConfirmationRequired(reason)
            return enqueue(dirs, sc, entry, project_id=project_id, destination=destination, pool_id=pool_id,
                           printer_id=printer_id, confirm=confirm, watching=True, looked_at=sha_hex,
                           folder=os.path.realpath(watch_dir))

        try:
            try:
                record = queue()
            except client.ApiError as exc:  # the places may be held by what this PC no longer needs
                if exc.code != "upload_quota" or not _cancel_open(dirs, sc, asked, project_id):
                    raise
                record = queue()
        except ConfirmationRequired as exc:
            why = held_back(entry.name) if str(exc).startswith("staged file") else client.hub_text(exc)
            if f"{sha_hex} {why}" not in told:  # said again when the older item's fate changes
                told.add(f"{sha_hex} {why}")
                say(f"{entry.name}: {why}.")
            raise
        except submit_store.AlreadySending as exc:
            if sha_hex not in told:
                told.add(sha_hex)
                say(f"{entry.name}: {exc}.")
        except submit_store.QueueTrouble:
            raise
        except (client.Offline, client.ApiError, submit_store.QuotaExceeded, OSError, ValueError, TypeError) as exc:
            status = getattr(exc, "status", None)
            if status in STOPS_EVERY_FILE:
                raise
            ended = time.monotonic()  # the wait counts from the end of the try
            first = sha_hex not in failed
            _due, waited, tries = failed.get(sha_hex, (0.0, 0.0, 0))
            wait, tries = min(waited * 2 or retry_seconds, WATCH_RETRY_MAX_SECONDS), tries + _files_fault(exc)
            due, name = ended + wait, entry.name
            why = client.hub_text(exc) if isinstance(exc, (OSError, ValueError, TypeError)) else str(exc)
            final = status in FILE_REFUSED and getattr(exc, "code", "") not in LATER_CODES
            note = f"{name}: not queued: {why}" if first or final else None  # a giving-up is always said
            if note and not final and held is None and question() is not None:
                note += " It is kept at the Hub; no other file is sent for this destination until the Hub takes it."
            if final:
                due = float("inf")
            elif tries >= WATCH_GIVE_UP_TRIES:
                due = float("inf")
                note = f"{name}: still not queued after {tries} tries; left until the watch is started again: {why}"
                _give_up(dirs, sc, sha_hex, project_id)
            if note:
                say(note)
            if final and getattr(exc, "code", "") in NAME_CODES:  # kept against the name, not the content
                bad_names.add((name, sha_hex))
                failed.pop(sha_hex, None)
            else:
                failed[sha_hex] = (due, wait, tries)
        else:
            staged_records.append(record)
            enqueued.add(sha_hex)
            failed.pop(sha_hex, None)
            troubles.clear()

    def listed() -> list[Path] | None:
        """The folder's entries; None while there is no such folder."""
        try:
            if not win_long_path(watch_dir).is_dir():
                return None
            return sorted(watch_dir / found.name for found in win_long_path(watch_dir, tree=True).iterdir())
        except OSError as exc:
            raise _FolderUnread(f"{watch_dir}: {exc.strerror or 'it cannot be listed'}. Let this user read it.") from None

    def settled(entry: Path) -> bool:
        """True when nobody writes to the file any more: it has looked the same for settle_seconds."""
        st = win_long_path(entry).stat()
        sig, now_mono = (st.st_size, st.st_mtime_ns), time.monotonic()
        prev = seen_stats.get(entry)
        if prev is None or prev[:2] != sig:
            seen_stats[entry] = (sig[0], sig[1], now_mono)
            return False
        return (now_mono - prev[2]) >= settle_seconds

    def content(entry: Path) -> str:
        """The file's sha256, read again only when its size, its times or the file behind the name differ."""
        st = win_long_path(entry).stat()
        sig = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
        kept = hashes.get(entry)
        if kept is None or kept[0] != sig:
            kept = hashes[entry] = (sig, submit_store.sha256_file(entry)[0])
        return kept[1]

    def look() -> None:
        """One round over the folder."""
        nonlocal next_tidy
        entries = listed()
        if entries is None:
            return
        submit_store.drop_used_uploads(dirs)
        records = submit_store.list_records(dirs)
        submit_store.drop_sent_copies(dirs, records)
        enqueued.update(r.artifact_sha256 for r in records)
        files: list[tuple[Path, str]] = []  # what can be read now, with its content
        settling = False  # a file is still being written: what it asks for is not known yet
        for entry in entries:
            suffix = entry.suffix.lower()
            if suffix in TEMP_SUFFIXES or suffix not in extensions:
                continue
            try:
                if not win_long_path(entry).is_file():
                    continue
                if not settled(entry):
                    settling = True
                    continue
                sha_hex = content(entry)
                if (entry.name, sha_hex) not in bad_names:
                    files.append((entry, sha_hex))
            except OSError:  # held by another program, or just removed: it holds nobody back
                continue
        present = {sha for _entry, sha in files}
        held = question()
        if held is not None:
            asking = str(held.get("sha256"))
            if asking in present and asking not in enqueued and failed.get(asking, (0.0,))[0] != float("inf"):
                files = [f for f in files if f[1] == asking]
            elif settling:
                files = []
            else:  # refused for itself, gone or unreadable: the next file asks
                release(asking)
                held = None
        for entry, sha_hex in files:
            if (sha_hex in enqueued or time.monotonic() < failed.get(sha_hex, (0.0,))[0]
                    or (held is not None and held.get("sha256") != sha_hex)):
                continue
            try:
                quiet = settled(entry)  # again: the files before this one may have taken long to send
            except OSError:
                continue
            if not quiet:
                settling = True
                continue
            try:
                attempt(entry, sha_hex, held, present)
            except FileChanged:  # written between that look and the send
                hashes.pop(entry, None)
                settling = True
                continue
            except ConfirmationRequired:
                if held is not None:
                    release(sha_hex)
                    held = None
                continue
            held = question()
            if held is not None and not held.get("folder"):
                submit_store.patch_upload(dirs, sc.account_key(), str(held.get("sha256")), project_id,
                                          folder=os.path.realpath(watch_dir))
        if not settling and time.monotonic() >= next_tidy:
            next_tidy = time.monotonic() + retry_seconds
            _expire_uploads(dirs, sc, present, project_id)

    try:
        with submit_store.watch_lock(dirs, watch_dir, sc.account_key()):
            ticks = 0
            while max_ticks is None or ticks < max_ticks:
                if time.monotonic() >= quiet_until:
                    try:
                        look()
                    except (submit_store.QueueTrouble, _FolderUnread) as exc:
                        why = client.hub_text(exc)
                        if isinstance(exc, _FolderUnread):
                            if ticks == 0:
                                raise WatchNotStarted(f"The watch cannot start: {why}") from None
                            line = f"The folder cannot be read just now: {why}"
                        else:
                            line = f"Nothing is sent while the submit queue has trouble: {why}"
                        if why not in troubles:
                            troubles.add(why)
                            say(line)
                        quiet_until = time.monotonic() + retry_seconds
                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                time.sleep(poll_interval)
    except submit_store.WatchRunning:
        raise WatchNotStarted("Another watch is already running for this folder and pairing; this one ends.") from None
    except submit_store.QueueTrouble as exc:  # the lock itself cannot be made
        raise WatchNotStarted(f"The watch cannot start: {client.hub_text(exc)}") from None
    return staged_records
