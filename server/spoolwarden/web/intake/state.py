"""Shared constants, UI metadata, auth/RBAC state, and caching helpers for the intake web app."""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import math
import re
import struct
import time
import zlib
from pathlib import Path
from urllib.parse import quote

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ... import audit_read, config, datastore_mode, event_sink, lan
from ...core.constants import BodyLimit, Timeouts
from ...intake import CapReached
from .. import pages
from ..errors import Problem

log = logging.getLogger(__name__)

MAX_HINT = 2000
POLICY_UNREADABLE = "policy_unreadable"  # StoreUnavailable.reason of a stored policy that cannot be read (F31)
POLICY_REPAIRABLE = (POLICY_UNREADABLE, "policy_missing")  # the reasons `enterprise policy repair` clears: damaged, blank or none
EXPORT_MAX = 20 * 1024 * 1024  # a CSV passed on to a phone: larger is refused, not cut
STATIC = Path(__file__).resolve().parent.parent / "static"

EVENT_PARAMS = ("since", "since_at", "kinds", "limit", "newest", "alert", "client")
EVENT_WAIT_MAX = min(20.0, Timeouts.HTTP_LONG)
ACTIVITY_PARAMS = ("subject", "actor", "kinds", "since", "limit", "newest")
EVENT_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
EXPORT_SETS = {"usage": "usage.csv", "recent": "recent.csv", "spoolman-spools": "spoolman-spools.csv",    # CSV set name -> download file name
               "inventory-spools": "inventory-spools.csv"}
VOICE_API = "/api/voice"

LANG_CODE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")
LABEL_SIZES = ("62x29", "50x30", "a4-63x34", "a4-70x37", "letter-66x25")
LABEL_IDS = re.compile(r"[1-9]\d{0,8}(?:,[1-9]\d{0,8}){0,99}")
STUB_TEXTS = {
    "labels_bad_size": "The size must be 62x29, 50x30, a4-63x34, a4-70x37 or letter-66x25.",
    "labels_bad_ids": "Give the spool numbers as ids=<n,n,...>, whole numbers of 1 or more.",
    "web_answer_too_large": "The Hub's answer is too large to pass on.",
    "language_not_found": "There is no such language.",
}

JSON_BODY_CAP = BodyLimit.SMALL_JSON
ACCEPT_BODY_CAP = BodyLimit.LARGE_JSON      # an accept of up to 2000 preset names, as the Hub takes them
RAW_STRINGS_CAP = 2 * BodyLimit.LARGE_JSON
RAW_LABEL_CAP = BodyLimit.LARGE_JSON

HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
        "connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; form-action 'self'; "
        "base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


def _auth_on(load_config) -> bool:
    """Whether the intake's gate reads the database policy. Damaged settings do not stop it; `_need_settings` refuses
    whoever passes the gate."""
    from ... import enterprise
    if load_config is config.load:
        load_config = config.load_bootstrap     # the gate needs `modules` only, a file key
    return enterprise.sign_in_gate(load_config)[0]


def icon_png(size: int = 180) -> bytes:
    """Home-screen icon: a filament spool (rings) drawn without image libraries."""
    rows, c = [], (size - 1) / 2
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5 / c
            if d > 0.86 or d < 0.2:
                px = (24, 28, 36)
            elif d > 0.78 or d < 0.3:
                px = (210, 214, 222)  # flanges and hub
            else:
                px = (46, 140, 214) if int(d * 40) % 2 else (58, 156, 230)
            row += bytes(px)
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )


def _num(b: dict, key: str) -> float | None:
    """An optional number field: blank is None; NaN/infinity are refused."""
    v = b.get(key)
    if v in (None, ""):
        return None
    try:
        if isinstance(v, bool):
            raise ValueError
        n = float(v)
    except (TypeError, ValueError):
        raise Problem(f"{key} must be a number", key) from None
    if not math.isfinite(n):
        raise Problem(f"{key} must be a number", key)
    return n


def _ids(b: dict) -> list[int]:
    ids = b.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise Problem("ids must be a list of Spoolman filament ids")
    return ids


