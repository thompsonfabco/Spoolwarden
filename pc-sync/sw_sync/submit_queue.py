"""Opt-in offline submission queue and explicit folder watcher for companion CLI."""
from __future__ import annotations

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
WATCH_RETRY_SECONDS = 60.0  # wait after the first failed try of a file; each further one waits twice as long
WATCH_RETRY_MAX_SECONDS = 3600.0  # longest wait between two tries of a file
WATCH_GIVE_UP_SECONDS = 86400.0  # after this long without success a file is left until the watch starts again


class ConfirmationRequired(Exception):
    """Raised when a file or target change requires explicit user confirmation."""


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
) -> submit_store.SubmitRecord:
    """Stage an artifact for offline-resilient submission with duplicate suppression and change confirmation."""
    src = Path(file_path)
    if not win_long_path(src).is_file():
        raise FileNotFoundError(f"artifact not found: {src}")
    dest, dest_kind = _resolve_destination(destination, pool_id=pool_id, printer_id=printer_id)
    sha256_hex, size_bytes = submit_store.sha256_file(src)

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
        p_id, pr_id = _destination_args(dest, pool_id=pool_id, printer_id=printer_id)
        # What can be known without the file is asked before it is sent.
        submit_store.check_room(dirs, size_bytes, max_items, max_bytes)
        sc.check_destination(project_id=project_id, pool_id=p_id, printer_id=pr_id)
        fin = sc.upload_file(src, sha256=sha256_hex, project=project_id, remember=dirs)
        artifact_id = client.hub_text(fin.get("artifact_id") or "")
        if not artifact_id:
            raise client.ApiError(200, "bad_response", "missing artifact_id after upload finalize")
        ctx_resp = sc.create_admission_context(artifact_id, project_id=project_id, pool_id=p_id, printer_id=pr_id)
        context_id, epoch, key, issued_at = _extract_context_fields(ctx_resp, now=now)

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
        now=now,
    )
    if artifact_id:
        rec = submit_store.update_record(
            dirs,
            rec.queue_id,
            lambda r: setattr(r, "artifact_id", artifact_id),
            now=now,
        )
        submit_store.drop_upload(dirs, sha256_hex, project_id)
    return rec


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
            fin = sc.upload_file(staged, sha256=rec.artifact_sha256, project=rec.project_id, remember=dirs)
            artifact_id = client.hub_text(fin.get("artifact_id") or "")
            if not artifact_id:
                raise client.ApiError(200, "bad_response", "missing artifact_id after upload finalize")

            def _mark_uploaded(r: submit_store.SubmitRecord) -> None:
                r.artifact_id = artifact_id
                r.status = "uploaded"

            rec = submit_store.update_record(dirs, queue_id, _mark_uploaded, now=now)
            submit_store.drop_upload(dirs, rec.artifact_sha256, rec.project_id)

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

        return submit_store.update_record(dirs, queue_id, _mark_submitted, now=now)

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
    for rec in submit_store.list_records(dirs):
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
    staged = Path(old.staged_path)
    if not win_long_path(staged).is_file():
        raise FileNotFoundError(f"staged artifact missing for {queue_id}")

    p_id, pr_id = _destination_args(old.destination, destination_kind=old.destination_kind)
    artifact_id = old.artifact_id
    if not artifact_id:
        fin = sc.upload_file(staged, sha256=old.artifact_sha256, project=old.project_id)
        artifact_id = client.hub_text(fin.get("artifact_id") or "")
    ctx_resp = sc.create_admission_context(artifact_id, project_id=old.project_id, pool_id=p_id, printer_id=pr_id)
    context_id, epoch, key, issued_at = _extract_context_fields(ctx_resp, now=now)

    submit_store.update_record(
        dirs,
        queue_id,
        lambda r: setattr(r, "status", "superseded"),
        now=now,
    )
    created = submit_store.stage_submission(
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
        now=now,
    )
    return submit_store.update_record(
        dirs,
        created.queue_id,
        lambda r: setattr(r, "artifact_id", artifact_id),
        now=now,
    )


