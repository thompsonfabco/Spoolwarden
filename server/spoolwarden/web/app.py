"""The `web` process's ASGI app: the remote MCP endpoint (+ OAuth), /login, /health and the phone intake app.

    build_app(cfg) -> ASGI app
      /mcp                      MCP streamable HTTP (bearer token from the OAuth flow; Host = the public host,
                                Origin = claude.ai / claude.com only)
      /authorize /token /register /revoke /.well-known/...   the SDK's OAuth routes over auth.Provider
      /login                    the passphrase page that approves a sign-in (LAN only; with the Enterprise module's
                                multi-user login on, an administrator's sign-in too, checked by the Hub)
      /health                   "ok"
      /intake ...               the phone web app (LAN only, no sign-in; POSTs need its Origin)

The whole app is wrapped in `auth.lan_only`, so /authorize, /login and /intake answer the LAN only. Wrong
passphrases at /login count in its Lockout. State: `FK_STATE/web/oauth.xml` (oauth.json of an
older release is read once); the passphrase hash
`FK_ETC/web_passphrase` (set with `spoolwarden web passphrase`).
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import contextlib
import functools
import hashlib
import io
import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from .. import __version__, config, datastore_mode, event_sink, security_limits
from ..enterprise.store.errors import UNCONFIRMED_CODE
from ..spoolman import Spoolman
from . import auth, event_outbox, mcp_tools, slots
from .intake import IntakeApp

log = logging.getLogger(__name__)

ALLOWED_ORIGINS = ["https://claude.ai", "https://claude.com"]


class NotConfigured(Exception):
    pass


def public_url(cfg: dict) -> str:
    url = str((cfg.get("web") or {}).get("public_url") or "").rstrip("/")
    u = urlparse(url)
    if u.scheme != "https" or not u.netloc:
        raise NotConfigured("web.public_url is not set to an https URL (e.g. https://mcp.example.com/filament)")
    return url


def passphrase_file() -> Path:
    return config.paths().etc / "web_passphrase"


def oauth_file() -> Path:
    """In the web unit's own state folder (/var/lib/filament-kit-web; apply's web_state moved it there). The JSON name:
    `auth.Store` keeps the data in the XML file beside it (oauth.xml)."""
    return config.paths().web / "oauth.json"


def transport_security(public: str) -> TransportSecuritySettings:
    host = urlparse(public).netloc
    return TransportSecuritySettings(allowed_hosts=[host, host + ":*"], allowed_origins=list(ALLOWED_ORIGINS))


def _inventory_client(cfg, kit, transport):
    """Resolve the web service's transport and verify draft identity through its paired Hub."""
    sm = configured_client(cfg, default=transport, hub_owned=False)
    if isinstance(sm, Spoolman):
        from .. import demo, inventory_identity

        def paired_origin():
            try:
                reply = kit().get("/api/hub?view=inventory-origin")
            except (slots.SlotError, OSError):
                return None
            key = inventory_identity.selection_key(cfg.get("inventory_backend", "spoolman"), sm.base_url, demo.is_on())
            value = reply.get("authority") if isinstance(reply, dict) and reply.get("selection") == key else None
            return value if isinstance(value, str) and len(value) == 64 else None

        sm.paired_inventory_authority = paired_origin  # Only identity-sensitive drafts need the paired Hub.

    return sm


def _refusal_in_one_line(record: logging.LogRecord) -> bool:
    """The SDK logs a traceback for a sign-in request the Hub or the database mode refused; `_oauth_guard` answers
    that request with the reason, so one line stands for it."""
    said = auth.request_refusals.get() or auth.request_silences.get()
    if not said:
        return True
    log.warning("a sign-in request was refused: %s", said[0])
    return False


logging.getLogger("mcp.server.auth.handlers.authorize").addFilter(_refusal_in_one_line)


