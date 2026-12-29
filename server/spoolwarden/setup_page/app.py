"""SetupPage application, route table, and core setup handlers."""
from __future__ import annotations

import contextvars
import ipaddress
import logging
import re
import time

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .. import __version__, config, datastore_mode, datastore_status, demo, getting_started, helper, hostaddr, hubport, lan, languages, modules, pairing, reader_tokens, security_limits, setup_code, shared_files, trusted
from ..bridge import family as printer_family, onboarding, registry
from ..bridge.klipper.moonraker import Moonraker, MoonrakerError, NotFound, Offline, Unauthorized
from ..enterprise import policy, rbac, sessions
from ..station.page import catalogue_text
from ..station_client import station_reach
from .auth_gate import (
    NEED_CODE,
    _CLIENT,
    _ENTERPRISE_SESSION,
    _JOB_RUN,
    _SETUP_CODE_GRANT,
    _STEP_UP_KEYS,
    _UNLOCK_CODE,
    _db_unavailable_banner,
    _fallback_effective_from_public,
    _is_store_unavailable,
    _principal_from_session_dict,
    _public_policy,
    _root_recovery_hint,
    _setup_code_principal,
    _store_error_json,
    _toggles_from_public,
    asset_unavailable,
    check_admin_allowlist,
    current_setup_code_grant,
    db_unavailable_body,
    db_unavailable_headers,
    db_unavailable_page_text,
    is_admin_allowlist_path,
    run_under_setup_code_grant,
    GrantRefused,
)
from .manifest import manifest_route, plugin_asset_urls, plugin_hub_routes, plugin_static_routes
from .proxy import (
    HOME_ONLY,
    HelperClient,
    Refused,
    _load_admin_allowlist,
    allowed_hosts,
    auth_settings,
    bad_host_text,
    home_nets,
    host_ok,
    policy_read_state,
    sign_in_gate,
    proxy_nets,
    trusted_proxy_nets,
)
from .refusal_log import log_refusal
from .shell_html import (
    BUILT_IN_DEVICES,
    CHECK_GAP,
    come_back,
    HEADERS,
    KINDS,
    MAX_BODY,
    PRINTER_PORT,
    _fmt_time,
    _present,
    _serial_hash,
    load_static_assets,
    qr_svg,
    render_page_html,
    serve_strings_asset,
)

log = logging.getLogger("spoolwarden.setup_page")
ENTRY = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


_ORIG_STORE_REPLY_EVENTS = helper.tx.store_reply_events
_SUMMARY_READ_PERMISSIONS = {  # Minimum read permissions for live values in the Setup navigation summaries.
    "overview": ("spools.inventory",),
    "printers": ("printers.manage",),
    "recent": ("recent.intake",),
    "devices": ("devices.paired", "devices.readers"),
    "presets": ("presets.manage",),
    "features": ("system.features",),
    "settings": ("system.settings",),
    "flash": ("devices.flash",),
    "updates": ("system.updates",),
    "logs": ("system.logs",),
    "enterprise": ("enterprise.sso",),
}


def _reader_warning(exc: datastore_mode.DatastoreRefused) -> str:
    """Keep the page usable without exposing a path from the refusal detail."""
    fields = datastore_mode.refusal_fields(exc)
    return f"{fields['message']} ({fields['reason']}). {fields['action']}"


def _drain_before(cfg: dict, chosen) -> tuple[str | None, str | None]:
    """(drain stage, refusal) of a switch-off while Print management is on, by the same check as the save. A drain that
    cannot be checked now is no refusal: the save checks it again."""
    from ..plugins.print_management import service
    after = {**cfg, "modules": {**cfg["modules"], **{n: n in chosen for n in modules.MODULES}}}
    try:
        service.validate_transition(cfg, after)
    except modules.DrainError as exc:
        return exc.stage, None if exc.stage == "unknown" else str(exc)
    except modules.ModuleError as exc:
        return None, str(exc)
    return None, None


def _auth_on(cfg: dict) -> bool:
    """A sign-in gate applies Enterprise rules: the module flag in `cfg`, or the database mode per request. This includes
    ENTERPRISE_PG, MIGRATING, RECOVERY_REQUIRED, and LEGACY_SPLIT with the settings lost."""
    from .. import enterprise
    return enterprise.auth_enabled(on="enterprise" in modules.enabled(cfg))


def _store_reply_events(reply):
    fn = getattr(helper, "store_reply_events", None)
    if fn is not None and fn is not _ORIG_STORE_REPLY_EVENTS:
        return fn(reply)
    return helper.tx.store_reply_events(reply)


def enterprise_restricted(multiuser: bool, pub_user: dict | None) -> bool:
    """Whether the Hub state reply is the held-back one: under multi-user login, the sign-in page (no user), a session
    with a restriction, a password change or a factor enrolment to do."""
    return bool(multiuser) and (
        pub_user is None
        or bool(tuple(pub_user.get("restrictions") or ()))
        or bool(pub_user.get("must_change_password"))
        or bool(pub_user.get("mfa_enroll_required"))
    )