def _drop_uploads_of_gone_files(dirs: submit_store.SubmitDirs, sc: submit_client.SubmitClient, folder: Path) -> None:
    """Cancel what was begun for a file that is no longer in the watched folder; tried again later when that fails."""
    for entry in submit_store.load_uploads(dirs):
        path = Path(str(entry.get("path") or ""))
        if str(path.parent) != os.path.abspath(folder) or win_long_path(path).is_file():
            continue
        try:
            sc.discard_upload(dirs, entry)
        except (client.Offline, client.ApiError, OSError) as exc:
            if getattr(exc, "status", None) in STOPS_EVERY_FILE:
                raise


def _give_up(dirs: submit_store.SubmitDirs, sc: submit_client.SubmitClient, sha256: str, project: str) -> None:
    """Free the place a given-up file still holds at the Hub. What cannot be cancelled expires there."""
    for entry in submit_store.load_uploads(dirs):
        if (entry.get("sha256"), entry.get("project")) == (sha256, project) and not entry.get("artifact_id"):
            try:
                sc.discard_upload(dirs, entry)
            except (client.Offline, client.ApiError):
                pass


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
    A file that failed is tried again after longer waits, and left after a day."""
    watch_dir = Path(folder)
    if seen_stats is None:
        seen_stats = {}
    enqueued_digests: set[str] = {r.artifact_sha256 for r in submit_store.list_records(dirs)}
    staged_records: list[submit_store.SubmitRecord] = []
    ticks = 0
    failed: dict[tuple[Path, str], tuple[float, float, float]] = {}  # (file, digest) -> (next try, wait, first failure)
    next_tidy = 0.0  # when the uploads of files that are gone are looked at again

    while max_ticks is None or ticks < max_ticks:
        now_mono = time.monotonic()
        if win_long_path(watch_dir).is_dir():
            if now_mono >= next_tidy:
                _drop_uploads_of_gone_files(dirs, sc, watch_dir)
                next_tidy = now_mono + retry_seconds
            for entry in sorted(watch_dir / found.name for found in win_long_path(watch_dir, tree=True).iterdir()):
                if not win_long_path(entry).is_file():
                    continue
                suffix = entry.suffix.lower()
                if suffix in TEMP_SUFFIXES or suffix not in extensions:
                    continue
                sha_hex = ""
                try:
                    st = win_long_path(entry).stat()
                    sig = (st.st_size, st.st_mtime_ns)
                    prev = seen_stats.get(entry)
                    if prev is None or prev[:2] != sig:
                        seen_stats[entry] = (sig[0], sig[1], now_mono)
                        continue
                    if (now_mono - prev[2]) < settle_seconds:
                        continue
                    sha_hex, _ = submit_store.sha256_file(entry)
                    if sha_hex in enqueued_digests or time.monotonic() < failed.get((entry, sha_hex), (0.0,))[0]:
                        continue
                    rec = enqueue(
                        dirs,
                        sc,
                        entry,
                        project_id=project_id,
                        destination=destination,
                        pool_id=pool_id,
                        printer_id=printer_id,
                        confirm=confirm,
                    )
                except ConfirmationRequired:
                    continue
                except (client.Offline, client.ApiError, submit_store.QuotaExceeded, OSError, ValueError,
                        TypeError) as exc:
                    status = getattr(exc, "status", None)
                    if status in STOPS_EVERY_FILE:
                        raise
                    ended = time.monotonic()  # the wait counts from the end of the try
                    _due, waited, first = failed.get((entry, sha_hex), (0.0, 0.0, ended))
                    wait = min(waited * 2 or retry_seconds, WATCH_RETRY_MAX_SECONDS)
                    due = ended + wait
                    why = client.hub_text(exc) if isinstance(exc, (OSError, ValueError, TypeError)) else str(exc)
                    note = None if waited else f"{entry.name}: not queued: {why}"
                    if status in FILE_REFUSED and getattr(exc, "code", "") not in LATER_CODES:
                        due = float("inf")
                    elif ended - first >= WATCH_GIVE_UP_SECONDS:
                        due = float("inf")
                        note = (f"{entry.name}: still not queued after a day; left until the watch is started again: "
                                f"{why}")
                        _give_up(dirs, sc, sha_hex, project_id)
                    if say is not None and note:
                        say(note)
                    failed[entry, sha_hex] = (due, wait, first)
                    continue
                enqueued_digests.add(sha_hex)
                staged_records.append(rec)
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            break
        time.sleep(poll_interval)
    return staged_records
