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


def cmd_local_intake_corrections_list() -> int:
    from .. import reader_corrections

    cfg = config.load()
    _guard_corrections(cfg)
    try:
        got = reader_corrections.waiting(cfg)
    except reader_corrections.CorrectionsError as e:
        return _corrections_failed(e)
    output.emit({"ok": True, **{k: got[k] for k in ("opt_in", "count", "bytes", "entries", "not_queued")}})
    if not got["count"]:
        output.out("No corrections waiting.")
    else:
        output.out(
            f"Corrections waiting: {got['count']} - {got['bytes'] / 1048576:.1f} MB. "
            "Nothing is sent until you run: sudo spoolwarden label-reader corrections send"
        )
        for e in got["entries"]:
            what = (
                ", ".join(f"{k}: {v}" for k, v in (e.get("corrected") or {}).items())
                if isinstance(e.get("corrected"), dict)
                else ""
            )
            output.out(f"  {e.get('id')}  {e.get('created_at') or ''}  {what}".rstrip())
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
    output.out(f"Saved the package to {path} ({len(data) / 1048576:.1f} MB). It is the file send would send.")
    return output.SUCCESS


def cmd_local_intake_corrections_send() -> int:
    from .. import reader_corrections

    if not context._require_root():
        return output.NEEDS_SUDO
    cfg = config.load()
    _guard_corrections(cfg)
    job = steps.Steps(2)
    job.next("Checking the corrections waiting.")
    try:
        n = reader_corrections.waiting(cfg)["count"]
        if not n:
            raise reader_corrections.CorrectionsError(409, "empty", reader_corrections.EMPTY)
        job.next(f"Sending {n} correction{'s' if n != 1 else ''}.")
        _guard_corrections(cfg)
        out = reader_corrections.send(cfg)
    except reader_corrections.CorrectionsError as e:
        return _corrections_failed(e)
    sent = out["sent"] if out["sent"] is not None else n
    output.emit({"ok": True, "sent": sent})
    output.out(f"Sent {sent} correction{'s' if sent != 1 else ''}. Thank you.")
    return output.SUCCESS