class SetupPage:
    def __init__(
        self,
        printers=None,
        *,
        families=None,
        helper=None,
        client_factory=None,
        hosts=None,
        mapper=None,
        spoolman=None,
        camera_hub=None,
    ):
        self.printers = printers
        self.mapper = mapper
        self.inventory_client = self.spoolman = spoolman
        self.camera_hub = camera_hub
        self.history = {"exports": [], "event_undo": False, "activity": False, "report": False}
        self.demo_route = False     # whether routes() mounts the page's demo switch (POST /setup/api/demo), RTA-X0168
        self.families = frozenset(families if families is not None else ({"bambu"} if printers is not None else ()))
        if printers is None:
            self.families = frozenset()
        self.helper = helper or HelperClient()
        self.client_factory = client_factory
        self.hosts = hosts or allowed_hosts
        self.last_check = 0.0
        self.shared = shared_files.load()
        self.static = load_static_assets()

    # ---------- routes ----------
    def routes(self) -> list[Route]:
        from .. import setup_console
        from ..setup_console import kiosk
        g = self.guard
        w = lambda fn: self.guard(fn, write=True)  # noqa: E731
        hw = lambda fn: self.guard(fn, write="helper")  # noqa: E731
        table = [
            ("/state", g(self.state), "GET"), ("/state", w(self.state), "POST"),
            ("/modules/preview", g(self.preview), "GET"), ("/apply", g(self.apply_get), "GET"),
            ("/key", hw(self.key_set), "POST"), ("/key/remove", hw(self.key_remove), "POST"),
            ("/key/check", g(self.key_check), "POST"), ("/code/check", g(self.code_check), "POST"),
            ("/printers", w(self.printer_add), "POST"), ("/printers/{serial}/code", w(self.printer_code), "POST"),
            ("/printers/{serial}/test", g(self.printer_test), "POST"),
            ("/printers/{serial}/forget", w(self.printer_forget), "POST"),
            ("/passphrase", hw(self.passphrase), "POST"),
            ("/local_intake_token", hw(self.local_intake_token), "POST"),
            ("/local_intake_token/remove", hw(self.local_intake_token_remove), "POST"),
            ("/readers", w(self.reader_add), "POST"), ("/readers/{id}/revoke", w(self.reader_revoke), "POST"),
            ("/pair", w(self.pair), "POST"), ("/devices/{id}/revoke", w(self.device_revoke), "POST"),
            ("/modules", hw(self.module), "POST"), ("/print-management/end-drain", hw(self.print_drain_end), "POST"),
            ("/settings", hw(self.setting), "POST"),
            ("/apply", hw(self.apply_start), "POST"),
        ] + setup_console.routes(self)
        try:
            from ..setup_console import enterprise as enterprise_tab
        except ImportError:
            enterprise_tab = None
        auth_routes = (
            enterprise_tab.auth_routes(self)
            if enterprise_tab is not None and hasattr(enterprise_tab, "auth_routes")
            else []
        )
        from ..setup_console.history_tab import EXPORT_SETS
        exports = {
            p.removeprefix("/export/").removesuffix(".csv")
            for p, _, method in table
            if method == "GET" and p.startswith("/export/") and p.endswith(".csv")
        }
        if "{set}" in exports:
            exports.remove("{set}")
            exports.update(EXPORT_SETS)
        self.history = {
            "exports": sorted(exports),
            "event_undo": any(p.startswith("/events/{") and p.endswith("/undo") and m == "POST" for p, _, m in table),
            "activity": any(p == "/activity" and m == "GET" for p, _, m in table),
            "report": {"/report", "/report/download"} <= {p for p, _, m in table if m == "POST"},
        }
        self.demo_route = any(p == "/demo" and m == "POST" for p, _, m in table)
        existing_keys = {("/setup/api" + p, str(m).upper()) for p, _, m in table}
        existing_keys.add(("/setup/api/plugins/manifest", "GET"))
        extra_plugin_routes = plugin_hub_routes(self, existing_keys=existing_keys)
        extra_static_routes = plugin_static_routes(self)
        return (
            [
                Route("/", self.page, methods=["GET"]),
                Route("/setup", self.page, methods=["GET"]),
                *[Route(f"/setup/{n}", self.asset, methods=["GET"]) for n in self.static],
                Route("/setup/shared/{name}", self.shared_asset, methods=["GET"]),
                Route("/setup/api/strings/{name}", self.strings_asset, methods=["GET"]),
                manifest_route(self),
                *extra_static_routes,
            ]
            + [Route("/setup/api" + p, fn, methods=[m]) for p, fn, m in table]
            + kiosk.display_routes(self)
            + extra_plugin_routes
            + auth_routes
        )

    # ---------- access ----------
    @staticmethod
    def _ip(request: Request) -> str:
        return request.client.host if request.client else ""

    @classmethod
    def _effective_client_ip(cls, request: Request, *, peer_trusted: bool = False, proxies: list | None = None) -> str:
        """The caller's address behind the trusted proxies: the policy's as this Hub process reads them, or `proxies`,
        the policy's as another process read them with its own database role."""
        ip = cls._ip(request)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        has_list = hasattr(getattr(request, "headers", None), "getlist")
        xff = ",".join(request.headers.getlist("x-forwarded-for")) if has_list else ""
        known = trusted_proxy_nets() if proxies is None else proxy_nets(proxies)
        if known is None and not peer_trusted and xff:
            return ""
        trusted_nets = list(known or ())
        if peer_trusted or (trusted_nets and any(addr in net for net in trusted_nets)):
            for part in reversed(xff.split(",")):
                cand_str = part.strip()
                if not cand_str:
                    return ""
                try:
                    cand = ipaddress.ip_address(cand_str)
                except ValueError:
                    return ""
                if getattr(cand, "ipv4_mapped", None):
                    cand = cand.ipv4_mapped
                if not any(cand in net for net in trusted_nets):
                    return str(cand)
            return ""
        headers = getattr(request, "headers", None) or {}
        # only the Hub notes a forwarding loopback peer: the web unit always has the kit's own router in front of it
        if proxies is None and addr.is_loopback and "x-forwarded-for" in headers and "x-spoolwarden-web-unit" not in headers:
            from ..enterprise import forwarded
            forwarded.note(str(addr))
        return str(addr)

    @classmethod
    def _client_key(cls, request: Request) -> str:
        ip = cls._effective_client_ip(request)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return ip
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        return "loopback" if addr.is_loopback else ip

    @classmethod
    def _admin_ip_allowed(cls, request: Request, allowlist: list | None, *, proxies: list | None = None) -> bool:
        if allowlist is None:
            return False
        if not allowlist:
            return True
        ip = cls._effective_client_ip(request, proxies=proxies)
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        for cidr in allowlist:
            try:
                if addr in ipaddress.ip_network(str(cidr).strip(), strict=False):
                    return True
            except ValueError:
                continue
        return False

    def _lan(self, request: Request) -> bool:
        """Whether the caller is on the home network. With damaged settings a home caller gets True, so that the sign-in
        check can answer: a route with no such check calls `auth_settings()` next, which refuses."""
        nets, damaged = home_nets()
        if not sign_in_gate()[0]:
            return lan.is_lan(self._ip(request), nets)
        problem, glass = policy_read_state()
        if problem is not None:
            if datastore_mode.refusal_from(problem) is not None:
                raise problem
            if _is_store_unavailable(problem):
                from ..enterprise.store.errors import StoreUnavailable
                if isinstance(problem, StoreUnavailable) and glass:
                    return lan.is_lan(self._effective_client_ip(request), nets)
                raise problem
            if damaged is not None:
                raise damaged
            log.warning("setup: the Enterprise policy cannot be read; refusing as not on the home network")
            return False
        home = lan.is_lan(self._effective_client_ip(request), nets)
        if not home and damaged is not None:
            raise damaged           # the owner's own ranges are in the damaged file
        return home

    def _host_ok(self, request: Request) -> bool:
        ok = host_ok(request, self.hosts)
        if not ok:
            auth_settings()         # the owner's own names for the page are in the settings: damaged ones refuse
        return ok

    def _origin_ok(self, request: Request) -> bool:
        origin, host = request.headers.get("origin"), request.headers.get("host", "")
        return bool(origin) and origin == f"https://{host}"

    def audit(self, request: Request, what: str) -> None:
        log.info("setup: %s from %s", what, self._effective_client_ip(request))

    async def _body(self, request: Request, *, limit: int | None = None) -> dict:
        from .. import http_body
        cl = request.headers.get("content-length")
        if cl is not None:
            try:
                int(cl)
            except ValueError:
                raise Refused(400, "bad Content-Length") from None
        cap = MAX_BODY if limit is None else int(limit)
        try:
            return await http_body.read_json_object(request, cap, allow_empty=True)
        except http_body.BodyTooLarge:
            raise Refused(413, http_body.too_large_text()) from None
        except http_body.BadBody as e:
            raise Refused(400, str(e)) from None

    @staticmethod
    def _capture_grant(request: Request, reply: dict) -> None:
        if not isinstance(reply, dict):
            return
        request.state.setup_code_db_unavailable = bool(reply.get("db_unavailable"))
        request.state.setup_code_db_rights = bool(reply.get("db_rights"))
        request.state.setup_code_db_unanswered = bool(reply.get("db_unanswered"))
        grant_ref = reply.get("grant_ref")
        if isinstance(grant_ref, str) and grant_ref:
            request.state.setup_code_grant_ref = grant_ref
            request.state.setup_code_admin_level = bool(reply.get("admin_level", True))
            _SETUP_CODE_GRANT.set(grant_ref)

    @staticmethod
    def _clear_grant(request: Request, grant_tok: contextvars.Token[str]) -> None:
        request.state.setup_code_grant_ref = None
        request.state.setup_code_admin_level = False
        request.state.setup_code_grant_checked = None
        request.state.setup_code_db_unavailable = False
        request.state.setup_code_db_rights = False
        request.state.setup_code_db_unanswered = False
        _SETUP_CODE_GRANT.reset(grant_tok)

    async def code_grant(self, request: Request) -> str | None:
        state = getattr(request, "state", None)
        if state is None or not hasattr(state, "enterprise_on"):
            return await self._refuse_grant(request, "the request did not pass the guard")
        if not state.enterprise_on or getattr(state, "enterprise_user", None) is not None:
            return None
        grant = current_setup_code_grant()
        if grant and grant == getattr(state, "setup_code_grant_checked", None):
            return grant
        if not grant or grant != getattr(state, "setup_code_grant_ref", None):
            if getattr(state, "setup_code_db_unavailable", False):
                unanswered = getattr(state, "setup_code_db_unanswered", False)
                banner = _db_unavailable_banner(rights=getattr(state, "setup_code_db_rights", False),
                                                unanswered=unanswered)
                # the guard writes the text anew from the refusal: the reason in it keeps the database's start
                raise Refused(503, banner, code="ent_db_unavailable",
                              **({"reason": "database_unreachable"} if unanswered else {}))
            return await self._refuse_grant(request, "no grant for this request")
        if not getattr(state, "setup_code_admin_level", False):
            return await self._refuse_grant(request, "the grant is not administrator-level")
        try:
            await anyio.to_thread.run_sync(lambda: run_under_setup_code_grant(grant, lambda tx: None, write=False))
        except GrantRefused:
            return await self._refuse_grant(request, "grant refused by the database")
        state.setup_code_grant_checked = grant
        return grant

    async def code_tx(self, request: Request, fn, *, write: bool = True):
        from ..enterprise.store.errors import PermissionDenied
        grant = await self.code_grant(request)
        if grant is None:
            return await anyio.to_thread.run_sync(fn, None)
        try:
            return await anyio.to_thread.run_sync(lambda: run_under_setup_code_grant(grant, fn, write=write))
        except GrantRefused:
            return await self._refuse_grant(request, "grant refused by the database")
        except PermissionDenied:
            return await self._refuse_grant(request, "the database refused the change under the grant", status=403)

    async def _refuse_grant(self, request: Request, reason: str, *, status: int = 401):
        from .auth_gate import _grant_denied_text
        ip = self._effective_client_ip(request) if getattr(request, "client", None) is not None else ""
        log.warning("setup: setup code grant refused (%s) from %s", reason, ip)
        scope = getattr(request, "scope", None) or {}
        await anyio.to_thread.run_sync(
            self._emit_grant_refused, scope.get("path", ""), getattr(request, "method", ""), ip,
        )
        if status == 403:
            raise Refused(403, _grant_denied_text(), field="code")
        raise Refused(status, NEED_CODE, field="code")

    @staticmethod
    def _emit_grant_refused(path: str, method: str, ip: str) -> None:
        try:
            from .. import event_sink
            event_sink.emit(
                "auth.denied",
                {"type": "hub", "id": path},
                {"method": method, "path": path, "required": "setup_code_grant", "ip": ip},
                actor={"type": "page"},
            )
        except Exception:
            pass

    async def _code_asked(self) -> bool:
        """Whether the page asks for the setup code now (the switch in Settings > Security). The settings are read off
        the event loop."""
        try:
            ent_on, _damaged = await anyio.to_thread.run_sync(sign_in_gate)
        except Exception:  # noqa: BLE001 - nobody can say the switch counts: the code is asked
            return True
        return await anyio.to_thread.run_sync(security_limits.code_asked, ent_on)

    async def _code_ok(self, request: Request, body: dict) -> dict:
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            if await self._code_asked():
                raise Refused(403, NEED_CODE, field="code")
            code = ""       # the switch is off: the helper still decides
        r = await self._helper({"op": "check", "code": code, "client": self._client_key(request)})
        self._capture_grant(request, r)
        return r

    async def _is_unlocked(
        self,
        request: Request,
        *,
        propagate_explicit_refusal: bool = False,
        allow_explicit_in_enterprise: bool = True,
    ) -> bool:
        ent_on, _damaged = await anyio.to_thread.run_sync(sign_in_gate)
        pub = await anyio.to_thread.run_sync(_public_policy) if ent_on else None
        toggles = _toggles_from_public(pub) if pub is not None else {}
        multiuser = ent_on and bool(toggles.get("multiuser_login"))
        if multiuser:
            if not allow_explicit_in_enterprise:
                return getattr(request.state, "enterprise_user", None) is not None
            if getattr(request.state, "enterprise_user", None) is not None:
                return True
            if pub is None or not await anyio.to_thread.run_sync(_fallback_effective_from_public, pub, toggles):
                return False
            explicit = request.headers.get("x-setup-code", "")
            if not isinstance(explicit, str) or not explicit.strip():
                return False
            try:
                r = await self._helper({"op": "check", "code": explicit.strip(), "client": self._client_key(request)})
            except Refused as e:
                if e.status == 503 or e.extra.get("code") == "ent_db_unavailable":
                    raise
                if propagate_explicit_refusal and e.status in (403, 429) and e.extra.get("field") == "code":
                    raise
                return False
            _UNLOCK_CODE.set(explicit.strip())
            self._capture_grant(request, r)
            return True
        if not setup_code.is_set() or not await self._code_asked():
            return True
        explicit_hdr = "" if (ent_on and not allow_explicit_in_enterprise) else request.headers.get("x-setup-code", "")
        has_explicit = isinstance(explicit_hdr, str) and bool(explicit_hdr.strip())
        check_body: dict = {"code": explicit_hdr}
        token = self._trusted_token(request, check_body)
        code = check_body.get("code")
        if not isinstance(code, str) or not code.strip():
            return False
        try:
            r = await self._helper({"op": "check", "code": code.strip(), "client": self._client_key(request)})
        except Refused as e:
            if e.status == 503 or e.extra.get("code") == "ent_db_unavailable":
                raise
            if (
                propagate_explicit_refusal
                and has_explicit
                and not token
                and e.status in (403, 429)
                and e.extra.get("field") == "code"
            ):
                raise
            if e.extra.get("trust_gone"):
                request.state.clear_trust = token or True       # only the lost one: the browser may hold a newer trust
            return False
        _UNLOCK_CODE.set(code.strip())
        self._capture_grant(request, r)
        if token:
            request.state.set_trust = token
        return True

    @staticmethod
    def _trusted_token(request: Request, body: dict) -> str | None:
        code = body.get("code")
        token = trusted.cookie_token(request.cookies)
        if (isinstance(code, str) and code.strip()) or not token or not trusted.TOKEN.fullmatch(token):
            return None
        body["code"] = trusted.PREFIX + token
        return token

    @staticmethod
    def _set_trust(resp: Response, request: Request, token: str) -> None:
        trusted.set_cookie(resp, token, request.cookies)

    @staticmethod
    def _clear_trust(resp: Response, request: Request, gone: str | bool = True) -> None:
        """`gone` is the token the Hub no longer trusts, or True when the browser is to hold none."""
        trusted.clear_cookie(resp, request.cookies, gone if isinstance(gone, str) else None)

    @staticmethod
    def _verify_session(sid: str) -> dict | None:
        if not sid:
            return None
        sess = sessions.validate_session(sid)
        if sess is None:
            return None
        restrictions = list(sess.get("restrictions") or ())
        role_id = str(sess.get("role") or "")
        perms = rbac.effective_permissions(role_id) if role_id else {}
        return {
            "id": sess["user_id"],
            "user_id": sess["user_id"],
            "session_id": sess["id"],
            "username": sess["username"],
            "display_name": sess.get("display_name") or sess["username"],
            "source": sess.get("source") or "local",
            "role": role_id,
            "role_admin_class": bool(sess.get("role_admin_class")),
            "kind": sess.get("kind"),
            "auth_method": sess.get("auth_method") or "local",
            "amr": list(sess.get("amr") or ()),
            "aal": int(sess.get("aal") or 1),
            "phishing_resistant": bool(sess.get("phishing_resistant")),
            "auth_time": sess.get("auth_time"),
            "restrictions": restrictions,
            "sealed": bool(sess.get("sealed")),
            "active": True,
            "mfa_enabled": bool(sess.get("mfa_enrolled")),
            "mfa_enrolled": bool(sess.get("mfa_enrolled")),
            "mfa_satisfied": bool(sess.get("mfa_satisfied")),
            "must_change_password": ("change_password" in restrictions) or bool(sess.get("must_change_password")),
            "mfa_enroll_required": ("enrol_factor" in restrictions) or bool(sess.get("mfa_enroll_required")),
            "permissions": perms,
            "_session": sess,
        }

    @staticmethod
    def _step_up_check(method: str, path: str, principal) -> dict | None:
        if principal is None or getattr(principal, "type", None) not in ("user", "service", "service_account"):
            return None
        perm = rbac.route_permission(method, path)
        if perm is None:
            return None
        fn_key, need = perm
        from ..enterprise.auth import signin
        pol = policy.load_policy()
        return signin.step_up_requirement(fn_key, need, principal, pol)

    @staticmethod
    def _rbac_allowed(user: dict | None, method: str, path: str) -> bool:
        if user is None:
            return False
        perm = rbac.route_permission(method, path)
        if perm is None:
            return False
        fn_key, need = perm
        role = user.get("role")
        if not role:
            return False
        return bool(rbac.allows(role, fn_key, need))

    @staticmethod
    def _emit_auth_denied(path: str, method: str, actor: dict) -> None:
        try:
            from .. import event_sink
            event_sink.emit("auth.denied", {"type": "hub", "id": path}, {"method": method, "path": path}, actor=actor)
        except Exception:
            pass

    async def _authorize_multiuser_user(
        self,
        request: Request,
        user: dict,
        principal,
        *,
        path: str,
        write: bool | str,
        is_auth_route: bool,
        is_state_read: bool,
        is_enterprise_get: bool,
    ) -> JSONResponse | None:
        _ENTERPRISE_SESSION.set((sessions.session_token(request.cookies) or "") or "")
        restrictions = principal.restrictions if principal is not None else tuple(user.get("restrictions") or ())
        if restrictions and not is_state_read:
            from ..enterprise.auth import restrictions as ent_restrictions
            if not ent_restrictions.allowed_during_restriction("hub", request.method, path, restrictions):
                code = ent_restrictions.denial_code(restrictions)
                if code == "must_change_password":
                    return JSONResponse({"error": "password_change_required", "password_change_required": True}, 403)
                if code == "mfa_enroll_required":
                    return JSONResponse({"error": "mfa_enroll_required", "mfa_enroll_required": True}, 403)
                return JSONResponse({"error": code, code: True}, 403)
        # Job admission checks its operation-specific permission at the root helper. The logs of the jobs go with the same
        # permission, which depends on the job, so their routes check it themselves (setup_console/jobs.py).
        by_job = (request.method, path) in (("POST", "/setup/api/job"), ("GET", "/setup/api/job/units"), ("POST", "/setup/api/job/unit"))
        if not is_auth_route and not is_state_read and not by_job:
            if not await anyio.to_thread.run_sync(self._rbac_allowed, user, request.method, path):
                actor = {"type": "user", "id": user.get("username") or "", "name": user.get("display_name") or user.get("username") or ""}
                await anyio.to_thread.run_sync(self._emit_auth_denied, path, request.method, actor)
                return JSONResponse({"error": "insufficient permission"}, 403)
            step_up = await anyio.to_thread.run_sync(self._step_up_check, request.method, path, principal)
            if step_up is not None:
                from ..enterprise.auth import signin
                return JSONResponse(signin.step_up_body(step_up), 403, headers={"Cache-Control": "no-store"})
        if (
            (user.get("role") or "").strip().lower() == "administrator"
            and user.get("auth_method") == "local"
            and (user.get("kind") or (user.get("_session") or {}).get("kind")) == "browser"
            and not user.get("sealed")
            and not user.get("mfa_enrolled")
            and (is_enterprise_get or (not write and request.method in ("GET", "HEAD") and path == "/setup/api/report/download"))
        ):
            explicit = (request.headers.get("x-setup-code") or "").strip()
            if explicit:
                _UNLOCK_CODE.set(explicit)
        return None

    async def _authorize_request(
        self,
        request: Request,
        *,
        write: bool | str,
        raw: bool,
        body_limit: int | None = None,
    ) -> tuple[dict, str | None, dict | None] | JSONResponse:
        if any(k in request.headers for k in ("x-display-session", "x-display-pairing")):
            return JSONResponse({"error": "Read-only display credential."}, 403)
        if not await anyio.to_thread.run_sync(self._lan, request):     # it reads the settings: never on the loop
            return JSONResponse({"error": HOME_ONLY}, 403)
        if not await anyio.to_thread.run_sync(self._host_ok, request):
            return JSONResponse({"error": bad_host_text()}, 403)
        ent_on, damaged = await anyio.to_thread.run_sync(sign_in_gate)
        request.state.enterprise_on = ent_on
        path = request.scope["path"]
        if ent_on and is_admin_allowlist_path(path, request.method):
            denied = await check_admin_allowlist(self, request)
            if denied is not None:
                return denied
        pub = await anyio.to_thread.run_sync(_public_policy) if ent_on else None
        toggles = _toggles_from_public(pub) if pub is not None else {}
        multiuser = ent_on and bool(toggles.get("multiuser_login"))
        request.state.multiuser_login = multiuser
        if damaged is not None and not multiuser:
            raise damaged
        code_fallback = (
            await anyio.to_thread.run_sync(_fallback_effective_from_public, pub, toggles)
            if multiuser and pub is not None
            else bool(toggles.get("setup_code_fallback", True))
        )
        user = None
        principal = None
        if multiuser:
            sid = sessions.session_token(request.cookies)
            if sid:
                user = await anyio.to_thread.run_sync(self._verify_session, sid)
            request.state.enterprise_user = user
            if user is not None:
                principal = _principal_from_session_dict(user.get("_session") or user, user.get("permissions") or {})
                request.state.principal = principal
                if principal.admin_class or await anyio.to_thread.run_sync(rbac.is_admin_role, user.get("role", "")):
                    denied = await check_admin_allowlist(self, request)
                    if denied is not None:
                        return denied
        is_auth_route = path.startswith("/setup/api/auth/")
        is_state_get = request.method == "GET" and path == "/setup/api/state"
        is_state_read = path == "/setup/api/state" and request.method in ("GET", "POST")
        is_enterprise_get = request.method in ("GET", "HEAD") and path.startswith("/setup/api/enterprise/")
        if ent_on and user is None and not is_auth_route and (
            request.method not in ("GET", "HEAD", "OPTIONS")
            or (multiuser and not is_state_get)
            or is_enterprise_get
            or request.headers.get("x-setup-code", "").strip()
            or trusted.cookie_token(request.cookies)
        ):
            denied = await check_admin_allowlist(self, request)
            if denied is not None:
                return denied
        body: dict = {}
        token: str | None = None
        if request.method in _MUTATING_METHODS and not self._origin_ok(request):
            return JSONResponse({"error": "bad origin"}, 403)
        signed_in = multiuser and user is not None
        if signed_in:
            # a signed-in caller's role is checked before the body is read, so a large body (the SAML metadata) is
            # read only for a caller who may send it; the setup code paths below need the body for the code
            denied = await self._authorize_multiuser_user(
                request, user, principal,
                path=path, write=write,
                is_auth_route=is_auth_route, is_state_read=is_state_read, is_enterprise_get=is_enterprise_get,
            )
            if denied is not None:
                return denied
            if damaged is not None:
                raise damaged
        if request.method in _MUTATING_METHODS:
            body = {"code": request.headers.get("x-setup-code", "")} if raw else await self._body(request, limit=body_limit)
        if signed_in:
            return body, token, user
        if multiuser and not is_auth_route and not is_state_get:
            if not code_fallback:
                return JSONResponse({"error": "login_required", "login_required": True}, 401)
            by_body = request.method in _MUTATING_METHODS and write
            code = body.get("code") if by_body else request.headers.get("x-setup-code", "")
            if damaged is not None and isinstance(code, str) and code.strip():
                raise damaged       # before the code is checked: nobody gets further with damaged settings
            if by_body:
                if write == "helper":
                    if not isinstance(body.get("code"), str) or not body["code"].strip():
                        raise Refused(403, NEED_CODE, field="code")
                else:
                    await self._code_ok(request, body)
            else:
                explicit_code = request.headers.get("x-setup-code", "").strip()
                if not explicit_code:
                    return JSONResponse({"error": "login_required", "login_required": True}, 401)
                r = await self._helper({"op": "check", "code": explicit_code, "client": self._client_key(request)})
                _UNLOCK_CODE.set(explicit_code)
                self._capture_grant(request, r)
            if getattr(request.state, "setup_code_grant_ref", None):
                request.state.principal = await anyio.to_thread.run_sync(
                    _setup_code_principal, bool(getattr(request.state, "setup_code_admin_level", True))
                )
        else:
            if damaged is not None:
                raise damaged
            if ent_on and is_enterprise_get and not await self._is_unlocked(request, propagate_explicit_refusal=True):
                resp = JSONResponse({"error": NEED_CODE, "field": "code"}, 401)
                if getattr(request.state, "clear_trust", False):
                    self._clear_trust(resp, request, request.state.clear_trust)
                return resp
            if request.method in _MUTATING_METHODS and write:
                token = self._trusted_token(request, body)
                if write == "helper":
                    if (not isinstance(body.get("code"), str) or not body["code"].strip()) and await self._code_asked():
                        raise Refused(403, NEED_CODE, field="code")
                else:
                    await self._code_ok(request, body)
            if ent_on and getattr(request.state, "setup_code_grant_ref", None) and request.state.principal is None:
                request.state.principal = await anyio.to_thread.run_sync(
                    _setup_code_principal, bool(getattr(request.state, "setup_code_admin_level", True))
                )
        return body, token, user

    def guard(self, fn, write: bool | str = False, raw: bool = False, body_limit: int | None = None):
        async def answer(request: Request):
            try:
                await anyio.to_thread.run_sync(trusted_proxy_nets)
                client_tok = _CLIENT.set(self._client_key(request))
            except datastore_mode.DatastoreRefused as exc:
                return _store_error_json(exc)
            session_tok = _ENTERPRISE_SESSION.set("")
            grant_tok = _SETUP_CODE_GRANT.set("")
            unlock_tok = _UNLOCK_CODE.set("")
            job_tok = _JOB_RUN.set(None)
            request.state.setup_code_grant_ref = None
            request.state.setup_code_admin_level = False
            request.state.setup_code_grant_checked = None
            request.state.enterprise_on = False
            request.state.enterprise_user = None
            request.state.principal = None
            try:
                auth = await self._authorize_request(request, write=write, raw=raw, body_limit=body_limit)
                if isinstance(auth, JSONResponse):
                    return auth
                body, token, user = auth
                if user is not None:
                    from .. import event_sink
                    actor = {"type": "user", "id": user.get("username") or "", "name": user.get("display_name") or user.get("username") or ""}
                    from ..events.sink import spool_caller
                    with event_sink.acting(actor), spool_caller(sessions.session_token(request.cookies), user.get("user_id")):
                        res = await fn(request, body)
                else:
                    res = await fn(request, body)
                if isinstance(res, Response):
                    res.headers["Cache-Control"] = "no-store"
                    resp = res
                else:
                    if _JOB_RUN.get() and isinstance(res, dict):
                        res = {**res, "job_run": _JOB_RUN.get()}       # every route that starts a job says which run it started
                    resp = JSONResponse(res, headers={"Cache-Control": "no-store"})
                if getattr(request.state, "clear_trust", False):
                    self._clear_trust(resp, request, request.state.clear_trust)
                elif getattr(request.state, "set_trust", None) or token:
                    self._set_trust(resp, request, getattr(request.state, "set_trust", None) or token)
                return resp
            except Refused as e:
                if e.status == 503 and e.extra.get("code") == "ent_db_unavailable":
                    headers = db_unavailable_headers(e) if e.extra.get("reason") else {"Cache-Control": "no-store"}
                    return JSONResponse(db_unavailable_body(e), 503, headers=headers)
                resp = JSONResponse({"error": e.response_error(), **e.extra}, e.status)
                if e.status == 503:                 # a refusal (database mode, outage) is never cached
                    resp.headers["Cache-Control"] = "no-store"
                if e.extra.get("trust_gone"):
                    self._clear_trust(resp, request, trusted.cookie_token(request.cookies) or True)
                return resp
            except demo.DemoError as e:
                return JSONResponse({"error": e.message, "code": e.code}, 409)
            except Exception as exc:  # noqa: BLE001
                mapped = _store_error_json(exc)
                if mapped is not None:
                    return mapped
                log.exception("setup %s", request.url.path)
                return JSONResponse({"error": "internal error (see the server log)"}, 500)
            finally:
                _JOB_RUN.reset(job_tok)
                _UNLOCK_CODE.reset(unlock_tok)
                self._clear_grant(request, grant_tok)
                _ENTERPRISE_SESSION.reset(session_tok)
                _CLIENT.reset(client_tok)

        @datastore_mode.one_settings_reading
        async def route(request: Request):
            response = await answer(request)
            log_refusal(request, response)
            return response
        route._guarded = True
        route._inner_fn = fn
        route._guard_opts = (write, raw)
        return route

    async def _helper_file(self, req: dict):
        req.setdefault("client", _CLIENT.get())
        es = _ENTERPRISE_SESSION.get()
        if es:
            req.setdefault("enterprise_session", es)
        if _UNLOCK_CODE.get() and not (isinstance(req.get("code"), str) and req["code"].strip()):
            req["code"] = _UNLOCK_CODE.get()
        r, fh = await anyio.to_thread.run_sync(self.helper.open_file, req)
        await anyio.to_thread.run_sync(_store_reply_events, r)
        if not r.get("ok") or fh is None:
            if fh is not None:
                fh.close()
            extra = {k: r[k] for k in ("needs", "trust_gone", "tries_left", "retry_at", "field", "code") + _STEP_UP_KEYS if k in r}
            if r.get("code") == datastore_mode.REFUSAL_CODE:
                extra.update({k: r[k] for k in ("reason", "mode", "action") if k in r})
            elif r.get("code") == "ent_db_unavailable" and "reason" in r:    # a busy database
                extra["reason"] = r["reason"]
            raise Refused(int(r.get("status") or 500), str(r.get("error") or "the setup helper refused"), **extra)
        return r, fh

    @staticmethod
    def _helper_proof(body: dict) -> dict | None:
        """What the helper's access check takes from this request (the fields `_helper` adds: the setup code, the Enterprise
        session, the client), for work a console route does itself and hands on; None when the request holds neither."""
        proof = {"client": _CLIENT.get()}
        if _ENTERPRISE_SESSION.get():
            proof["enterprise_session"] = _ENTERPRISE_SESSION.get()
        code = body.get("code") if isinstance(body, dict) else None
        code = code.strip() if isinstance(code, str) and code.strip() else _UNLOCK_CODE.get()
        if code:
            proof["code"] = code
        return proof if len(proof) > 1 else None

    async def _helper(self, req: dict) -> dict:
        req.setdefault("client", _CLIENT.get())
        es = _ENTERPRISE_SESSION.get()
        if es:
            req.setdefault("enterprise_session", es)
        if _UNLOCK_CODE.get() and not (isinstance(req.get("code"), str) and req["code"].strip()):
            req["code"] = _UNLOCK_CODE.get()
        r = await anyio.to_thread.run_sync(self.helper, req)
        await anyio.to_thread.run_sync(_store_reply_events, r)
        if not r.get("ok"):
            extra = {k: r[k] for k in ("needs", "trust_gone", "tries_left", "retry_at", "field", "errors", "code") + _STEP_UP_KEYS if k in r}
            if r.get("code") == datastore_mode.REFUSAL_CODE:
                extra.update({k: r[k] for k in ("reason", "mode", "action") if k in r})
            elif r.get("code") == "ent_db_unavailable" and "reason" in r:    # a busy database
                extra["reason"] = r["reason"]
            raise Refused(int(r.get("status") or 500), str(r.get("error") or "the setup helper refused"), **extra)
        if r.get("job_run"):
            _JOB_RUN.set(r["job_run"])
        return r

    # ---------- the page ----------
    @datastore_mode.one_settings_reading
    async def page(self, request: Request):
        import html as _html

        def refused_page(text: str, status: int, reason: str, *, mode: str = "", **headers) -> HTMLResponse:
            body = (f"<p>{datastore_status.code_html(text)}</p><p>Mode: {_html.escape(mode)}</p>" if mode
                    else f"<p>{_html.escape(text)}</p>")
            response = HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width, initial-scale=1'>"
                                    f"<meta name=color-scheme content='light dark'>{come_back(request.url.query) if status == 503 else ''}{body}", status,
                                    headers={**HEADERS, **headers})
            log_refusal(request, response, reason)
            return response

        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)
            lan_ok = await anyio.to_thread.run_sync(self._lan, request)
            if not lan_ok:
                return refused_page(f"{HOME_ONLY}.", 403, "outside_home_network")
            if not await anyio.to_thread.run_sync(self._host_ok, request):
                return refused_page(bad_host_text(), 403, "wrong_host")
            cfg = await anyio.to_thread.run_sync(auth_settings)
            lang = await anyio.to_thread.run_sync(languages.language_for, request)
        except Exception as exc:  # noqa: BLE001
            refused = datastore_mode.refusal_from(exc)
            if refused is not None:
                fields = datastore_mode.refusal_fields(refused)
                stopped = datastore_status.stopped_move(fields["reason"])
                if stopped:
                    fields["message"], fields["action"] = stopped
                hint = "" if fields["reason"] == "migrating" and not stopped else _root_recovery_hint(exc, request=request)    # a running move: wait
                text = f"{fields['message']} {fields['action']}{hint}"
                held = datastore_mode.read_mode().mode
                return refused_page(text, 503, datastore_mode.REFUSAL_CODE, **{"Cache-Control": "no-store"},
                                    mode=catalogue_text("datastore_mode_" + held.lower(), held))
            if _is_store_unavailable(exc):
                return refused_page(db_unavailable_page_text(exc, request), 503, "ent_db_unavailable")
            raise
        plugin_css, plugin_scripts = plugin_asset_urls()
        return render_page_html(cfg, self.shared, lang, plugin_css=plugin_css, plugin_scripts=plugin_scripts)

    @datastore_mode.one_settings_reading
    async def asset(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)
            lan_ok = await anyio.to_thread.run_sync(self._lan, request)
            if lan_ok:
                await anyio.to_thread.run_sync(auth_settings)   # a file needs no session: damaged settings refuse
        except Exception as exc:  # noqa: BLE001
            if datastore_mode.refusal_from(exc) is not None:
                return _store_error_json(exc)
            if _is_store_unavailable(exc):
                return asset_unavailable(exc)
            raise
        if not lan_ok:
            return Response(status_code=403)
        name = request.url.path.rsplit("/", 1)[-1]
        return Response(
            self.static[name],
            media_type="text/javascript" if name.endswith(".js") else "text/css",
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @datastore_mode.one_settings_reading
    async def shared_asset(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)
            lan_ok = await anyio.to_thread.run_sync(self._lan, request)
            if lan_ok:
                await anyio.to_thread.run_sync(auth_settings)   # a file needs no session: damaged settings refuse
        except Exception as exc:  # noqa: BLE001
            if datastore_mode.refusal_from(exc) is not None:
                return _store_error_json(exc)
            if _is_store_unavailable(exc):
                return asset_unavailable(exc)
            raise
        if not lan_ok:
            return Response(status_code=403)
        return shared_files.response(self.shared, request.path_params["name"])

    @datastore_mode.one_settings_reading
    async def strings_asset(self, request: Request):
        try:
            await anyio.to_thread.run_sync(trusted_proxy_nets)
            lan_ok = await anyio.to_thread.run_sync(self._lan, request)
            if lan_ok:
                await anyio.to_thread.run_sync(auth_settings)   # a file needs no session: damaged settings refuse
        except Exception as exc:  # noqa: BLE001
            if datastore_mode.refusal_from(exc) is not None:
                return _store_error_json(exc)
            if _is_store_unavailable(exc):
                return asset_unavailable(exc)
            raise
        if not lan_ok or not await anyio.to_thread.run_sync(self._host_ok, request):
            return Response(status_code=403)
        try:
            return await serve_strings_asset(request)
        except datastore_mode.DatastoreRefused as exc:
            return _store_error_json(exc)

    # ---------- reads ----------
    def _printer_rows(self, *, unlocked: bool = True, names: bool = False) -> list[dict]:
        out = []
        if names:       # the model as the web app names it: "P1S" for the code C12, a Klipper printer's detected model
            from ..api.routes_printers import _klipper_model_name
            from ..bridge.models import model_name
        for p in registry.load().values():
            if p.family not in self.families:
                continue
            state = "not_configured"
            if p.configured and self.printers is not None:
                state = self.printers.state(p.serial)
            row = {
                "serial": p.serial, "name": registry.display_name(p), "model": p.model, "ip": p.ip,
                "configured": p.configured, "state": state, "pinned": bool(p.cert_fp), "family": p.family,
            }
            if p.family == "bambu":
                running = getattr(self.mapper, "running", None)
                row["mapping"] = bool(p.configured and running is not None and running(p.serial))
                from ..bridge import mapping as _mapping, printer_report as _report
                row["report_why"] = _report.why((_mapping._load_status(p.serial) or {}).get("report_wanted"))
            if p.family == "klipper":
                row.update(host=p.host, port=p.port, api_key=bool(p.api_key), lane_data=p.lane_data)
            if names:
                row["model_name"] = (model_name(p.model) if p.family == "bambu" else
                                     _klipper_model_name(p, getattr(self.printers, "klipper", None)) if p.family == "klipper" else p.model)
            row["serial_hash"] = _serial_hash(p.serial)
            if unlocked:
                row["redacted"] = False
            else:
                row["serial"] = f"locked-{len(out) + 1}"
                row["ip"] = ""
                if p.family == "klipper":
                    row["host"] = ""
                    row["port"] = None
                row["redacted"] = True
            out.append(row)
        return out

    def _last_backup(self) -> str | None:
        try:
            r = self.helper({"op": "backup_last"})
        except Exception:  # noqa: BLE001
            return None
        last = r.get("last") if r.get("ok") else None
        return last if isinstance(last, str) else None

    def _state_body(self, *, unlocked: bool = True, user: dict | None = None) -> dict:
        from .. import cli
        cfg = auth_settings()
        on = modules.enabled(cfg)
        ent_on = _auth_on(cfg)
        pub = _public_policy() if ent_on else None
        toggles = _toggles_from_public(pub) if pub is not None else {}
        multiuser = ent_on and bool(toggles.get("multiuser_login"))
        rbac_on = ent_on and bool(toggles.get("rbac"))
        pub_user = {k: v for k, v in user.items() if k != "_session"} if isinstance(user, dict) else None
        restricted = enterprise_restricted(multiuser, pub_user)
        if restricted:
            unlocked = False
        permissions = None
        if multiuser and pub_user is not None:
            role_id = pub_user.get("role") or ""
            permissions = rbac.effective_permissions(role_id) if role_id else {}
        printers_unlocked = unlocked
        if restricted:
            readers, readers_error = [], None
            devices = []
            public_url = ""
            station_url = ""
            backup_last = None
            printers_unlocked = False
        else:
            rbac_filter = permissions is not None
            role_id = (pub_user.get("role") or "") if rbac_filter else ""
            if not rbac_filter or rbac.allows(role_id, "devices.readers", rbac.RO):
                try:
                    readers, readers_error = reader_tokens.TokenStore().list(), None
                except datastore_mode.DatastoreRefused as exc:
                    readers, readers_error = [], _reader_warning(exc)
                except reader_tokens.TokenFileError as e:
                    readers, readers_error = [], str(e)
            else:
                readers, readers_error = [], None
            devices = self._device_rows(cfg) if (not rbac_filter or rbac.allows(role_id, "devices.paired", rbac.RO)) else []
            if not rbac_filter or rbac.allows(role_id, "system.settings", rbac.RO):
                public_url = (cfg.get("web") or {}).get("public_url") or ""
                station_url = (cfg.get("station") or {}).get("url")
            else:
                public_url = ""
                station_url = ""
            backup_last = self._last_backup() if (not rbac_filter or rbac.allows(role_id, "system.backups", rbac.RO)) else None
            if rbac_filter and not rbac.allows(role_id, "printers.manage", rbac.RO):
                printers_unlocked = False
        from ..setup_console import jobs
        settings_visible = not restricted and (permissions is None or permissions.get("system.settings", rbac.NA) >= rbac.RO)
        inventory_visible = not restricted and (permissions is None or permissions.get("spools.inventory", rbac.NA) >= rbac.RO)
        cloud_reads = {"used": 0, "limit": 0}
        if inventory_visible:
            try:
                cloud_reads = {"used": cli._reads_today(), "limit": cfg["reads_per_day"]}
            except datastore_mode.DatastoreRefused as exc:
                cloud_reads = {"used": None, "limit": cfg["reads_per_day"], "available": False,
                               **datastore_mode.refusal_fields(exc)}
        from ..enterprise.store.restore import command as restore_command
        return {
            "server_name": cfg["server_name"],
            "restore_database": restore_command.page_restore(),     # which restore the Backups group offers
            "address": setup_code.page_url(cfg),
            "code_set": setup_code.is_set(),
            "code_asked": security_limits.code_asked(ent_on, cfg),
            "job_unit": helper.job_unit("*"),       # the unit of a background job; its name goes where the star is
            "enterprise": {
                "enabled": ent_on,
                "login_required": multiuser and pub_user is None,
                "restricted": restricted,
                "rbac": rbac_on,
                "saml_sso": bool(toggles.get("saml_sso")),
                "oidc_sso": bool(toggles.get("oidc_sso")),
                "ldap_sso": bool(toggles.get("ldap_sso")),
                "admins_local_only": bool(pub.admins_local_only) if pub is not None else False,
                "user": pub_user,
                "permissions": permissions,
            },
            "enterprise_user": pub_user,
            "appearance": {"theme": config.look(cfg)},
            "version": __version__,
            "mode": modules.mode_of(on),
            "modes": [{"name": n, "modules": sorted(m), "here": "server" in m} for n, m in modules.MODES.items()],
            "modules": [
                {
                    "name": n,
                    "title": m.title,
                    "description": m.description,
                    "needs": modules.needs_of(n),
                    "optional_ai": m.optional_ai,
                    "on": n in on,
                }
                for n, m in modules.MODULES.items()
            ],
            "anthropic": {"set": settings_visible and _present(cli.KEY_FILE), "ai_intake": "ai_intake" in on},
            "passphrase": {"set": settings_visible and _present(cli.WEB_PASSPHRASE), "web": "web" in on},
            "reader_install_pending": getting_started.reader_install_pending(cfg),
            "history": self.history,
            "local_intake_token": {"set": settings_visible and _present("local_intake_token"), "on": "local_intake" in on},
            "printers": {
                "on": bool(self.families),
                "bambu": "bambu" in self.families,
                "klipper": "klipper" in self.families,
                "list": self._printer_rows(unlocked=printers_unlocked, names=True),
                **({"extension_families": self.printers.extension_catalogue()}
                   if isinstance(self.printers, printer_family.Printers) and self.printers.extension_names()
                   else {}),
            },
            "printers_redacted": not printers_unlocked,
            "readers": {"list": readers, "error": readers_error},
            "devices": devices,
            "web": {"public_set": bool((cfg.get("web") or {}).get("public_url")), "public_url": public_url},
            "station": {"url": station_url},
            "apply": jobs.view(0, with_text=False),
            "backup": {"last": backup_last},
            "cloud_reads": cloud_reads,
            **demo.state(),
            "demo_available": demo.available(on, page_route=self.demo_route, inventory=self.inventory_client),
        }

    def _device_rows(self, cfg: dict) -> list[dict]:
        devs = pairing.devices()
        reach = station_reach(devs, (cfg.get("station") or {}).get("url"))
        return [
            {
                "id": d["id"],
                "name": d["name"],
                "type": d.get("type"),
                "paired": _fmt_time(d["paired"]),
                "last_seen": _fmt_time(d["last_seen"]),
                "reachable": reach.get(d["id"]),
                "built_in": d["name"] in BUILT_IN_DEVICES,
            }
            for d in devs
        ]

    def _state(self, *, unlocked: bool = True, user: dict | None = None) -> dict:
        from ..setup_console import overview, summaries
        out = self._state_body(unlocked=unlocked, user=user)
        if (out.get("enterprise") or {}).get("restricted"):
            # the held-back reply (sign-in page, restricted session) shows no live line: the Recent one is the newest
            # intake record's spool id and time, the others count printers, devices and checks
            out["summaries"] = dict.fromkeys(summaries.SECTIONS)
            return out
        out["summaries"] = summaries.build(out, overview.summary_rows(self))
        permissions = (out.get("enterprise") or {}).get("permissions")
        if permissions is not None:
            for section, actions in _SUMMARY_READ_PERMISSIONS.items():
                if not any(permissions.get(action, rbac.NA) >= rbac.RO for action in actions):
                    out["summaries"][section] = None
        return out

    async def state(self, request: Request, body: dict):
        unlocked = True if request.method == "POST" else await self._is_unlocked(
            request, allow_explicit_in_enterprise=False, propagate_explicit_refusal=True
        )
        user = getattr(request.state, "enterprise_user", None)
        return await anyio.to_thread.run_sync(lambda: self._state(unlocked=unlocked, user=user))

    async def preview(self, request: Request, body: dict):
        if "mode" in request.query_params:
            from ..setup_console import modes
            return await anyio.to_thread.run_sync(modes.preview, request.query_params["mode"])
        name = request.query_params.get("name", "")
        if name not in modules.MODULES:
            raise Refused(400, "no such module")
        cfg = await anyio.to_thread.run_sync(config.load)
        on = modules.enabled(cfg)
        if name == "server" and "server" in on:
            return {
                "name": name, "on": False, "notes": [], "after": sorted(on), "needs": [],
                "refused": "this page is the server module's: switch it off at the server: sudo spoolwarden features off server",
                "code": "server_module",
            }
        chosen, notes = modules.toggle(on, name)
        if "ai_intake" in chosen - on:   # RTA-X0224: warned, not refused
            try:
                if not _present("anthropic_key", strict=True):
                    notes = [*notes, "No Anthropic API key is set: Cloud reads no labels until you set one in Settings, "
                                     "Label Reader."]
            except datastore_mode.DatastoreRefused as exc:
                notes = [*notes, _reader_warning(exc)]
        conflict = hubport.remote_conflict(cfg) if name == "remote" and name in chosen else None
        if conflict:
            return {"name": name, "on": False, "notes": [], "after": sorted(on), "needs": [], "refused": conflict, "code": "remote_443"}
        drain = None
        if "print_management" in on and on - chosen:
            drain, refused = await anyio.to_thread.run_sync(_drain_before, cfg, chosen)
            if refused:
                return {"name": name, "on": False, "notes": [], "after": sorted(on), "needs": [], "refused": refused,
                        **({"code": f"print_drain_{drain}"} if drain else {})}
        needs = [
            {"key": k, "prompt": modules._SETTING_PROMPTS[k].rstrip(": ")}
            for k in modules.missing_settings(chosen, cfg) if k != "station.allow"
        ]
        kept = modules.kept_note(set(on) - set(chosen))   # what each feature this switches off leaves on the Hub
        return {"name": name, "on": name in chosen, "notes": notes, "after": [n for n in modules.MODULES if n in chosen], "needs": needs, "refused": None,
                "kept": kept, **({"drain": drain} if drain else {})}

    async def apply_get(self, request: Request, body: dict):
        from ..setup_console import jobs
        return await jobs.read(self, request, body)

    async def code_check(self, request: Request, body: dict):
        if not await self._code_asked():
            return {"ok": True}
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            raise Refused(403, NEED_CODE, field="code")
        if code.startswith(trusted.PREFIX):
            raise Refused(400, "type the setup code", field="code")
        try:
            await self._helper({"op": "check", "code": code, "client": self._client_key(request)})
        except Refused as e:
            e.extra.setdefault("field", "code")
            raise
        return {"ok": True}

    async def key_set(self, request: Request, body: dict):
        had = _present("anthropic_key", strict=True)
        await self._helper({"op": "key_set", "code": body.get("code", ""), "key": body.get("key")})
        self.audit(request, "anthropic key replaced" if had else "anthropic key set")
        return {"ok": True, "set": True}

    async def key_remove(self, request: Request, body: dict):
        r = await self._helper({"op": "key_remove", "code": body.get("code", "")})
        if r.get("removed"):
            self.audit(request, "anthropic key removed")
        return {"ok": True, "set": False}

    def _gap(self) -> None:
        now = time.monotonic()
        if now - self.last_check < CHECK_GAP:
            raise Refused(429, f"wait {CHECK_GAP:.0f} s between checks")
        self.last_check = now

    async def key_check(self, request: Request, body: dict):
        from .. import cli
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        self._gap()
        ok, text = await anyio.to_thread.run_sync(cli.check_key, self.client_factory)
        return {"ok": ok, "text": text}

    def _manager(self, family: str = "bambu"):
        if self.printers is None or family not in self.families:
            raise Refused(409, f"the {'printers' if family == 'bambu' else family} module is off on this server")
        return self.printers

    def _entry(self, serial: str) -> registry.Printer:
        p = registry.load().get(serial)
        if p is None:
            raise Refused(404, "no such printer")
        self._manager(p.family)
        return p

    @staticmethod
    def _serial(request: Request) -> str:
        s = request.path_params["serial"]
        if not registry.SERIAL.fullmatch(s):
            raise Refused(404, "no such printer")
        return s

    @staticmethod
    def _access_code(body: dict) -> str:
        return check_access_code(body)

    @staticmethod
    def _opt_text(body: dict, key: str, limit: int = 64) -> str:
        return opt_text(body, key, limit)

    async def printer_add(self, request: Request, body: dict):
        fam = body.get("family", "bambu")
        if fam != "bambu":
            if (not isinstance(fam, str) or fam == "klipper"
                    or not isinstance(self.printers, printer_family.Printers)
                    or fam not in self.printers.extension_names()):
                raise Refused(400, "unknown printer family", field="family")
            if demo.is_on():
                raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
            if set(body) - {"code", "family", "candidate", "name"}:
                raise Refused(400, "extension onboarding accepts only family, candidate and name")

            def add_extension():
                try:
                    result = onboarding.onboard(self.printers, fam, body.get("candidate"), body.get("name"))
                except registry.AlreadyConfigured:
                    raise Refused(409, "this printer is already set up") from None
                except (ValueError, printer_family.NotSupported, printer_family.ModuleOff):
                    raise Refused(400, "invalid printer candidate or provider response") from None
                self.printers.sync()
                return result.serial

            serial = await anyio.to_thread.run_sync(add_extension)
            self.audit(request, f"printer {serial} added")
            return {"ok": True, "serial": serial}
        manager = self._manager()

        def run() -> dict:
            r = bambu_add_by_address(body, allow_replace=True, inventory_client=self.inventory_client)
            manager.sync()
            return r
        r = await anyio.to_thread.run_sync(run)
        self.audit(request, f"printer {r['serial']} {'replaced' if r['replaced'] else 'added'}")
        return {"ok": True, "serial": r["serial"], **({"note": r["note"]} if r["note"] else {})}

    async def printer_code(self, request: Request, body: dict):
        serial, access = self._serial(request), self._access_code(body)

        def run() -> None:
            p = registry.load().get(serial)
            if p is not None and p.family == "klipper":
                raise Refused(400, "a Klipper printer has no Access Code (a Moonraker API key instead, when it wants one)")
            manager = self._manager()
            if p is None:
                raise Refused(404, "no such printer")
            registry.set_code(serial, access, replace=True)
            manager.sync()
        await anyio.to_thread.run_sync(run)
        self.audit(request, f"printer {serial} access code replaced")
        return {"ok": True}

    async def printer_test(self, request: Request, body: dict):
        from ..bridge import tlspin
        serial = self._serial(request)
        if demo.is_on():
            raise Refused(409, demo.NOT_IN_DEMO, code=demo.NOT_IN_DEMO_CODE)
        await anyio.to_thread.run_sync(self._entry, serial)
        self._gap()

        def run() -> dict:
            p = self._entry(serial)
            manager = self.printers
            state = manager.state(serial) if p.configured else "not_configured"
            if p.family == "klipper":
                return self._moonraker_test(p, state)
            if p.family != "bambu":
                # Never send a Bambu TLS probe to a contributed printer.
                raise Refused(409, "this printer family has no native connection test")
            try:
                fp = tlspin.leaf_fp(p.ip, PRINTER_PORT)
            except OSError as e:
                return {"reachable": False, "state": state, "text": f"no answer from {p.ip}:{PRINTER_PORT} ({type(e).__name__}): check that it is on"}
            cert = (
                "matches the pinned one" if fp == p.cert_fp
                else "not pinned yet (pinned at the first connection)" if not p.cert_fp
                else "differs from the pinned one: if the printer was not reset, check its IP before re-adding"
            )
            return {"reachable": True, "state": state, "text": f"{p.ip} answers; its certificate {cert}"}
        return await anyio.to_thread.run_sync(run)

    @staticmethod
    def _moonraker_test(p: registry.Printer, state: str) -> dict:
        where = f"{p.host}:{p.port}"
        try:
            info = Moonraker(p.host, p.port, p.api_key, timeout=5.0).info()
        except Unauthorized:
            return {"reachable": True, "state": state, "text": f"Moonraker at {where} answers but wants an API key: set it on this printer's row"}
        except Offline:
            return {"reachable": False, "state": state, "text": f"no answer from Moonraker at {where}: check that the printer is on and the address"}
        except MoonrakerError as e:
            why = " (HTTP 404)" if isinstance(e, NotFound) else ""
            return {"reachable": False, "state": state, "text": f"{where} answers, but not as Moonraker{why}"}
        klippy = info.get("state") if isinstance(info, dict) else None
        klippy = klippy if isinstance(klippy, str) and klippy.isprintable() else "unknown"
        return {"reachable": True, "state": state, "text": f"Moonraker at {where} answers; Klipper is {klippy[:32]}"}

    async def printer_forget(self, request: Request, body: dict):
        serial = self._serial(request)

        proof = self._helper_proof(body)

        def run() -> tuple[bool, str]:
            from .. import moonraker_takeover
            p = self._entry(serial)
            try:
                with moonraker_takeover.registering(proof):
                    gone = registry.remove(serial)
            except registry.RenameBlocked as e:
                raise Refused(409, str(e)) from None
            if gone and p.family in ("bambu", "klipper"):
                from ..bridge import auto_slot
                auto_slot.default_store().drop_printer(serial)
            self.printers.sync()
            return gone, " ".join(moonraker_takeover.take_notes())      # what the Klipper listener did about it
        gone, listener = await anyio.to_thread.run_sync(run)
        if not gone:
            raise Refused(404, "no such printer")
        self.audit(request, f"printer {serial} forgotten")
        return {"ok": True, **({"listener": listener} if listener else {})}

    async def passphrase(self, request: Request, body: dict):
        had = _present("web_passphrase")
        await self._helper({"op": "passphrase_set", "code": body.get("code", ""), "passphrase": body.get("passphrase")})
        self.audit(request, "web passphrase replaced" if had else "web passphrase set")
        return {"ok": True, "set": True}

    async def local_intake_token(self, request: Request, body: dict):
        had = _present("local_intake_token", strict=True)
        await self._helper({"op": "local_intake_token_set", "code": body.get("code", ""), "token": body.get("token")})
        self.audit(request, "local reader token replaced" if had else "local reader token set")
        return {"ok": True, "set": True}

    async def local_intake_token_remove(self, request: Request, body: dict):
        r = await self._helper({"op": "local_intake_token_remove", "code": body.get("code", "")})
        if r.get("removed"):
            self.audit(request, "local reader token removed")
        return {"ok": True, "set": False}

    async def reader_add(self, request: Request, body: dict):
        name = self._opt_text(body, "name")

        def run():
            try:
                return reader_tokens.TokenStore().issue(name or None)
            except reader_tokens.TokenFileError as e:
                raise Refused(409, f"{e}; nothing was changed") from None
        tid, token = await anyio.to_thread.run_sync(run)
        self.audit(request, f"reader token {tid} made")
        return {
            "ok": True, "id": tid, "name": reader_tokens._clean_name(name), "token": token,
            "note": "Shown only this once: put it in the reader's src/secrets.h as READER_TOKEN, then build and flash (reader/README.md).",
        }

    async def reader_revoke(self, request: Request, body: dict):
        tid = request.path_params["id"]
        if not reader_tokens.TOKEN_ID.fullmatch(tid):
            raise Refused(404, "no such reader token")

        def run() -> bool:
            try:
                return reader_tokens.TokenStore().revoke(tid)
            except reader_tokens.TokenFileError as e:
                raise Refused(409, f"{e}; nothing was changed") from None
        if not await anyio.to_thread.run_sync(run):
            raise Refused(404, "no such reader token")
        self.audit(request, f"reader token {tid} revoked")
        return {"ok": True}

    async def pair(self, request: Request, body: dict):
        kind = body.get("kind", "phone")
        if kind not in KINDS:
            raise Refused(400, "kind must be phone, pc, station or home-assistant")
        control = bool(body.get("control")) and kind == "home-assistant"
        role = pairing.HA_CONTROL_ROLE if control else pairing.VIEWER_ROLE if kind == "home-assistant" else None

        def run() -> dict:
            try:
                scope = "station" if kind == "station" else pairing.PC_SYNC_SCOPE if kind == "pc" else None
                pr = pairing.issue(device_hint=KINDS[kind], role=role, scope=scope)
            except pairing.PairingError as e:
                raise Refused(503, str(e)) from None
            fp = pairing.fingerprint((config.paths().etc / "cert.pem").read_bytes())
            return {
                "code": pr.code, "link": pr.qr, "qr_svg": qr_svg(pr.qr) if kind == "phone" else None,
                "fingerprint": " ".join(fp[i:i + 4] for i in range(0, len(fp), 4)),
                "expires_in": max(0, int(pr.expires - time.time())),
            }
        r = await anyio.to_thread.run_sync(run)
        self.audit(request, f"pairing started ({kind})")
        return {"ok": True, "kind": kind, **r}

    async def device_revoke(self, request: Request, body: dict):
        did = request.path_params["id"]
        if any(d["id"] == did and d["name"] in BUILT_IN_DEVICES for d in await anyio.to_thread.run_sync(pairing.devices)):
            raise Refused(409, "this is one of the server's own pairings (its phone web app, or its command line) reaching its API; it pairs again when next needed, so there is nothing to unpair")
        if not ENTRY.fullmatch(did) or not await anyio.to_thread.run_sync(pairing.revoke, did):
            raise Refused(404, "no such paired device")
        self.audit(request, f"paired device {did} revoked")
        return {"ok": True}

    async def module(self, request: Request, body: dict):
        name, on = body.get("name"), body.get("on")
        # the helper has no network: the SIEM notice of an Enterprise switch-off is given here, once the helper has
        # accepted and saved the change, to the target set before it
        before = None
        if name == "enterprise" and on is False:
            def state():
                from ..enterprise import siem
                try:
                    return siem.audit_state()
                except Exception:  # noqa: BLE001 - no readable policy: nothing can be forwarding
                    return None
            before = await anyio.to_thread.run_sync(state)
        async def give_notice():
            def notice():
                from ..enterprise import siem
                siem.notice_module_switched_off(before)
            await anyio.to_thread.run_sync(notice)

        # the notice belongs to the call that saved the switch-off: the helper says this call changed it, or failed
        # after the save with the code of a saved change (the apply job did not start); no other answer gives one
        try:
            r = await self._helper({"op": "module", "code": body.get("code", ""), "name": name, "on": on, "settings": body.get("settings")})
        except Refused as e:
            if before is not None and e.status == 500 and e.extra.get("code") == "saved_not_applied":
                await give_notice()
            raise
        if before is not None and r.get("changed"):
            await give_notice()
        if r.get("changed"):
            self.audit(request, f"module {name} switched {'on' if on else 'off'}")
        return {"ok": True, "changed": bool(r.get("changed")), "notes": r.get("notes") or []}

    async def print_drain_end(self, request: Request, body: dict):
        r = await self._helper({"op": "print_drain_end", "code": body.get("code", "")})
        if r.get("changed"):
            self.audit(request, "print management drain ended")
        return {"ok": True, "changed": bool(r.get("changed"))}

    async def setting(self, request: Request, body: dict):
        key = body.get("key")
        await self._helper({"op": "setting", "code": body.get("code", ""), "key": key, "value": body.get("value")})
        self.audit(request, {"web.public_url": "web public address", "station.url": "station address"}.get(key, "setting") + " changed")
        return {"ok": True}

    async def apply_start(self, request: Request, body: dict):
        word = body.get("trail_word")
        req = {"op": "apply", "code": body.get("code", "")}
        if word is not None:        # the owner's word for breaks in the event trail; the helper checks who may give it
            if not isinstance(word, str) or not word.strip():
                raise Refused(400, "trail_word must be text", field="trail_word")
            req["trail_word"] = word.strip()
        await self._helper(req)
        self.audit(request, "modules apply started")
        return {"ok": True}


class AlreadySetUpError(Exception):
    """Raised when `bambu_add_by_address(..., allow_replace=False)` hits an already configured printer."""


def check_access_code(body: dict) -> str:
    code = body.get("access_code")
    code = code.strip() if isinstance(code, str) else ""
    if not registry.ACCESS_CODE.fullmatch(code):
        raise Refused(400, registry.BAD_ACCESS_CODE, field="access_code")
    return code


def opt_text(body: dict, key: str, limit: int = 64) -> str:
    v = body.get(key)
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > limit or not v.isprintable():
        raise Refused(400, f"{key} must be text", field=key)
    return v.strip()


def bambu_add_by_address(body: dict, *, allow_replace: bool = True, inventory_client=None) -> dict:
    ip = hostaddr.clean(body.get("address", body.get("ip")))
    problem = hostaddr.form_error(ip)
    if problem:
        raise Refused(400, f"{problem} (on the printer: Settings > Network)", field="address")
    access = check_access_code(body)
    name, model = opt_text(body, "name"), opt_text(body, "model", 32)
    typed = opt_text(body, "serial").upper()
    _, problem, note = hostaddr.inspect(ip)
    if problem:
        raise Refused(400, problem, field="address")
    try:
        seen, why = setup_serial(ip), ""
    except OSError as e:
        seen, why = None, f"the printer at {ip} did not answer ({type(e).__name__})"
        if body.get("require_certificate") is True:
            raise Refused(400, why, field="address") from None
    if seen and typed and seen != typed:
        raise Refused(400, f"the printer at {ip} names itself {seen}, not {typed}: check the address", field="address")
    serial = seen or typed
    if not serial:
        raise Refused(400, (why or f"the printer at {ip} did not name its serial") + "; type the serial number (on the printer: Settings > Device)", field="serial")
    problem = registry.check_fields(serial, access)
    if problem:
        raise Refused(400, problem, field="serial")
    old = registry.load().get(serial)
    if not allow_replace and old is not None and old.configured:
        raise AlreadySetUpError(serial)
    name_or_discovered = name or (old.name if old is not None and not old.configured else "")
    try:
        registry.add_bambu(serial, name_or_discovered, model or (old.model if old else ""), ip, access,
                           inventory_client=inventory_client)
    except registry.RenameBlocked as e:
        raise Refused(409, str(e), field="name") from None
    return {"serial": serial, "replaced": old is not None and old.configured, "note": note}


def setup_serial(ip: str, timeout: float = 5) -> str | None:
    from ..bridge import tlspin
    cn = tlspin._cn(tlspin._leaf_der(ip, PRINTER_PORT, timeout))
    return cn if cn and registry.SERIAL.fullmatch(cn) else None


def routes(printers=None, **kw) -> list[Route]:
    return SetupPage(printers, **kw).routes()