def _text(b: dict, key: str, *, required: bool = True) -> str:
    v = b.get(key)
    if v is None and not required:
        return ""
    if not isinstance(v, str) or (required and not v.strip()):
        raise Problem(f"{key} must be text", key)
    return v.strip()


class SessionEnded(Exception):
    """The session that passed the sign-in check is no longer valid when the policy is read in its name."""


class KitCap:
    """The kit server's daily label-read cap, taken and refunded through its API."""

    def __init__(self, kit):
        self.kit, self.ticket = kit, None

    def take(self) -> None:
        from ..slots import SlotError

        try:
            self.ticket = self.kit.post("/api/intake/cap/take", {}).get("ticket")
        except SlotError as e:
            if e.code == "daily_cap" or e.http == 429:
                raise CapReached(str(e)) from None
            raise

    def refund(self) -> None:
        ticket, self.ticket = self.ticket, None
        if ticket:
            self.kit.post("/api/intake/cap/refund", {"ticket": ticket})


def _app_name(shared: dict) -> str:
    """The product name from the string catalogue (shared_static/strings.js)."""
    m = re.search(r'^\s*"app_name":\s*("(?:[^"\\]|\\.)*")', shared.get("strings.js", b"").decode("utf-8"), re.M)
    return json.loads(m.group(1)) if m else "Hub"


def _colours(shared: dict) -> dict:
    """Every theme's (surface, bg) in light and dark, read from tokens.css."""
    css = shared.get("tokens.css", b"").decode("utf-8")

    def block(head: str) -> dict:
        m = re.search("^" + re.escape(head) + r" \{(.*?)^\}", css, re.M | re.S)
        return dict(re.findall(r"^\s*--(bg|surface):\s*(#[0-9a-fA-F]{3,8});", m.group(1), re.M)) if m else {}

    out = {}
    for look in config.LOOKS:
        sel = ":root" if look == "console" else f':root[data-look="{look}"]'
        dark_sel = ':root[data-theme="dark"]' if look == "console" else sel + '[data-theme="dark"]'
        light, dark = block(sel), block(dark_sel)
        out[look] = {
            "light": (light.get("surface", "#181c24"), light.get("bg", "#181c24")),
            "dark": (
                dark.get("surface", light.get("surface", "#181c24")),
                dark.get("bg", light.get("bg", "#181c24")),
            ),
        }
    return out


def _policy_unreadable(exc: BaseException | None) -> bool:
    """Is `exc` the refusal of a stored policy that is damaged, blank or missing (`enterprise policy repair` clears it)?"""
    return getattr(exc, "reason", None) in POLICY_REPAIRABLE


def _busy_reason(exc: BaseException | None) -> str | None:
    """The reason of a busy database (errors.busy_reason), else None; None without the Enterprise store."""
    try:
        from ...enterprise.store.errors import busy_reason
    except ImportError:
        return None
    return busy_reason(exc) if exc is not None else None