def _oauth_guard(app, store: auth.Store):
    """Inside the LAN and root-path checks, outside the SDK's OAuth and bearer handlers."""
    from .. import datastore_mode

    async def wrapped(scope, receive, send):
        path = scope.get("path", "").removeprefix(scope.get("root_path", "")).rstrip("/")
        if scope["type"] != "http" or path not in ("/register", "/authorize", "/token", "/revoke", "/mcp"):
            await app(scope, receive, send)
            return

        refusals = []
        token = auth.request_refusals.set(refusals)
        silences = []
        silence_token = auth.request_silences.set(silences)
        started = False

        async def forward(message):
            nonlocal started
            # Some SDK handlers catch provider errors and build a redirect or a generic error response.
            if (refusals or silences) and not started:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            try:
                store.guard()
                await app(scope, receive, forward)
            except Exception as exc:
                refused = datastore_mode.refusal_from(exc)
                if started or (not refusals and not silences and refused is None):
                    raise
                if not refusals and refused is not None:
                    refusals.append(refused)
            if refusals and not started:
                fields = datastore_mode.refusal_fields(refusals[0])
                response = JSONResponse({"error": fields["code"], **fields}, 503,
                                        headers={"Cache-Control": "no-store"})
                await response(scope, receive, send)
            elif silences and not started:
                words = str(silences[0])
                if "sudo " in words:    # the Hub's cure is for its administrator; these routes answer anyone
                    if silences[0].http == 403:
                        words = "The Hub refuses this web unit; its administrator finds why in the Hub's log."
                    else:    # a 503 has its cause apart from the command: the database, say
                        said = str((silences[0].body or {}).get("message") or "")
                        words = said if said and "sudo " not in said else (
                            "The Hub cannot answer now; its administrator finds why in the Hub's log.")
                response = JSONResponse({"error": silences[0].code or "hub_unreachable", "message": words},
                                        silences[0].http or 503,
                                        headers={"Cache-Control": "no-store"})
                await response(scope, receive, send)
        finally:
            auth.request_refusals.reset(token)
            auth.request_silences.reset(silence_token)

    return wrapped


def build_app(cfg: dict | None = None, *, sm: Spoolman | None = None, claude=None, store: auth.Store | None = None,
              lockout: auth.Lockout | None = None, tools: mcp_tools.Tools | None = None, kit_api=None,
              handover: event_outbox.Handover | None = None):
    live = cfg is None
    cfg = cfg if cfg is not None else config.load()
    public = public_url(cfg)
    lan = (cfg.get("web") or {}).get("lan") or []
    sm = sm if sm is not None else _inventory_client(cfg, lambda: tools.kit(), Spoolman)
    store = store if store is not None else auth.Store(oauth_file(), kit=lambda: tools.kit())
    lockout = lockout if lockout is not None else auth.Lockout()
    tools = tools if tools is not None else mcp_tools.Tools(sm, kit_api=kit_api, kit_writes=True, hub_saves=True)

    mcp = MCPServer("spoolwarden", title="Filament inventory", instructions=mcp_tools.instructions(cfg, tools.storage_list() if live else None),
                    version=__version__, auth_server_provider=auth.Provider(
                        store, public, admin_required=enterprise_login_required,
                        connector_days=security_limits.connector_days,
                        approver_ok=functools.partial(hub_approver_ok, lambda: tools.kit())),
                    auth=auth.auth_settings(public))
    mcp_tools.register(mcp, tools)

    routes = [*auth.login_routes(store, public, passphrase_file(), lan_cidrs=lan, lockout=lockout,
                                 tries=security_limits.login_tries,
                                 passphrase_needed=security_limits.passphrase_required,
                                 admin_required=enterprise_login_required,
                                 admin_check=functools.partial(hub_admin_approval, lambda: tools.kit())),
              *IntakeApp(tools, public_url=public, lan_cidrs=lan,
                         claude=claude, kit_api=kit_api).routes()]
    mcp.custom_route("/health", methods=["GET"])(health)
    for r in routes:
        mcp.custom_route(r.path, methods=sorted(r.methods - {"HEAD"} if r.methods else ["GET"]))(
            as_phone(r.endpoint) if r.path.startswith("/intake/api/") and "POST" in (r.methods or ()) else r.endpoint)
    app = mcp.streamable_http_app(transport_security=transport_security(public))
    handover = handover if handover is not None else event_outbox.Handover(kit_api)
    app.add_middleware(_oauth_guard, store=store)
    with_handover(app, handover)
    return auth.lan_only(with_root_path(app, urlparse(public).path.rstrip("/")), lan)


