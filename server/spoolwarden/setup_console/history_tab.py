"""History, Undo, Health, CSV export/import and Hub report routes for the Setup Console.

    GET  /setup/api/activity                  (open)     activity events with actor/subject/kind filters
    POST /setup/api/events/{id}/undo          (code)     undo a reversible event
    POST /setup/api/saves/{id}/give-up        (code)     end an unfinished save of new spools that Checks shows
    POST /setup/api/renames/{kind}/discard    (code)     give up an unfinished rename that Checks shows
    GET  /setup/api/health                    (open)     check health history (days=7|30)
    GET  /setup/api/export/{set}.csv          (code)     CSV export download
    POST /setup/api/import/spools             (code)     CSV spool import (raw body, X-Setup-Code)
    POST /setup/api/import/locations          (code)     CSV location import (raw body, X-Setup-Code)
    POST /setup/api/report                    (code)     start the Hub report job
    GET  /setup/api/report/download           (code)     download newest Hub report (text/plain)
    POST /setup/api/report/download           (code)     download newest Hub report (text/plain)
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import csv
import datetime
import io

import anyio
from starlette.responses import Response, StreamingResponse

from .. import alerts_api, audit_read, csv_io, event_kinds, event_sink, events, health, redact, trusted, undo
from ..enterprise.sessions import session_token
from ..enterprise.store.errors import UNCONFIRMED_CODE
from ..inventory import AddFailed
from ..inventory_client import InventoryError
from ..profiles.errors import ProfileError
from ..spoolman import SpoolmanError
from .texts import say

EXPORT_SETS = (
    "usage",
    "locations",
    "recent",
    "activity",
    "enterprise_activity",
    "printers",
    "lines",
    "spoolman-spools",
    "spoolman-filaments",
)
CATEGORY_KINDS = {
    "auth": "auth.",
    "enterprise": "enterprise.",
    "cert": "cert.",
    "inventory": "spool.,slot.,location.,catalog.,record.",
    "printers": "printer.,usage.",
    "system": "hub.,backup.,device.,settings.",
}
_ENTERPRISE_ACTIVITY_CATEGORIES = frozenset({"auth", "enterprise", "cert"})
MAX_IMPORT_BYTES = 5 * 1024 * 1024


async def page_actor(page, request) -> dict:
    """Actor identity for Hub page actions: enterprise user, trusted computer, or 'Hub page'."""
    u = getattr(request.state, "enterprise_user", None)
    if u is not None:
        return {"type": "user", "id": u["username"], "name": u.get("display_name") or u["username"]}
    principal = getattr(request.state, "principal", None)
    if principal is not None and getattr(principal, "type", None) == "user":
        return {"type": "user", "id": principal.username, "name": principal.username}
    token = trusted.cookie_token(request.cookies)
    if token and trusted.TOKEN.fullmatch(token):
        try:
            st = await page._helper({"op": "trust_status", "token": token})
            if st.get("trusted") and st.get("name"):
                return {"type": "page", "id": st.get("id"), "name": st["name"]}
        except Exception as exc:  # noqa: BLE001
            from ..setup_page import _is_store_unavailable
            if _is_store_unavailable(exc):
                raise
    return {"type": "page", "name": "Hub page"}


async def _require_get_code(page, request) -> str | None:
    """Enforce the setup code (via X-Setup-Code header or trusted cookie) or verified enterprise session on GET."""
    if getattr(request.state, "enterprise_user", None) is not None:
        return None
    body = {"code": request.headers.get("x-setup-code", "")}
    token = page._trusted_token(request, body)
    await page._code_ok(request, body)
    return token


def _parse_int(raw: str | None, name: str, *, minimum: int | None = None) -> int | None:
    from ..setup_page import Refused
    if raw in (None, ""):
        return None
    try:
        val = int(raw)
    except ValueError:
        raise Refused(400, say("hub_number_needed", name=name), field=name) from None
    if minimum is not None and val < minimum:
        raise Refused(400, say("hub_number_minimum", name=name, minimum=minimum), field=name)
    return val


def _call_events_answer(*, since: int | None, kinds: str | None, limit: int, audit=None,
                        subject: str | None, actor: str | None) -> dict:
    window = {"since": since, "limit": limit} if since is not None else {"newest": limit}
    return alerts_api.events_answer(**window, kinds=kinds, activity=True, subject=subject, actor=actor, audit=audit)


def _spoolman(page):
    if getattr(page, "spoolman", None) is not None:
        return page.spoolman
    from .. import config, spoolman
    return configured_client(config.load(), default=spoolman.Spoolman)


def _call_undo(page, event_id: int, actor: dict) -> dict:
    return undo.undo_event(event_id, _spoolman(page), actor=actor)


def _safe_csv_cell(value) -> str:
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + text
    return text


def _export_enterprise_activity(*, days: float = 30, audit=None) -> str:
    try:
        days_val = float(days)
    except (TypeError, ValueError):
        raise csv_io.CsvError(alerts_api.say("csv_days_number"), status=400, code="bad_request") from None
    if days_val <= 0:
        raise csv_io.CsvError(alerts_api.say("csv_days_above_zero"), status=400, code="bad_request")

    since_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days_val)
    all_events: list[dict] = []
    since_id = 0
    while True:
        page = events.read(
            since=since_id,
            limit=1000,
            kinds=event_kinds.SECURITY_MATCH,
            since_at=since_dt,
            activity=True,
            audit=audit,
        )
        batch = page.get("events") or []
        if not batch:
            break
        all_events.extend(batch)
        last_id = batch[-1]["id"]
        if len(batch) < 1000 or last_id <= since_id:
            break
        since_id = last_id

    all_events.reverse()
    from .. import enterprise
    ent_on = enterprise.auth_enabled()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    if ent_on:
        # the hashes the store gave each event when it was written, and the fields they cover (`payload`), so the
        # chain can be checked against an anchor the SIEM holds (siem.verify_chain); an edited event no longer matches
        writer.writerow(("id", "at", "kind", "actor_name", "subject_name", "details", "prev_hash", "entry_hash",
                         "payload"))
    else:
        writer.writerow(("id", "at", "kind", "actor_name", "subject_name", "details"))
    from ..enterprise import siem
    store = events.store()
    event_sink.record_chain_start(store)        # E10: where each kind's chain starts, recorded before it is read
    starts = event_sink.chain_starts(store)
    for ev in all_events:
        cells = siem.export_cells(ev)           # every shown column built from hashed fields: verify rebuilds them
        row = [cells[k] for k in siem.EXPORT_COLUMNS]
        if ent_on:
            outside = (not ev.get("entry_hash") and str(ev.get("kind")) in event_kinds.LATE_SECURITY_KINDS
                       and int(ev.get("id") or 0) < starts.get(str(ev.get("kind")), 0))
            # written before chaining covered its kind (E10): marked outside the chain, never shown as chained
            row.append(siem.OUTSIDE_CHAIN if outside else _safe_csv_cell(ev.get("prev_hash", "")))
            row.append(_safe_csv_cell(ev.get("entry_hash", "")))
            row.append(_safe_csv_cell(events.chain_payload(ev) if ev.get("entry_hash") else ""))
        writer.writerow(row)
    return buf.getvalue()


def _call_export(page, set_name: str, params: dict) -> str | bytes:
    if set_name == "enterprise_activity":
        return _export_enterprise_activity(**params)
    if set_name.startswith("spoolman-") and "sm" not in params:
        params = {**params, "sm": _spoolman(page)}
    data = csv_io.export_csv(set_name, **params)
    if set_name == "activity" and isinstance(data, str):
        reader = csv.reader(io.StringIO(data))
        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        for idx, row in enumerate(reader):
            if idx == 0 or len(row) < 3 or not audit_read.hidden(row[2]):
                writer.writerow(row)
        return buf.getvalue()
    return data


def _call_import(page, kind: str, raw_text: str, dry_run: bool, actor: dict, import_id: str | None = None,
                 again: bool = False) -> dict:
    with event_sink.acting(actor):
        if kind == "spools":
            return csv_io.import_spools(_spoolman(page), raw_text, dry_run=dry_run, import_id=import_id, again=again,
                                        hint="csv_again_page")
        return csv_io.import_locations(raw_text, dry_run=dry_run, sm=_spoolman(page))


def routes(page) -> list[tuple]:
    from ..setup_page import NEED_CODE, Refused
    from .spools_tab import inventory_refusal

    g = page.guard
    w = lambda fn: page.guard(fn, write=True)  # noqa: E731
    hw = lambda fn: page.guard(fn, write="helper")  # noqa: E731
    rw = lambda fn: page.guard(fn, write=True, raw=True)  # noqa: E731

    async def activity(request, body):
        q = request.query_params
        since = _parse_int(q.get("since"), "since", minimum=0)
        newest = _parse_int(q.get("newest"), "newest", minimum=1)        # D1: the newest N, oldest first
        if newest is not None and since is not None:
            raise Refused(400, say("hub_newest_with_since"), field="newest")
        limit = newest or _parse_int(q.get("limit"), "limit", minimum=1) or events.LIMIT_DEFAULT
        subject = (q.get("subject") or "").strip() or None
        actor = (q.get("actor") or "").strip() or None
        kinds = (q.get("kinds") or "").strip() or None
        category = (q.get("category") or "").strip().lower()
        user = getattr(request.state, "enterprise_user", None)
        from .. import enterprise

        # F-016, F-076: security events (user names, addresses, policy) only for the audit right, whatever the toggles:
        # a signed-in user whose role holds enterprise.audit read, or with no user the page unlocked with the code
        if not audit_read.still_on(enterprise.auth_enabled()):
            decision = audit_read.decide(None, module_on=False)
        elif user is not None:
            decision = await anyio.to_thread.run_sync(
                lambda: audit_read.decide(user, caller=audit_read.hub_caller(request)))
        else:
            unlocked = await page._is_unlocked(request, propagate_explicit_refusal=True)         # the code checked here leaves this request's grant
            decision = audit_read.decide(None, unlocked=unlocked, caller=audit_read.hub_caller(request))
        hide_enterprise_audit = not decision.allowed
        if hide_enterprise_audit and category in _ENTERPRISE_ACTIVITY_CATEGORIES:
            raise Refused(403, "insufficient permission") if user is not None else Refused(403, NEED_CODE, field="code")
        if category and not kinds:
            kinds = CATEGORY_KINDS.get(category, "__none__")
        res = await anyio.to_thread.run_sync(       # the store shows security events only with the decision
            lambda: _call_events_answer(since=since, kinds=kinds, limit=limit, subject=subject, actor=actor,
                                        audit=decision)
        )
        if hide_enterprise_audit:
            audit_read.strip(res)
        return res

    async def undo_route(request, body):
        raw_id = request.path_params.get("id", "")
        try:
            event_id = int(raw_id)
        except (TypeError, ValueError):
            raise Refused(404, say("hub_no_such_event")) from None
        actor = await page_actor(page, request)
        try:
            res = await anyio.to_thread.run_sync(_call_undo, page, event_id, actor)
        except LookupError as e:
            raise Refused(404, str(e) or say("hub_no_such_event")) from None
        except SpoolmanError as e:
            refused = inventory_refusal(e)
            if refused is not None:
                raise refused from None
            if e.unsure:        # the change may be stored (D706)
                raise Refused(500, say("ent_db_unconfirmed"), code=UNCONFIRMED_CODE) from None
            raise Refused(502, say("hub_undo_spoolman_down")) from None
        except Exception as e:
            status = getattr(e, "status", None)
            code = getattr(e, "code", None) or getattr(e, "error", None)
            if status in (404, 409) or code in ("changed_since", "too_old", "already_undone", "not_undoable", "tag_save_pending", "tag_taken"):
                extra = {"code": code} if code else {}
                raise Refused(int(status or 409), str(e), **extra) from None
            raise
        page.audit(request, f"event {event_id} undone")
        return res

    async def give_up_route(request, body):
        from ..inventory import save_intent, save_replay
        number = request.path_params.get("id", "")
        try:
            ended = await anyio.to_thread.run_sync(save_replay.give_up, number)
        except save_intent.Unwritten:
            raise Refused(503, say("check_station_save_unwritten")) from None
        if not ended:
            raise Refused(404, say("check_saves_none"))
        page.audit(request, f"save {number} of new spools given up")
        return {"given_up": True}

    async def discard_rename_route(request, body):
        from .. import rename_discard
        kind = request.path_params.get("kind", "")
        if not await anyio.to_thread.run_sync(rename_discard.unfinished):
            raise Refused(404, say("check_rename_none"))
        try:
            item, copy = await anyio.to_thread.run_sync(rename_discard.discard, kind, str(body.get("token") or ""))
        except rename_discard.Changed as e:
            raise Refused(409, str(e)) from None
        page.audit(request, f"unfinished {kind} rename discarded")
        return {"discarded": item.text, "left": [*item.left, *item.moved], "copy": copy}

    async def health_route(request, body):
        days = _parse_int(request.query_params.get("days"), "days")
        if days is None:
            days = 7
        if days not in (7, 30):
            raise Refused(400, say("hub_health_days"), field="days")

        def run() -> dict:
            res = health.health_view(days)
            known = redact.known_values()
            for bucket in ("checks", "changes"):
                for row in res.get(bucket) or ():
                    if isinstance(row, dict) and isinstance(row.get("text"), str):
                        row["text"] = redact.text(row["text"], known)
            return res

        res = await anyio.to_thread.run_sync(run)
        return {"days": days, **res}

    async def export_csv(request, body):
        token = await _require_get_code(page, request)
        set_name = request.path_params.get("set", "")
        if set_name not in EXPORT_SETS:
            raise Refused(404, say("hub_unknown_export", name=set_name))
        user = getattr(request.state, "enterprise_user", None)
        if set_name == "enterprise_activity" and user is not None and not await anyio.to_thread.run_sync(
                audit_read.may_read, user):
            raise Refused(403, "insufficient permission")          # F-076: the audit right, whatever the toggles
        q = request.query_params
        params: dict = {}
        if "days" in q and q["days"] != "":
            params["days"] = _parse_int(q["days"], "days", minimum=1)
        if "printer" in q and q["printer"].strip():
            params["printer"] = q["printer"].strip()
        from .. import enterprise
        # the code (or a signed-in user) got this far; the store shows security events only with the audit decision
        decision = (audit_read.decide(None, module_on=False) if not audit_read.still_on(enterprise.auth_enabled()) else
                    await anyio.to_thread.run_sync(
                        lambda: audit_read.decide(user, caller=audit_read.hub_caller(request))) if user is not None else
                    audit_read.decide(None, unlocked=True, caller=audit_read.hub_caller(request)))
        try:
            data = await anyio.to_thread.run_sync(_call_export, page, set_name, {**params, "audit": decision})
        except csv_io.CsvError as e:
            raise Refused(e.status, e.message, code=e.code) from None
        page.audit(request, f"{set_name} CSV downloaded")
        if token:
            request.state.set_trust = token
        return Response(
            data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{set_name}.csv"'},
        )

    async def _import_csv(request, kind: str):
        raw_bytes = bytearray()
        async for chunk in request.stream():
            if len(raw_bytes) + len(chunk) > MAX_IMPORT_BYTES:
                raise Refused(413, say("hub_csv_too_large"))
            raw_bytes.extend(chunk)
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Refused(400, say("hub_csv_not_utf8")) from None
        dry_run = request.query_params.get("dry_run", "1").lower() not in ("0", "false", "no")
        actor = await page_actor(page, request)
        try:
            res = await anyio.to_thread.run_sync(_call_import, page, kind, raw_text, dry_run, actor,
                                                 request.query_params.get("import_id"),
                                                 request.query_params.get("again") == "1")
        except csv_io.CsvError as e:
            raise Refused(e.status, e.message, code=e.code,
                          **({"partial_spool_ids": e.spool_ids} if e.spool_ids else {})) from None
        except ValueError as e:
            raise Refused(400, str(e)) from None
        except AddFailed as e:                  # some spools exist already: say which, so nobody imports them twice
            refused = inventory_refusal(e)
            if refused is not None:
                raise refused from None
            raise Refused(502, e.shown, code="inventory_error", partial_spool_ids=e.partial.spool_ids) from None
        except ProfileError as e:
            raise Refused(e.status, e.message, code=e.code, **e.extra) from None
        except InventoryError as e:             # the inventory's own refusal or silence (Spoolman or the built-in one)
            refused = inventory_refusal(e)
            if refused is not None:
                raise refused from None
            raise Refused(503 if e.status is None else 404 if e.status == 404 else 502, e.said or str(e),
                          code="inventory_unreachable" if e.status is None else "inventory_error") from None
        if not dry_run:
            page.audit(request, f"{kind} CSV imported")
        return res

    async def import_spools(request, body):
        return await _import_csv(request, "spools")

    async def import_locations(request, body):
        return await _import_csv(request, "locations")

    async def report_start(request, body):
        req = {"op": "job", "name": "report", "code": body.get("code", "")}
        if getattr(request.state, "enterprise_user", None) is not None:
            req["enterprise_session"] = (session_token(request.cookies) or "")
        await page._helper(req)
        page.audit(request, "Hub report started")
        return {"ok": True, "name": "report"}

    async def _serve_report(request, code):
        req = {"op": "report_open", "code": code}
        if getattr(request.state, "enterprise_user", None) is not None:
            req["enterprise_session"] = (session_token(request.cookies) or "")
        reply, fh = await page._helper_file(req)
        name = reply["download"]
        page.audit(request, f"Hub report {name} downloaded")

        def chunks():
            with fh:
                while data := fh.read(64 * 1024):
                    yield data

        return StreamingResponse(chunks(), media_type="text/plain; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"',
                                          "Content-Length": str(reply["size"])})

    async def report_download_get(request, body):
        if getattr(request.state, "enterprise_user", None) is not None:
            return await _serve_report(request, "")
        credentials = {"code": request.headers.get("x-setup-code", "")}
        token = page._trusted_token(request, credentials)
        if not credentials["code"].strip() and await page._code_asked():
            raise Refused(403, NEED_CODE, field="code")
        resp = await _serve_report(request, credentials["code"])
        if token:
            request.state.set_trust = token
        return resp

    async def report_download_post(request, body):
        return await _serve_report(request, body.get("code", ""))

    from . import assurance_tab, overview_layout

    return [
        *overview_layout.routes(page),
        *assurance_tab.routes(page),
        ("/activity", g(activity), "GET"),
        ("/events/{id}/undo", w(undo_route), "POST"),
        ("/saves/{id}/give-up", w(give_up_route), "POST"),
        ("/renames/{kind}/discard", w(discard_rename_route), "POST"),
        ("/health", g(health_route), "GET"),
        ("/export/{set}.csv", g(export_csv), "GET"),
        ("/import/spools", rw(import_spools), "POST"),
        ("/import/locations", rw(import_locations), "POST"),
        ("/report", hw(report_start), "POST"),
        ("/report/download", g(report_download_get), "GET"),
        ("/report/download", hw(report_download_post), "POST"),
    ]
