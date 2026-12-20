"""Label Reader corrections queue CLI commands."""
from __future__ import annotations

from pathlib import Path

from .. import config, datastore_mode, modules, output, steps
from . import context


def _guard_corrections(cfg: dict) -> None:
    # A refused token store must not be reported as an unreachable reader.
    if "local_intake" in modules.enabled(cfg):
        from .. import local_reader
        datastore_mode.guard_store("S09", config.paths().etc / local_reader.TOKEN_FILE)


def _corrections_failed(e) -> int:
    output.emit({"ok": False, "error": str(e), "fix": None, "reason": e.code})
    output.error(str(e))
    return output.FAILED


def _values(item) -> str:
    return ", ".join(f"{k}: {v}" for k, v in item.items()) if isinstance(item, dict) else ""


def _show_waiting(got: dict) -> None:
    """Everything a send carries for each correction."""
    for e in got["entries"]:
        output.out(f"  {e.get('id')}  {e.get('created_at') or ''}  {_values(e.get('corrected'))}".rstrip())
        photos = e.get("photo_digests")
        read_by = "Cloud (Claude)" if e.get("source") == "cloud" else "On this Hub"
        output.out(f"    Read by {read_by}: {_values(e.get('predicted')) or 'nothing'}")
        output.out(f"    Photos: {len(photos) if isinstance(photos, list) else 'not known'}")
        note = "".join(c if c.isprintable() else " " for c in str(e.get("note") or ""))
        if note.strip():
            output.out(f"    Note: {note.strip()}")
    output.out("The package also carries the Label Reader's public key, the same in every send.")


def cmd_local_intake_corrections_list() -> int:
    from .. import reader_corrections

    cfg = config.load()
    _guard_corrections(cfg)
    try:
        got = reader_corrections.waiting(cfg)
    except reader_corrections.CorrectionsError as e:
        return _corrections_failed(e)
    output.emit({"ok": True, **{k: got[k] for k in ("opt_in", "count", "bytes", "entries", "not_queued")}, "review": got.get("review")})
    if not got["count"]:
        output.out("No corrections waiting.")
    else:
        send = "sudo spoolwarden label-reader corrections send"
        if got.get("review"):
            send += f" --reviewed {got['review']}"
        output.out(
            f"Corrections waiting: {got['count']} - {got['bytes'] / 1048576:.1f} MB. "
            f"Nothing is sent until you run: {send}"
        )
        _show_waiting(got)
    for n in got["not_queued"]:
        output.out(f"Not waiting: {n['name'] or n['record']}: the reader did not take this correction. {n['reason']}")
    return output.SUCCESS


def cmd_local_intake_corrections_remove(ids: list[str]) -> int:
    from .. import reader_corrections

    if not context._require_root():
        return output.NEEDS_SUDO
    cfg = config.load()
    rc, done, failed = output.SUCCESS, [], []
    for eid in ids:
        _guard_corrections(cfg)
        try:
            reader_corrections.remove(cfg, eid)
            done.append(eid)
            output.out(f"Removed {eid}. Nothing was sent.")
        except reader_corrections.CorrectionsError as e:
            failed.append({"id": eid, "error": str(e), "reason": e.code})
            output.error(f"{eid}: {e}")
            rc = output.FAILED
    output.emit({"ok": rc == output.SUCCESS, "removed": done, "failed": failed})
    return rc


def cmd_local_intake_corrections_retry(records: list[str]) -> int:
    from .. import reader_corrections

    if not context._require_root():
        return output.NEEDS_SUDO
    rc, done, failed = output.SUCCESS, [], []
    for rid in records:
        _guard_corrections(config.load())
        try:
            st = reader_corrections.retry(rid)
        except reader_corrections.CorrectionsError as e:
            failed.append({"record": rid, "error": str(e), "reason": e.code})
            output.error(f"{rid}: {e}")
            rc = output.FAILED
            continue
        done.append({"record": rid, "state": st["state"], "reason": st["reason"]})
        if st["state"] == "not_queued":
            output.error(f"{rid}: the reader did not take this correction. {st['reason']}")
            rc = output.FAILED
        else:
            output.out(f"{rid}: " + ("waiting to be shared." if st["state"] == "waiting" else "nothing to share for this record."))
    output.emit({"ok": rc == output.SUCCESS, "retried": done, "failed": failed})
    return rc


def cmd_local_intake_corrections_package(dest: str) -> int:
    from .. import reader_corrections

    cfg = config.load()
    _guard_corrections(cfg)
    try:
        data, name = reader_corrections.package(cfg)
    except reader_corrections.CorrectionsError as e:
        return _corrections_failed(e)
    path = Path(dest)
    if path.is_dir():
        path = path / name
    try:
        path.write_bytes(data)
    except OSError as e:
        output.emit({"ok": False, "error": f"cannot write {path}", "fix": None})
        output.error(f"cannot write {path}: {e.strerror or e}")
        return output.FAILED
    output.emit({"ok": True, "file": str(path), "bytes": len(data)})
    output.out(f"Saved the package to {path} ({len(data) / 1048576:.1f} MB). It is the file send would send now.")
    return output.SUCCESS


def _review(cfg: dict, code: str | None) -> tuple[list[str], str] | int:
    """(ids, review code) of the list waiting now: with `code` only if it is the list shown with it, else shown here and
    answered at the terminal. An exit code when nothing is to be sent."""
    from .. import reader_corrections

    got = reader_corrections.waiting(cfg)
    reader_corrections.sharing_on()
    if not got["entries"]:
        raise reader_corrections.CorrectionsError(409, "empty", reader_corrections.EMPTY)
    if got["review"] is None:
        raise reader_corrections.CorrectionsError(409, "too_old", reader_corrections.TOO_OLD)
    ids = [e["id"] for e in got["entries"]]
    if code is not None:
        return ids, code
    if not output.terminal():
        output.emit({"ok": False, "error": reader_corrections.NO_REVIEW, "fix": None, "reason": "no_review"})
        output.error(reader_corrections.NO_REVIEW, "look at the list, it ends with the command that sends it:",
                     cmd="spoolwarden label-reader corrections list")
        return output.USAGE
    _show_waiting(got)
    n = len(ids)
    stop = output.confirm(f"Send {'this correction' if n == 1 else f'these {n} corrections'} with the photos?")
    return (ids, got["review"]) if stop is None else stop


def cmd_local_intake_corrections_send(reviewed: str | None = None, pending: bool = False) -> int:
    """Send exactly what was looked at: the list shown here, the list with the code `reviewed`, or (the Hub page's job)
    the selection the page left."""
    from .. import reader_corrections

    if not context._require_root():
        return output.NEEDS_SUDO
    cfg = config.load()
    _guard_corrections(cfg)
    try:
        if pending:
            chosen = reader_corrections.take_pending()
        else:
            chosen = _review(cfg, reviewed)
            if isinstance(chosen, int):
                return chosen
        job = steps.Steps(2)
        job.next("Checking the corrections waiting.")
        selection = reader_corrections.reviewed(cfg, *chosen)
        n = len(selection)
        job.next(f"Sending {n} correction{'s' if n != 1 else ''}.")
        _guard_corrections(cfg)
        sent = reader_corrections.send(cfg, selection)["sent"]
    except reader_corrections.CorrectionsError as e:
        return _corrections_failed(e)
    output.emit({"ok": True, "sent": sent})
    output.out(f"Sent {sent} correction{'s' if sent != 1 else ''}. Thank you.")
    return output.SUCCESS