def _is_store_unavailable(exc: BaseException) -> bool:
    try:
        from ..enterprise.store.errors import StoreUnavailable
        return isinstance(exc, StoreUnavailable)
    except Exception:  # noqa: BLE001
        return False


async def health(request: Request):
    """The web unit's /health: the body stays exactly "ok" (cli/context.py reads it strictly); the database mode rides
    in headers."""
    from .. import datastore_mode
    try:
        mode = datastore_mode.health_fields()
    except Exception:  # noqa: BLE001 - the mode could not be read: say so in the header, keep the body
        mode = {"mode": "unknown", "state": "refused", "reason": "record_unreadable"}
    headers = {"X-Spoolwarden-Datastore-Mode": mode["mode"], "X-Spoolwarden-Datastore-State": mode["state"]}
    if mode.get("reason"):
        headers["X-Spoolwarden-Datastore-Reason"] = mode["reason"]
    return PlainTextResponse("ok", headers=headers)


@datastore_mode.one_settings_reading
def enterprise_login_required() -> bool:
    """The Enterprise module's multi-user login is on: approving a connector then needs an administrator.

    Uses `sw_web_r` (`ctx.public_policy()`, zero write role, zero `api.*` calls). Lets `StoreUnavailable` /
    `RestorePendingError` propagate so `/login` returns HTTP 503 `ent_db_unavailable` and OAuth fails closed.
    Break-glass never turns login off here: the web unit does not read that switch (revision 5 §10.1, §10.2).
    """
    from .. import enterprise
    if not enterprise.auth_enabled():    # the database mode can force it, whatever the settings say
        return False
    from ..enterprise import store
    row = store.get("web").read.public_policy()
    datastore_mode.refuse_damaged_modules()
    return "multiuser_login" in row.toggles_on


def hub_admin_check(kit_factory, username: str, password: str, code: str, client: str = "") -> str | None:
    """`hub_admin_approval` without the approver's identity: None when accepted, else the refusal's catalogue key."""
    got = hub_admin_approval(kit_factory, username, password, code, client)
    return None if isinstance(got, dict) else got


def _ask_approver(kit_factory, body: dict) -> dict | None:
    """POST /api/auth/approver with this unit's own token (so `sw_web_r` never calls `api.*`): the Hub's answer
    when it approves, else None (fail closed, F-069)."""
    kit = kit_factory()
    req = urllib.request.Request(kit.base + "/api/auth/approver",
                                 data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json",
                                                         "Authorization": f"Bearer {kit._token()}"})
    try:
        r = slots._http_json(req, 5, kit._ctx())
    except urllib.error.HTTPError as exc:
        # Approval must release the lockout attempt on outage. Grant rechecks still fail closed.
        if exc.code == 503 and not body.get("recheck"):
            raise
        if exc.code == 500 and not body.get("recheck"):    # a commit of the Hub without an answer is told, too
            data = exc.read()
            if UNCONFIRMED_CODE.encode("ascii") in data:
                raise urllib.error.HTTPError(exc.url, exc.code, exc.msg, exc.hdrs, io.BytesIO(data)) from exc
        return None
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return r if isinstance(r, dict) and r.get("approver") is True else None


def hub_approver_ok(kit_factory, user_id: str, approved_at: float = 0.0, approval: str = "") -> bool:
    """A grant's re-check: whether the account `user_id` that approved a connector grant at `approved_at` is still
    an active enterprise administrator whose sessions the Hub has not revoked since. `approval` is the Hub's stamp
    the grant kept from the approval (`hub_approval`): without the stamp the Hub gave this account for this approval
    the answer is False, since a re-check applies no floor. False on any failure (fail closed, F-069)."""
    if not approval:
        return False
    return _ask_approver(kit_factory, {"user_id": user_id, "approved_at": approved_at, "recheck": True,
                                       "approval": approval}) is not None


