"""Unix socket server, `handle()`, and `main()` entry point for the root helper."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import sys
import time

from spoolwarden import config, datastore_mode, demo, hostlayout, logging_cfg, progress
from spoolwarden.core.plugins import bootstrap_core_providers
from spoolwarden.enterprise.store.errors import UNCONFIRMED_CODE, UNCONFIRMED_TEXT, unconfirmed_commits

from . import _jobs
from ._jobs import (
    ACTIVE,
    APPLYING,
    BUSY,
    FINISHED,
    HEADER_WORDS,
    JOBS,
    JOB_PREFIX,
    JOURNAL_LINES,
    JOURNAL_MAX,
    UPDATE_UNIT,
    WRAPPER,
    CannotTell,
    _applying,
    _asked,
    _busy_text,
    _job_lock,
    _no_systemd,
    _not_applying,
    _other_units,
    _running_jobs,
    _start_apply,
    _start_job,
    _sweep_stale_reader_pending,
    header,
    job_log,
    job_name_of,
    job_run,
    job_unit,
    run_dir,
    run_job,
)
from .access import _access
from .protocol import (
    MAX_LARGE_REQUEST,
    Refused,
    _is_socket,
    _json_depth_ok,
    _peer_ok,
    _read_request,
    _stdin_fd,
    normalise,
    oversized,
)
from .tx import (
    _AUTHZ_RECHECK,
    _CALLER,
    _ENT_ON_REQ,
    _REPLY_EVENTS,
    _SECURITY_LOG,
    _caller_actor,
    _enterprise_enabled,
    _helper_event,
    _is_enterprise_request,
    _reply_event,
    _validate_helper_session,
)

log = logging.getLogger(__name__)
_DENIED_STATUSES = frozenset({401, 403, 429})


def _with_events(reply: dict) -> dict:
    if _is_enterprise_request():
        _REPLY_EVENTS.clear()
        return reply
    if _REPLY_EVENTS:
        reply["events"] = list(_REPLY_EVENTS)
        _REPLY_EVENTS.clear()
    return reply


def _request_actor(req) -> dict:
    if _CALLER.get("user_id"):
        return _caller_actor()
    tok = req.get("enterprise_session") if isinstance(req, dict) else None
    if _is_enterprise_request() and isinstance(tok, str) and tok.strip():
        try:
            row = _validate_helper_session(tok.strip(), renew_seal=False)
            if row is not None:
                return {"type": "user", "id": row.user_id, "name": row.username}
        except Exception:  # noqa: BLE001
            pass
    return {"type": "page"}


def _make_pg_helper_sink(event_sink_mod, req):
    who: dict = {}

    class _PgHelperSink(event_sink_mod.NullSink):
        def write(self, kind, subject, actor=None, data=None, **kw):
            act = dict(actor or event_sink_mod.current_actor() or {"type": "page"})
            if act.get("type") == "page" and not act.get("id"):
                if "actor" not in who:
                    who["actor"] = {"type": "page"}
                    who["actor"] = _request_actor(req)
                act = who["actor"]
            subj = {"type": subject} if isinstance(subject, str) else dict(subject or {"type": "hub"})
            clean = {k: v for k, v in (data or {}).items() if v is not None}
            _helper_event(kind, subj, clean, act, severity=kw.get("severity"))
            return None

    return _PgHelperSink()


def _as_requester(req):
    """With Enterprise on, run the operation as whoever asked, so the rows it writes (a sealed key or token) name them."""
    from spoolwarden import event_sink
    actor = _request_actor(req) if _is_enterprise_request() else {}
    # nobody behind it (a timer's operation): the Hub acts, not an unnamed page
    return event_sink.acting(actor) if actor.get("id") else contextlib.nullcontext()


def handle(req) -> dict:
    """One request -> one reply {ok, status[, error][, ...]}. Never raises."""
    from spoolwarden import event_sink
    noted: list = []    # the store appends to it for each commit without an answer
    noted_tok = unconfirmed_commits.set(noted)
    try:
        return _told(_handle_as(req, event_sink), noted)
    finally:
        unconfirmed_commits.reset(noted_tok)


def _told(reply: dict, noted: list) -> dict:
    """A refusal of a request that had a commit without an answer says that the change may have been stored."""
    if not noted or reply.get("ok"):
        return reply
    kept = {k: v for k, v in reply.items() if k != "reason"}    # the other fields of the refusal stay
    return {**kept, "status": 500, "error": UNCONFIRMED_TEXT, "code": UNCONFIRMED_CODE}


def _handle_as(req, event_sink) -> dict:
    """`handle` with the event sink and the Enterprise setting of this request."""
    ent_on = _enterprise_enabled()
    ent_tok = _ENT_ON_REQ.set(ent_on)
    recheck_tok = _AUTHZ_RECHECK.set(None)
    try:
        if type(event_sink.sink()) is not event_sink.NullSink:
            return _handle(req)
        if ent_on:
            event_sink.set_sink(_make_pg_helper_sink(event_sink, req))
            try:
                return _handle(req)
            finally:
                event_sink.set_sink(None)
        who: dict = {}

        def hand(kind, subject, data, actor):
            if actor.get("type") == "page" and not actor.get("id"):
                if "actor" not in who:
                    who["actor"] = {"type": "page"}
                    who["actor"] = _request_actor(req)
                actor = who["actor"]
            _reply_event(kind, subject, data, actor)

        event_sink.set_sink(event_sink.ReplySink(hand))
        try:
            return _handle(req)
        finally:
            event_sink.set_sink(None)
    finally:
        _AUTHZ_RECHECK.reset(recheck_tok)
        _ENT_ON_REQ.reset(ent_tok)


def _translate_store_error(exc: Exception) -> Refused | None:
    from .. import datastore_mode, safe_fs
    if isinstance(exc, safe_fs.LockWaitExpired):    # a second saver gave up waiting: say who holds what
        return Refused(503, str(exc), code="settings_busy")      # the page has its own words for it
    refused = datastore_mode.refusal_from(exc)     # a database mode refusal: 503 with its reason
    if refused is not None:
        log.warning("setup helper: datastore refusal: %s (%s)", refused.reason, refused.detail)
        fields = datastore_mode.refusal_fields(refused)
        return Refused(503, fields["message"], code=fields["code"], reason=fields["reason"], mode=fields["mode"],
                       action=fields["action"])
    mod = sys.modules.get("spoolwarden.enterprise.store.errors")
    if mod is None:
        return None
    if isinstance(exc, mod.RestorePendingError):
        return Refused(503, str(exc) or "Enterprise database restore is incomplete", code="restore_incomplete")
    if isinstance(exc, mod.SchemaIncompatibleError):
        return Refused(503, str(exc) or "Enterprise database schema is incompatible", code="schema_incompatible")
    reason = mod.busy_reason(exc)      # a database that answers but is busy: not the text for one that is down
    if reason:
        log.warning("setup helper: enterprise store busy: %s", reason)
        return Refused(503, "database busy", code="ent_db_unavailable", reason=reason)
    if isinstance(exc, mod.RoleCheckError):
        log.warning("setup helper: enterprise store rights refused: %s", exc)
        return Refused(503, "database rights refused", code="ent_db_unavailable", reason=mod.RIGHTS_REASON)
    if isinstance(exc, mod.StoreUnavailable):
        log.warning("setup helper: enterprise store unavailable: %s", exc)
        from .. import database_ask
        away = {"reason": "database_unreachable"} if database_ask.unanswered(exc) else {}
        return Refused(503, "database unavailable", code="ent_db_unavailable", **away)
    if isinstance(exc, mod.PermissionDenied):
        return Refused(403, str(exc) or "not permitted", code="forbidden")
    if isinstance(exc, mod.ConstraintViolation):
        return Refused(400, str(exc) or "invalid data")
    return None


def _audit_refusal(op_label: str, req, e: Refused) -> None:
    client = req.get("client") if isinstance(req, dict) else None
    ip = client if isinstance(client, str) and client else "?"
    try:
        actor = _request_actor(req)
    except Exception:  # noqa: BLE001
        actor = {"type": "page"}
    user = str(actor.get("name") or actor.get("id") or "") if actor.get("type") == "user" else ""
    _SECURITY_LOG.warning("setup helper: op=%s refused status=%d reason=%s ip=%s user=%s",
                          op_label, e.status, e.message, ip, user)
    try:
        _helper_event(
            "auth.denied", {"type": "hub", "id": op_label},
            {"method": "filament_kit.helper", "path": op_label, "required": f"{e.status} {e.message}"[:200], "ip": ip, "user": user},
            actor,
        )
    except Exception:  # noqa: BLE001
        log.exception("setup helper: could not record the refusal of %s", op_label)


def _handle(req) -> dict:
    from .dispatch import BASE_NO_CODE_OPS, LOCKED_OPS, NO_CODE_OPS, OPS, OP_REGISTRY, _SCHEMAS
    t0 = time.monotonic()
    _REPLY_EVENTS.clear()
    _CALLER.clear()
    _jobs._STARTED.clear()
    op = req.get("op") if isinstance(req, dict) else None
    op_label = op if isinstance(op, str) and op in OPS else "<unknown>"
    try:
        _jobs._sweep_stale_reader_pending()
        if not isinstance(req, dict) or op not in OPS:
            raise Refused(400, "unknown request")
        if op != "check" and demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        req = normalise(req, _SCHEMAS)
        spec = OP_REGISTRY.get(op)
        with demo.real_paths():
            if op not in NO_CODE_OPS:
                _access(req, spec.access if spec is not None else None)
            elif op not in BASE_NO_CODE_OPS and not _is_enterprise_request():
                # The Hub records the epoch, and a stale database, even when the Enterprise module is disabled.
                state = (datastore_mode.read_mode()
                         if op in ("datastore_copy_epoch", "datastore_mark_stale") else None)
                if state is not None and not state.ok:
                    raise state.refusal()
                if state is None or state.mode != datastore_mode.ENTERPRISE_PG:
                    raise Refused(409, "the Enterprise Feature is off")
            with _as_requester(req):
                if op in LOCKED_OPS:
                    with _jobs._job_lock():
                        reply = {"ok": True, "status": 200, **OPS[op](req)}
                else:
                    reply = {"ok": True, "status": 200, **OPS[op](req)}
        if _jobs._STARTED:
            reply["job_run"] = _jobs._STARTED[-1]
        log.debug("setup helper: op=%s status=200 elapsed_ms=%.1f", op_label, (time.monotonic() - t0) * 1000)
        return _with_events(reply)
    except Refused as e:
        if e.status in _DENIED_STATUSES and _is_enterprise_request():
            _audit_refusal(op_label, req, e)
        else:
            log.debug("setup helper: op=%s refused status=%d reason=%s elapsed_ms=%.1f",
                      op_label, e.status, e.message, (time.monotonic() - t0) * 1000)
        return _with_events({"ok": False, "status": e.status, "error": e.message, **e.extra})
    except Exception as exc:  # noqa: BLE001
        mapped = _translate_store_error(exc)
        if mapped is not None:
            log.warning("setup helper: op=%s store refusal status=%d code=%s", op_label, mapped.status, mapped.extra.get("code"))
            if mapped.status in _DENIED_STATUSES and _is_enterprise_request():
                _audit_refusal(op_label, req, mapped)
            return _with_events({"ok": False, "status": mapped.status, "error": mapped.message, **mapped.extra})
        log.exception("setup helper: %s failed", op_label)
        return _with_events({"ok": False, "status": 500,
                             "error": "the setup helper failed; see: journalctl -u "
                                      f"'{hostlayout.SETUP_TEMPLATE_UNIT.replace('@.service', '@*')}'"})


# the operations whose time grows with a backup's size
_LONG_OPS = frozenset({"backup_assurance", "backup_open", "restore_pin", "restore_password"})


def _answer(req, reply_to) -> dict:
    """The reply to ``req``. An operation in ``_LONG_OPS`` sends a space down the socket now and then while it works, so
    the page's wait and the unit's limit end only one that stands still."""
    op = req.get("op") if isinstance(req, dict) else None  # the operation asked for
    if op not in _LONG_OPS or not _is_socket(reply_to.fileno()):
        return handle(req)
    with progress.while_working(lambda: os.write(reply_to.fileno(), b" ")):
        return handle(req)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging_cfg.configure(config.load_bootstrap())
    bootstrap_core_providers()
    if len(argv) == 2 and argv[0] == "job-run":
        return job_run(argv[1])
    if len(argv) >= 2 and argv[0] == "restore-ask":     # one question of the database, in its own unit (ask.py)
        from ..enterprise.store.restore import ask
        return ask.answer(argv[1:])
    if argv:
        print("usage: python -m spoolwarden.helper job-run NAME", file=sys.stderr)
        return 2
    reply_to = sys.stdout.buffer
    sys.stdout = sys.stderr
    fd = _stdin_fd()
    raw = _read_request(fd) if fd is not None and _is_socket(fd) else sys.stdin.buffer.readline(MAX_LARGE_REQUEST + 1)
    if fd is not None and _peer_ok(fd) is False:
        log.warning("setup helper: refused a connection from a user that is neither root nor filament-kit")
        reply = {"ok": False, "status": 403, "error": "not allowed"}
    elif raw is None:
        reply = {"ok": False, "status": 408, "error": "no complete request in time"}
    elif oversized(raw):
        reply = {"ok": False, "status": 413, "error": "request too large"}
    elif not _json_depth_ok(raw):
        reply = {"ok": False, "status": 400, "error": "request nested too deeply"}
    else:
        try:
            req = json.loads(raw or b"null")
        except (ValueError, RecursionError):
            req = None
        reply = _answer(req, reply_to)
    fd_out = reply.pop("fd", None) if isinstance(reply, dict) else None
    data = json.dumps(reply).encode("utf-8") + b"\n"
    if fd_out is not None:
        try:
            if _is_socket(reply_to.fileno()):
                with socket.socket(fileno=os.dup(reply_to.fileno())) as s:
                    socket.send_fds(s, [data], [fd_out])
                return 0
            data = json.dumps({"ok": False, "status": 500, "error": "a file can only go back over the socket"}).encode() + b"\n"
        finally:
            os.close(fd_out)
    reply_to.write(data)
    reply_to.flush()
    return 0