class IntakeStateMixin:
    """Enterprise auth, RBAC, step-up, LAN/host gating, language, and cache helpers."""

    LANG_CODE = LANG_CODE
    LABEL_SIZES = LABEL_SIZES
    LABEL_IDS = LABEL_IDS
    STUB_TEXTS = STUB_TEXTS
    EVENT_PARAMS = EVENT_PARAMS
    EVENT_WAIT_MAX = EVENT_WAIT_MAX
    ACTIVITY_PARAMS = ACTIVITY_PARAMS
    EVENT_ID = EVENT_ID
    EXPORT_SETS = EXPORT_SETS
    VOICE_API = VOICE_API

    def _lan(self, request: Request) -> bool:
        return lan.is_lan(request.client.host if request.client else "", self.nets)

    def _origin_ok(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if self.origin:
            return origin == self.origin
        return bool(origin) and origin == f"https://{request.headers.get('host', '')}"

    def _cached_kit(self, name: str, path: str, ttl: float):
        """The Hub's answer to `path`, kept `ttl` seconds; falls back to cached value on error."""
        now = time.monotonic()
        hit = self._kit_cache.get(name)
        if hit and now - hit[0] < ttl:
            return hit[1]
        try:
            data = self.kit.get(path)
        except Exception:  # noqa: BLE001 - the page still opens: English, no banner
            data = hit[1] if hit else None
        self._kit_cache[name] = (now, data)
        return data

    def _language_for(self, request: Request) -> str:
        """Determine the display language for the current phone request."""
        want = request.cookies.get("spoolwarden_lang", "")
        accepted = [
            c
            for c in (p.split(";")[0].strip().lower() for p in request.headers.get("accept-language", "").split(","))
            if c and c != "*"
        ]
        if want == "en" or (want in ("", "auto") and accepted[:1] and accepted[0].split("-")[0] == "en"):
            return "en"
        data = self._cached_kit("languages", "/api/languages", 60)
        rows = data.get("languages") if isinstance(data, dict) else None
        have = {
            row["code"].lower(): row["code"]
            for row in rows or []
            if isinstance(row, dict)
            and row.get("installed")
            and isinstance(row.get("code"), str)
            and self.LANG_CODE.fullmatch(row["code"].lower())
        }
        if want.lower() in have:
            return have[want.lower()]
        for code in accepted:
            if code in have:
                return have[code]
            if code.split("-")[0] == "en":
                return "en"
            if code.split("-")[0] in have:
                return have[code.split("-")[0]]
        hub = (data.get("hub") if isinstance(data, dict) else None) or ""
        return have.get(hub.lower(), "en")

    def _strings_src(self, lang: str) -> str | None:
        return None if lang == "en" else f"{self.base}/api/strings/{lang}.js"

    def _demo_on(self) -> bool:
        data = self._cached_kit("hub", "/api/hub", 10)
        return isinstance(data, dict) and data.get("demo") is True

    @staticmethod
    def _is_store_unavailable(exc: BaseException) -> bool:
        from ... import datastore_mode
        if datastore_mode.refusal_from(exc) is not None:   # a database mode refusal: 503 with its reason (NV13)
            return True
        try:
            from ...enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable, busy_reason

            return (isinstance(exc, (StoreUnavailable, RoleCheckError, SchemaIncompatibleError))
                    or busy_reason(exc) is not None)
        except Exception:  # noqa: BLE001
            return False

    def _db_unavailable_page(self, request: Request, exc: BaseException | None = None) -> HTMLResponse:
        from ... import datastore_mode
        refused = datastore_mode.refusal_from(exc) if exc is not None else None
        fields = datastore_mode.refusal_fields(refused) if refused is not None else None
        busy = refused is None and _busy_reason(exc) is not None
        rights = False    # a rights check refused: the database answers
        if refused is None and exc is not None:
            from ...enterprise.store.errors import rights_refused
            rights = rights_refused(exc)
        return HTMLResponse(pages.db_unavailable(self.shared, self.base, fields, damaged_policy=_policy_unreadable(exc),
                                                 busy=busy, rights=rights,
                                                 query=request.url.query),
                            503, headers={**HEADERS, "Retry-After": "2", "Cache-Control": "no-store"} if busy else HEADERS)

    @staticmethod
    def _datastore_refusal_json(refused, source: BaseException | None = None) -> JSONResponse:
        """A database mode refusal as the web unit answers it: 503, the reason, its action (NV13); an add that stopped
        part-way also lists the spools it already made."""
        from ... import datastore_mode
        fields = datastore_mode.refusal_fields(refused)
        partial = getattr(source, "partial", None)    # `source` an AddFailed wrapping the refusal: its spools
        extra = {"partial_spool_ids": list(partial.spool_ids)} if partial is not None else {}
        return JSONResponse({"error": fields["message"], **fields, **extra}, 503, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _db_unavailable_json(exc: BaseException | None = None) -> JSONResponse:
        from ... import datastore_mode
        from ...station.page import catalogue_text

        refused = datastore_mode.refusal_from(exc) if exc is not None else None
        if refused is not None:
            return IntakeStateMixin._datastore_refusal_json(refused, exc)

        reason = _busy_reason(exc)
        if reason:
            return JSONResponse(
                {"error": "ent_db_unavailable", "code": "ent_db_unavailable",
                 "message": catalogue_text("ent_db_busy", "Enterprise database is busy. Try again."), "reason": reason},
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "2"},
            )

        switch = datastore_mode.switch_on_refusal()
        if switch is not None:
            fields = datastore_mode.refusal_fields(switch)
            return JSONResponse({"error": fields["code"], **fields}, status_code=503,
                                headers={"Cache-Control": "no-store"})
        damaged = _policy_unreadable(exc)
        if not damaged and exc is not None:
            from ...enterprise.store import errors as store_errors, refused as store_refused
            if store_errors.rights_refused(exc):
                return JSONResponse(
                    {"error": "ent_db_unavailable", "code": "ent_db_unavailable",
                     "message": store_refused.sign_in_words(), **datastore_mode.db_unavailable_fields()},
                    status_code=503, headers={"Cache-Control": "no-store"})
        msg = (catalogue_text(
            "ent_policy_unreadable_banner",
            "The Enterprise policy is damaged. Sign-in and changes are paused until an administrator on the Hub runs: "
            "sudo {command} enterprise policy repair",
        ) if damaged else catalogue_text(
            "ent_db_unavailable_banner",
            "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
        ))
        return JSONResponse(
            {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": msg,
             **({"reason": exc.reason} if damaged else {}), **datastore_mode.db_unavailable_fields()},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    @staticmethod
    def _rel_path(request: Request) -> str | None:
        root_path = (request.scope.get("root_path") or "").rstrip("/")
        raw_path = request.scope["path"]
        if root_path and not (raw_path == root_path or raw_path.startswith(root_path + "/")):
            return None
        return raw_path[len(root_path):] if root_path else raw_path

    def _public_policy(self):
        """Read `ctx.public_policy()` via this unit's read handle."""
        if not _auth_on(self.tools.cfg):
            return None
        from ...enterprise.store import break_glass

        if self._store_process != "web" and break_glass.is_active():
            return None
        from ...enterprise import store

        return store.get(self._store_process).read.public_policy()

    def _need_settings(self) -> None:
        """Refuse a caller who passed the gate while the Hub settings are damaged (503 `recovery_required`). Where the
        mode does not force sign-in, the gate has already read the settings."""
        if datastore_mode.enterprise_auth_forced():
            datastore_mode.read_settings(self.tools.cfg)

    def _enterprise_login_required(self) -> bool:
        pub = self._public_policy()
        return pub is not None and "multiuser_login" in pub.toggles_on

    @staticmethod
    def _builtin_permissions(role_id: str) -> dict[str, int] | None:
        from ...enterprise import rbac

        role = rbac.BUILTIN_ROLES.get(role_id)
        if role is None:
            return None
        return rbac.permission_levels(role["sections"], role["functions"])


    def _session_user(self, request: Request) -> dict | None:
        from ...enterprise import store
        from ...enterprise.sessions import session_token
        from ...enterprise.store.errors import (RoleCheckError, SchemaIncompatibleError, StoreUnavailable,
                                                TransactionConflict)

        tok = session_token(request.cookies)
        if not tok:
            return None
        token_hash = hashlib.sha256(tok.encode("utf-8")).digest()
        try:
            with store.get(self._store_process).read.user(token_hash) as (_tx, row):
                if row is None:
                    return None
                return self._row_to_session_user(row)
        except (StoreUnavailable, TransactionConflict, RoleCheckError, SchemaIncompatibleError):
            raise
        except Exception:  # noqa: BLE001 - invalid/expired session cookie -> None
            return None

    def _row_to_session_user(self, row) -> dict:
        restrictions = tuple(row.restrictions)
        perms = self._builtin_permissions(row.role_id) or {}
        principal = None
        try:
            from ...enterprise.auth.types import Principal

            principal = Principal.from_session(row, perms)
        except Exception:  # noqa: BLE001
            principal = None
        return {
            "id": row.user_id,
            "session_id": row.session_id,
            "username": row.username,
            "source": row.source,
            "role": row.role_id,
            "role_admin_class": bool(row.role_admin_class),
            "kind": row.kind,
            "client_type": row.client_type,
            "auth_method": row.auth_method,
            "amr": list(row.amr),
            "aal": int(row.aal),
            "phishing_resistant": bool(row.phishing_resistant),
            "restrictions": list(restrictions),
            "must_change_password": "change_password" in restrictions,
            "mfa_enroll_required": "enrol_factor" in restrictions,
            "mfa_enrolled": bool(row.has_second_factor),
            "mfa_satisfied": int(row.aal) >= 2,
            "sealed": bool(row.sealed),
            "policy_version": int(row.policy_version),
            "active": True,
            "principal": principal,
        }

    @staticmethod
    def _emit_auth_denied(path: str, method: str, actor: dict) -> None:
        try:
            event_sink.emit("auth.denied", {"type": "hub", "id": path}, {"method": method, "path": path}, actor=actor)
        except Exception as exc:
            from ... import datastore_mode
            if datastore_mode.refusal_from(exc) is not None:
                raise

    @contextlib.contextmanager
    def _session_tx(self, request: Request):
        """The transaction in which this process reads the policy and the custom roles. None in the Hub: it opens its
        own task context. The web unit's only role, `sw_web_r`, may open no task context and reads the policy only as
        the signed-in user, so it reads in that session; a session that ended meanwhile reads nothing."""
        if self._store_process != "web":
            yield None
            return
        from ...enterprise import store
        from ...enterprise.sessions import session_token

        token_hash = hashlib.sha256((session_token(request.cookies) or "").encode("utf-8")).digest()
        with store.get(self._store_process).read.user(token_hash) as (tx, row):
            if row is None:
                raise SessionEnded()
            yield tx

    def _load_policy(self, request: Request) -> dict:
        """The policy in force for a signed-in request, read with this process's own database role."""
        from ...enterprise import policy
        from ...enterprise.store.errors import StoreUnavailable

        try:
            if self._store_process != "web":
                return policy.load_policy()
            with self._session_tx(request) as tx:
                return policy.load_policy(tx=tx, apply_break_glass=False)     # the web unit does not read that switch
        except policy.PolicyError as exc:       # a damaged document is refused like one that is missing
            log.error("the stored Enterprise policy cannot be read: %s", exc)
            raise StoreUnavailable("policy document unreadable", reason=POLICY_UNREADABLE) from exc

    @classmethod
    def _rbac_denied(cls, user: dict, method: str, path: str, session_tx=contextlib.nullcontext) -> bool:
        """Does the user's role lack the right this route needs? `session_tx`: opens the transaction a custom role is
        read in (`_session_tx`); without it the Hub's own task context is used."""
        from ...enterprise import rbac

        perm = rbac.route_permission(method, path)
        if perm is None:
            return True
        fn_key, need = perm
        role_id = str(user.get("role") or "")
        builtin_perms = cls._builtin_permissions(role_id)
        if builtin_perms is not None:
            return builtin_perms.get(fn_key, rbac.NA) < need
        with session_tx() as tx:
            return not rbac.allows(role_id, fn_key, need, tx=tx)

    def _step_up_denied(self, request: Request, user: dict, path: str) -> dict | None:
        """`signin.step_up_requirement` for the session's principal on this route."""
        from ...enterprise import rbac
        from ...enterprise.auth import signin

        perm = rbac.route_permission(request.method, path)
        if perm is None:
            return None
        fn_key, need = perm
        if need < rbac.RW:
            return None
        principal = user.get("principal")
        if principal is None:
            from datetime import datetime, timezone
            from types import SimpleNamespace

            principal = SimpleNamespace(
                type="user",
                source=str(user.get("source") or "local"),
                assurance=SimpleNamespace(
                    aal=int(user.get("aal") or 1),
                    auth_time=datetime.fromtimestamp(0, tz=timezone.utc),
                ),
            )
        return signin.step_up_requirement(fn_key, need, principal, self._load_policy(request))

    @staticmethod
    def _login_redirect(request: Request) -> RedirectResponse:
        target = request.url.path + (("?" + request.url.query) if request.url.query else "")
        return RedirectResponse(f"/auth/login?next={quote(target or '/intake', safe='/')}", status_code=302)

    def _admin_allowlist_denied(self, request: Request) -> bool:
        if not _auth_on(self.tools.cfg):
            return False
        from ...setup_page import SetupPage

        network = self._load_policy(request).get("network") or {}
        allowlist = network.get("admin_allowlist") or []
        if not allowlist:
            return False
        if self._store_process != "web":
            return not SetupPage._admin_ip_allowed(request, allowlist)
        # the Hub's own reading of the trusted proxies needs the Hub's database role: give it the ones just read
        return not SetupPage._admin_ip_allowed(request, allowlist, proxies=network.get("trusted_proxies") or [])

    async def _unsigned_refusal(self, request: Request, refused, unavailable) -> Response | None:
        """With sign-in for several users off whoever comes here can change the Hub, so the admin address list holds
        every caller but this computer. `refused` and `unavailable(exc)` make this route's answers."""
        from ...setup_page import SetupPage

        def denied() -> bool:
            # the web unit's database role reads the policy only in a signed-in session
            if self._store_process == "web" or SetupPage._client_key(request) == "loopback":
                return False
            return self._admin_allowlist_denied(request)

        try:
            return refused() if await anyio.to_thread.run_sync(denied) else None
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return unavailable(exc)
            raise

    @datastore_mode.one_settings_reading
    async def _check_page_access(self, request: Request) -> tuple[dict | None, Response | None]:
        if not self._lan(request):
            return None, self._refusal(request)
        try:
            pub = await anyio.to_thread.run_sync(self._public_policy)
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return None, self._db_unavailable_page(request, exc)
            raise
        user = None
        if pub is not None and "multiuser_login" in pub.toggles_on:
            user, denied = await self._check_enterprise_page_user(request)
            if denied is not None:
                return None, denied
        elif pub is not None:
            denied = await self._unsigned_refusal(
                request, lambda: self._refusal(request, reason="admin IP not allowed"),
                functools.partial(self._db_unavailable_page, request))
            if denied is not None:
                return None, denied
        try:
            await anyio.to_thread.run_sync(self._need_settings)
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return None, self._db_unavailable_page(request, exc)
            raise
        return user, None

    def _page_sign_in(self, request: Request) -> Response:
        """The answer to a page request without a valid session."""
        if self.origin is None:
            return self._login_redirect(request)
        client = request.client.host if request.client else ""
        return HTMLResponse(
            pages.refusal(
                self.shared,
                self.base,
                client,
                reason="sign in required — open the Hub Setup Console to sign in",
            ),
            401,
            headers=HEADERS,
        )

    @staticmethod
    def _session_expired_json() -> JSONResponse:
        return JSONResponse({"error": "session_expired", "code": "session_expired", "message": "sign in required"}, 401)

    async def _check_enterprise_page_user(self, request: Request) -> tuple[dict | None, Response | None]:
        try:
            user = await anyio.to_thread.run_sync(self._session_user, request)
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return None, self._db_unavailable_page(request, exc)
            raise
        if user is None:
            return None, self._page_sign_in(request)
        if user.get("role_admin_class"):
            try:
                ip_denied = await anyio.to_thread.run_sync(self._admin_allowlist_denied, request)
            except SessionEnded:
                return None, self._page_sign_in(request)
            except Exception as exc:  # noqa: BLE001
                if self._is_store_unavailable(exc):
                    return None, self._db_unavailable_page(request, exc)
                raise
            if ip_denied:
                return None, self._refusal(request, reason="admin IP not allowed")
        rel_path = self._rel_path(request) or request.scope["path"]
        user_restrictions = tuple(user.get("restrictions") or ())
        if user_restrictions:
            from ...enterprise.auth import restrictions as auth_restrictions

            if not auth_restrictions.allowed_during_restriction("web_intake", request.method, rel_path, user_restrictions):
                code = auth_restrictions.denial_code(user_restrictions)
                reason = {"must_change_password": "password change required", "mfa_enroll_required": "MFA enrollment required"}.get(code, code)
                return None, self._refusal(request, reason=reason)
        request.state.user = user
        if user.get("principal") is not None:
            request.state.principal = user["principal"]
        return user, None

    async def _authorize_api_user(self, request: Request) -> tuple[dict | None, JSONResponse | None]:
        try:
            user = await anyio.to_thread.run_sync(self._session_user, request)
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return None, self._db_unavailable_json(exc)
            raise
        if user is None:
            return None, self._session_expired_json()
        if user.get("role_admin_class"):
            try:
                ip_denied = await anyio.to_thread.run_sync(self._admin_allowlist_denied, request)
            except SessionEnded:
                return None, self._session_expired_json()
            except Exception as exc:  # noqa: BLE001
                if self._is_store_unavailable(exc):
                    return None, self._db_unavailable_json(exc)
                raise
            if ip_denied:
                return None, JSONResponse({"error": "admin_ip_denied"}, 403)
        rel_path = self._rel_path(request)
        if rel_path is None:
            return None, JSONResponse({"error": "forbidden", "message": "insufficient permission"}, 403)
        denied_resp = await self._check_api_restrictions_and_rbac(request, user, rel_path)
        if denied_resp is not None:
            return None, denied_resp
        request.state.user = user
        if user.get("principal") is not None:
            request.state.principal = user["principal"]
        return user, None

    async def _check_api_restrictions_and_rbac(
        self, request: Request, user: dict, rel_path: str
    ) -> JSONResponse | None:
        user_restrictions = tuple(user.get("restrictions") or ())
        if user_restrictions:
            from ...enterprise.auth import restrictions as auth_restrictions

            if not auth_restrictions.allowed_during_restriction("web_intake", request.method, rel_path, user_restrictions):
                code = auth_restrictions.denial_code(user_restrictions)
                if code == "mfa_enroll_required":
                    return JSONResponse({"error": "mfa_enroll_required", "mfa_enroll_required": True}, 403)
                err = "password_change_required" if code == "must_change_password" else code
                return JSONResponse({"error": err}, 403)
        if not rel_path.startswith("/intake/api/"):
            return None
        try:
            denied = await anyio.to_thread.run_sync(
                self._rbac_denied, user, request.method, rel_path, functools.partial(self._session_tx, request)
            )
            if denied:
                actor = {"type": "user", "id": user["id"], "name": user["username"]}
                await anyio.to_thread.run_sync(self._emit_auth_denied, rel_path, request.method, actor)
                return JSONResponse({"error": "forbidden", "message": "insufficient permission"}, 403)
            step_up = await anyio.to_thread.run_sync(self._step_up_denied, request, user, rel_path)
        except SessionEnded:
            return self._session_expired_json()
        except Exception as exc:  # noqa: BLE001
            if self._is_store_unavailable(exc):
                return self._db_unavailable_json(exc)
            raise
        if step_up is not None:
            from ...enterprise.auth import signin

            return JSONResponse(signin.step_up_body(step_up), 403, headers={"Cache-Control": "no-store"})
        return None

    async def _filter_audit_events(self, request: Request, res):
        """Strip security events unless the signed-in user's role holds enterprise.audit read."""
        if not isinstance(res, dict):
            return res

        def _can_read_audit() -> bool:
            if not audit_read.still_on(_auth_on(self.tools.cfg)):
                return True
            user = getattr(request.state, "user", None)
            if user is None or self._builtin_permissions(str(user.get("role") or "")) is not None:
                return audit_read.may_read(user)      # no custom role: nothing to read in the database
            try:
                with self._session_tx(request) as tx:
                    return audit_read.may_read(user, tx=tx)
            except Exception as exc:  # noqa: BLE001 - a role that cannot be checked reads nothing
                log.warning("intake %s: the audit right could not be checked: %s", request.url.path, exc)
                return False

        if not await anyio.to_thread.run_sync(_can_read_audit):
            audit_read.strip(res)
        return res