def hub_approval(kit_factory, user_id: str, approved_at: float, token: str) -> str | None:
    """The approval itself: `token` is the approval sign-in's session token, whose assurance the Hub reads itself
    and holds to the floor of an admin-class function write (`admin_min_aal`). The Hub's `approval` stamp for the
    grant to keep when `user_id` approves at `approved_at`, else None (fail closed, F-069)."""
    got = _ask_approver(kit_factory, {"user_id": user_id, "approved_at": approved_at, "token": token})
    stamp = got.get("approval") if got is not None else None
    return stamp if isinstance(stamp, str) and stamp else None


def _approval_error_key(exc: urllib.error.HTTPError) -> str:
    from .. import datastore_mode

    try:
        body = json.loads(exc.read() or b"{}")
        refused = body.get("code") or body.get("error")
    except (ValueError, AttributeError):
        body, refused = {}, None
    if refused == UNCONFIRMED_CODE:
        return UNCONFIRMED_CODE
    if refused == "ent_db_unavailable" and body.get("reason") in ("pool_exhausted", "conflict"):
        return "ent_db_busy"
    if refused == "ent_db_unavailable" and body.get("reason") == "role_rights":    # errors.RIGHTS_REASON
        return "ent_db_rights_banner"
    if exc.code == 503 and refused == datastore_mode.REFUSAL_CODE:
        reason, action = body.get("reason"), body.get("action")
        if isinstance(reason, str) and reason in datastore_mode.REASONS:
            raise datastore_mode.DatastoreRefused(
                reason, mode=str(body.get("mode") or ""), action=action if isinstance(action, str) else None
            ) from exc
    if exc.code == 503 or refused == "ent_db_unavailable":
        return "ent_db_unavailable_banner"
    if refused == "admins_local_only":
        return "ent_auth_admins_local_only_denied"
    if refused == "admin_ip_denied":
        return "signin_admin_ip_denied"
    return "signin_admin_wrong"


def _approval_session_status(token: str) -> tuple[bool, bool, str] | None:
    """Read `(may_approve, restricted, user_id)` for an approval session via `sw_web_r` (`ctx.begin_user`).
    `may_approve` is plain RBAC: the account's role holds `devices.paired` RW. The floor of an admin-class function
    write (`admin_min_aal`) on the approval session and the subset rule against the web unit's device role are the
    Hub's (`hub_approval`, the root helper's `enterprise_approver_check`, which reads the session itself), asked
    next."""
    from ..enterprise import rbac, store
    token_hash = hashlib.sha256(token.encode("utf-8")).digest()
    with store.get("web").read.user(token_hash) as (tx, row):
        if row is None:
            return None
        may = rbac.allows(row.role_id, "devices.paired", rbac.RW, tx=tx)
        return bool(may), bool(row.restrictions), row.user_id


def hub_admin_approval(kit_factory, username: str, password: str, code: str, client: str = "") -> str | dict:
    """An administrator's sign-in, checked by the Hub itself (its lockout, allow-list and second factor, R5 relay):
    POST /api/auth/login (then /api/auth/mfa/verify with `code`), verified via `GET /api/auth/me` and `sw_web_r`
    `ctx.begin_user`, and the short-lived approval session ended. The browser's address `client` goes with it as one
    more proxy hop (X-Forwarded-For, vouched for by this unit's own token in X-Spoolwarden-Web-Unit), so the Hub's
    admin allow-list is checked against the browser, not the loopback. `{"id": <account id>}` when the account is an
    administrator's (with `approved_at` and the Hub's `approval` stamp, which the grant keeps for its re-checks),
    else the catalogue key of the refusal."""
    if not username or not password:
        return "signin_admin_wrong"
    kit = kit_factory()
    hop = {"X-Forwarded-For": client, "X-Spoolwarden-Web-Unit": kit._token()}

    def call(method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
        req = urllib.request.Request(kit.base + path, data=json.dumps(body).encode() if body is not None else None,
                                     method=method, headers={"Content-Type": "application/json", **hop,
                                                             **({"Authorization": f"Bearer {token}"} if token else {})})
        return slots._http_json(req, 30, kit._ctx())

    try:
        r = call("POST", "/api/auth/login", {"username": username, "password": password, "client": "mcp-approval"})
        if r.get("mfa_required"):
            if not code:
                return "signin_admin_code_needed"
            r = call("POST", "/api/auth/mfa/verify", {"mfa_token": r.get("mfa_token", ""), "code": code})
    except urllib.error.HTTPError as e:
        return _approval_error_key(e)
    except (urllib.error.URLError, OSError, ValueError):
        return "signin_admin_unreachable"
    token = r.get("token") if isinstance(r, dict) else None
    if not isinstance(token, str) or not token:
        return "signin_admin_wrong"
    try:
        if r.get("restrictions") or r.get("mfa_enroll_required") or r.get("must_change_password"):
            return "signin_admin_wrong"
        me = call("GET", "/api/auth/me", token=token)
        uid = ((me.get("user") or {}).get("id") if isinstance(me, dict) else None) or ""
        try:
            status = _approval_session_status(token)
        except Exception as exc:  # noqa: BLE001
            from ..enterprise.store.errors import busy_reason
            if busy_reason(exc):
                return "ent_db_busy"
            from ..enterprise.store.errors import rights_refused
            if rights_refused(exc):
                return "ent_db_rights_banner"
            if _is_store_unavailable(exc):
                return "ent_db_unavailable_banner"
            raise   # a DatastoreRefused: web/auth.py answers 503 with its reason and action
        if status is None:
            return "signin_admin_wrong"
        is_admin, restricted, row_uid = status
        if restricted:
            return "signin_admin_wrong"
        if not is_admin:
            return "signin_admin_not_admin"
        uid = uid or row_uid
        if not isinstance(uid, str) or not uid:
            return "signin_admin_wrong"
        # the whole approver rule (devices.paired RW, the subset of the web unit's role and the approval session at
        # admin_min_aal) is the Hub's to answer, on the approval session itself
        approved_at = time.time()
        stamp = hub_approval(kit_factory, uid, approved_at, token)
        if stamp is None:
            return "signin_admin_not_admin"
        return {"id": uid, "approved_at": approved_at, "approval": stamp}
    except urllib.error.HTTPError as e:
        return _approval_error_key(e)
    except (urllib.error.URLError, OSError, ValueError):
        return "signin_admin_unreachable"
    finally:
        try:
            call("POST", "/api/auth/logout", {}, token=token)
        except (urllib.error.URLError, OSError, ValueError):
            log.debug("login: the approval's Hub session was not ended")


def as_phone(endpoint):
    """The phone web app's changes: the spool events written while `endpoint` runs are the phone's; the
    connector's tools, which run outside it, are handed over without an actor and the Hub names its pairing."""
    async def acting(request: Request):
        with event_sink.acting(event_outbox.ACTOR_PHONE):
            return await endpoint(request)
    return acting


def with_handover(app, handover: event_outbox.Handover) -> None:
    """Start the hand-over of spool events to the Hub (the sink and its sender) with the app, stop it with it."""
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        handover.start()
        try:
            async with inner(a) as state:
                yield state
        finally:
            handover.stop()
    app.router.lifespan_context = lifespan


def with_root_path(app, prefix: str):
    """Run `app` under the public path (`/filament` of https://host/filament), as uvicorn's root_path does: nginx
    strips the prefix, so each request gets `root_path` = prefix and the prefix back in front of `path` (ASGI: path
    includes root_path). Starlette routes on the path without root_path and builds URLs (slash redirects,
    url_for) with it, so a redirect keeps the prefix. No prefix (a public URL at the host root): `app` as is."""
    if not prefix:
        return app

    async def wrapped(scope, receive, send):
        if scope["type"] in ("http", "websocket") and not scope.get("root_path"):
            scope = {**scope, "root_path": prefix, "path": prefix + scope["path"],
                     **({"raw_path": prefix.encode() + scope["raw_path"]} if scope.get("raw_path") else {})}
        await app(scope, receive, send)
    return wrapped
