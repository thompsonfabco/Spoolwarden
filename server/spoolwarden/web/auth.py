"""Sign-in for the `web` module (Claude's connector): OAuth 2.1 provider + store, passphrase, LAN-only routes.

A port of filament-ops vm/server.py (Provider, Store, LanOnly, /login), unchanged in behaviour, so a migrated
oauth.json keeps the Claude connector signed in. Claude registers itself (DCR, only its own callbacks), then the
owner approves once on /login, which only answers the home LAN and needs the passphrase. Tokens and codes are
stored as sha256 hashes in one XML file (oauth.xml, 0600; the JSON form of an older release is read once). The phone
web app has no sign-in.

Everything comes in as parameters (public URL, LAN ranges, file paths); the caller reads the config.
"""
from __future__ import annotations

from contextvars import ContextVar
import functools
import hashlib
import hmac
import itertools
import html
import json
import logging
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlencode, urlparse

import anyio
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

__all__ = ["AuthorizationParams", "CALLBACKS", "Lockout", "Provider", "Store", "auth_settings", "check_passphrase",
           "hash_passphrase", "is_lan", "lan_only", "login_routes", "parse_lan"]

log = logging.getLogger(__name__)

CALLBACKS = frozenset({"https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"})
ACCESS_TTL, REFRESH_TTL, CODE_TTL, PENDING_TTL = 3600, 60 * 86400, 300, 600
# Seconds the Hub's answer "this approver is still an administrator" may be reused (F-069; E14 accepts up to 60). 0:
# asked on every use, so the Hub revoking the approver's sessions, disabling or demoting the approver ends the grant
# at once.
APPROVER_TTL = 0
SCOPE = "filament"
# registration and /token answer Anthropic's whole range (any Claude user's web fetch or sandbox can reach them),
# so registrations are bounded: one that never got a token is dropped after an hour, oldest first when full.
# /authorize and /login only answer the LAN (the browser doing the sign-in is always at home).
MAX_CLIENTS, MAX_PENDING, IDLE_CLIENT_TTL = 50, 20, 3600
REUSE_GRACE = 30  # a rotated refresh token seen again later than this means it leaked: end that client's tokens
LOCK_MAX, LOCK_WINDOW = 5, 600
MIN_PASSPHRASE = 12
SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 2 ** 26}
_KEYS = ("clients", "codes", "access", "refresh", "used")
_EXPIRING = ("codes", "access", "refresh", "used")


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _origin(public_url: str) -> str:
    return "{0.scheme}://{0.netloc}".format(urlparse(public_url))


# ---------- LAN (lan.py: the kit server's /setup page uses the same checks) ----------

from ..lan import IPV6_HINT, Networks, is_lan, over_ipv6, parse_lan  # noqa: E402,F401  (re-exported)
from .. import datastore_mode, http_body, moved_store, shared_files  # noqa: E402
from ..profiles import statexml  # noqa: E402
from . import oauth_hub, pages, slots  # noqa: E402

# the web app's refusal page: its own files only, no form
REFUSAL_CSP = "default-src 'none'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


# ---------- store ----------

OLD_FORMAT = {}   # v0.6.2 wrote oauth.json with json.dump(d, f): compact, no newline


# An SDK handler may turn a provider refusal into its own OAuth error before middleware sees it.
request_refusals: ContextVar[list[datastore_mode.DatastoreRefused] | None] = ContextVar("oauth_refusals", default=None)


request_silences: ContextVar[list[slots.SlotError] | None] = ContextVar("oauth_silences", default=None)  # no Hub answer, a 503 or a 403


def _note_silence(exc: slots.SlotError) -> None:
    silences = request_silences.get()
    if (exc.code == "hub_unreachable" or exc.http in (403, 503)) and silences is not None and not silences:
        silences.append(exc)


def _note_refusal(exc: datastore_mode.DatastoreRefused) -> None:
    refusals = request_refusals.get()
    if refusals is not None and not refusals:
        refusals.append(exc)


class _StoreEdit:
    """Use a class so frozen OAuth errors propagate without a generator rewriting their traceback."""

    def __init__(self, store: Store):
        self.store = store  # Store whose lock protects this edit.

    def __enter__(self) -> None:
        self.store.lock.acquire()
        self.owns = False  # this edit read the Hub's state and drops it at its end
        try:
            self.store.guard()
            if self.store._shared is None and self.store.in_hub():
                self.store._shared = self.store._hub_read()
                self.store._base = {k: self.store._shared[k].copy() for k in _KEYS}
                self.owns = True
            # Snapshot for refusal rollback. Provider operations replace entries rather than mutating them.
            self.data = self.store.d  # The guarded view, also needed for rollback after a late seal.
            self.before = {k: self.data[k].copy() for k in _KEYS}
        except BaseException:
            self._drop()
            self.store.lock.release()
            raise

    def _drop(self) -> None:
        if self.owns:
            self.store._shared = self.store._base = None

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if isinstance(exc, datastore_mode.DatastoreRefused):
                self.data.update(self.before)
        finally:
            self._drop()
            self.store.lock.release()


class Store:
    """Clients, codes and hashed tokens in one XML file (single user, tiny volume; statexml, tag `oauth`). Same data as
    ops oauth.json: clients, codes, access, refresh, used (rotated-out refresh token hashes). `path` is the JSON name
    (`oauth.json`); the XML form is beside it. An old file's "sessions" (the phone web app's sign-ins, gone) is dropped
    on load. The JSON form of an older release is read once when there is no XML form, moved to it, and left as it
    was (a rollback finds it).

    ENTERPRISE_PG with `kit`: the same data is the Hub's (`oauth_hub`), read again for every use and changed entry by
    entry; the file is not touched."""

    def __init__(self, path: Path | str, kit=None):
        self.path, self.lock = Path(path), threading.RLock()
        self.hub = oauth_hub.HubState(kit) if kit is not None else None  # the Hub's copy, for ENTERPRISE_PG
        self._shared: dict[str, dict[str, Any]] | None = None  # the Hub's state while an edit runs
        self._base: dict[str, dict[str, Any]] | None = None  # that state as it was read, what save() compares with
        self._data: dict[str, dict[str, Any]] | None = None  # Only read OAuth state on first use.
        self.pending: dict[str, dict[str, Any]] = {}  # authorize requests waiting on /login (memory only)

    @property
    def d(self) -> dict[str, dict[str, Any]]:
        with self.lock:
            self.guard()
            if self.in_hub():
                return self._shared if self._shared is not None else self._hub_read()
            if self._data is None:
                data = self._load()
                data.pop("sessions", None)
                for k in _KEYS:
                    data.setdefault(k, {})
                self.guard()
                self._data = data
            return self._data

    def guard(self) -> None:
        if self.in_hub():
            return
        try:
            datastore_mode.guard_store("C29", statexml.xml_path(self.path))
        except datastore_mode.DatastoreRefused as exc:
            _note_refusal(exc)
            raise

    def in_hub(self) -> bool:
        """True when the state is the Hub's (ENTERPRISE_PG); decided again on every call."""
        if self.hub is None:
            return False
        try:
            return moved_store.in_database("C29")
        except datastore_mode.DatastoreRefused as exc:
            _note_refusal(exc)
            raise

    def _hub_read(self) -> dict[str, dict[str, Any]]:
        try:
            return self.hub.read(_KEYS)
        except slots.SlotError as exc:
            _note_silence(exc)
            raise

    def _hub_save(self, *, revocation: bool = False) -> None:
        """Send what this edit added, replaced and removed. Expired entries are left to the Hub, but a code or refresh
        token taken out is always sent: the Hub checks that it is used once. `revocation`: an entry that is gone already
        is no refusal."""
        if self._shared is None:
            raise RuntimeError("save() needs edit()")
        now, data, put, remove = time.time(), self._shared, {}, {}

        def live(kind: str, entry: dict) -> bool:
            return kind not in _EXPIRING or (entry.get("expires_at") or now + 1) > now

        for k in _KEYS:
            old = self._base[k]
            added = {t: v for t, v in data[k].items() if live(k, v) and old.get(t) != v}
            gone = [t for t, v in old.items() if t not in data[k] and (k in ("codes", "refresh") or live(k, v))]
            if added:
                put[k] = added
            if gone:
                remove[k] = gone
        if not put and not remove:
            return
        try:
            self.hub.change(put, remove, revocation=revocation)
        except slots.SlotError as exc:
            if exc.code == "oauth_used":
                raise TokenError("invalid_grant", "already used") from None
            if exc.code != "hub_unreachable" or not self._hub_has(put):
                _note_silence(exc)
                raise
        self._base = {k: data[k].copy() for k in _KEYS}

    def _hub_has(self, put: dict) -> bool:
        """After a change that got no answer: True when the Hub has all it was to add, so only the answer was lost.
        One read; a change that only removes cannot be told this way."""
        if not put:
            return False
        try:
            state = self.hub.read(_KEYS)
        except slots.SlotError:
            return False

        def kept(kind: str, entry: dict) -> dict:    # a client without a secret is stored without the key
            if kind == "clients" and not entry.get("client_secret"):
                return {k: v for k, v in entry.items() if k != "client_secret"}
            return entry

        return all(state[kind].get(key) == kept(kind, entry)
                   for kind, entries in put.items() for key, entry in entries.items())

    def edit(self) -> _StoreEdit:
        """Recheck under the lock and undo refused token changes before another request sees them."""
        return _StoreEdit(self)

    def _load(self) -> dict[str, Any]:
        """The stored data; a start never fails for it. An XML file that cannot be read gives an empty store (the
        JSON form is older than the XML one: it could bring back a token that was revoked since) and is kept as
        `oauth.xml.unreadable` by the next save."""
        xp = statexml.xml_path(self.path)
        self.guard()
        if xp.exists():
            self.guard()
            d = statexml.read(self.path, mode=0o600, state_owned=False)
            if any(p.startswith(f"{xp} (") for p in statexml.problems()):
                print(f"{xp.name} cannot be read; starting without sign-ins (reconnect in Claude)",
                      file=sys.stderr, flush=True)
                return {}
            return d or {}
        self.guard()
        if not self.path.exists():
            return {}
        try:
            self.guard()
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as e:       # UnicodeDecodeError is a ValueError
            print(f"{self.path.name} cannot be read ({type(e).__name__}); starting without sign-ins "
                  "(reconnect in Claude)", file=sys.stderr, flush=True)
            return {}
        try:
            # the old file stays byte for byte (a rollback reads it); 0600: the helper's default mode is 0644
            self.guard()
            statexml.migrate(self.path, d, mode=0o600, state_owned=False, old_format=OLD_FORMAT)
        except (OSError, statexml.StateXmlError, TypeError, ValueError) as e:
            print(f"{self.path.name} could not be converted ({type(e).__name__}); the next save writes the XML form",
                  file=sys.stderr, flush=True)
        return d

    def save(self, *, revocation: bool = False) -> None:
        """Drop expired entries and write atomically; the file is 0600 from the moment it exists. `revocation`: the
        edit only takes tokens away (see `_hub_save`)."""
        self.guard()
        if self.in_hub():
            self._hub_save(revocation=revocation)
            return
        now = time.time()
        data = self.d
        updated = data.copy()
        for k in _EXPIRING:
            updated[k] = {t: v for t, v in data[k].items() if (v.get("expires_at") or now + 1) > now}
        self.guard()
        statexml.write(self.path, updated, mode=0o600, state_owned=False, old_format=OLD_FORMAT)
        data.update(updated)


# ---------- OAuth provider ----------

class Provider:
    """mcp OAuthAuthorizationServerProvider over a Store.

    `admin_required()` True (the Enterprise module's multi-user login is on): only a grant an enterprise administrator
    approved, and who is one still, counts (F-069, P7). Each grant records the account id of who approved it
    (`approved_by`, set by /login from the Hub's answer); codes, access and refresh tokens without it, or whose
    approver `approver_ok(user_id)` no longer confirms (demoted, disabled, deleted, or the Hub cannot say), are refused
    while multi-user login is on, so the connector must be approved again by an administrator. The Hub also refuses
    an approver whose sessions it revoked after the approval (`approved_at`), and answers only for an approval it
    stamped (`approval`, the Hub's mark kept with the grant). All are checked on every use (the
    approver's answer may be kept `APPROVER_TTL` seconds), off the event loop, so they hold across the toggle going off
    and on."""

    def __init__(self, store: Store, public_url: str, admin_required=None, approver_ok=None, connector_days=None):
        self.store, self.public = store, public_url.rstrip("/")
        self.connector_days = connector_days      # () -> the days without use now set; None: REFRESH_TTL
        self.admin_required = admin_required
        self.approver_ok = approver_ok
        self._approvers: dict[tuple[str, float], tuple[float, bool]] = {}

    def _approver_still(self, user_id: str, approved_at: float, approval: str) -> bool:
        if self.approver_ok is None:
            return False
        now = time.time()
        hit = self._approvers.get((user_id, approved_at, approval))
        if hit is not None and now - hit[0] < APPROVER_TTL:
            return hit[1]
        try:
            ok = bool(self.approver_ok(user_id, approved_at, approval))
        except datastore_mode.DatastoreRefused:
            raise
        except Exception:  # noqa: BLE001 - no answer approves nothing
            ok = False
        if len(self._approvers) > 256:
            self._approvers.clear()
        self._approvers[(user_id, approved_at, approval)] = (now, ok)
        return ok

    def _grant_ok_sync(self, entry: dict) -> bool:
        if self.admin_required is None:
            return True
        try:
            need = bool(self.admin_required())
        except datastore_mode.DatastoreRefused:
            raise
        except Exception:  # noqa: BLE001 - the policy cannot be read: an administrator's approval is asked (fail closed)
            need = True
        if not need:
            return True
        approver = str(entry.get("approved_by") or "")
        try:
            approved_at = float(entry.get("approved_at") or 0)
        except (TypeError, ValueError):
            approved_at = 0.0
        approval = str(entry.get("approval") or "")
        if approver and self._approver_still(approver, approved_at, approval):
            return True
        log.debug("oauth grant refused: not approved by a current administrator")
        return False

    async def _grant_ok(self, entry: dict) -> bool:
        ok = await anyio.to_thread.run_sync(self._grant_ok_sync, dict(entry))
        self.store.guard()
        return ok

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        self.store.guard()
        c = self.store.d["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = {str(u) for u in client_info.redirect_uris or []}
        if not uris or not uris <= CALLBACKS:
            log.debug("oauth register refused: invalid_redirect_uri")
            raise RegistrationError("invalid_redirect_uri", "only Claude's connector callback is accepted")
        st = self.store
        with st.edit():
            # forget clients that never got a token within the hour (abandoned or foreign registrations); when
            # still full, make room by dropping the oldest of those, so a flood can't lock the real connector out
            in_use = {v["client_id"] for v in st.d["refresh"].values()}
            now = time.time()
            idle = sorted((v.get("client_id_issued_at") or 0, k) for k, v in st.d["clients"].items()
                          if k not in in_use)
            drop = [k for t, k in idle if now - t >= IDLE_CLIENT_TTL]
            spare = [k for t, k in idle if k not in drop]
            drop += spare[:max(0, len(st.d["clients"]) - len(drop) - MAX_CLIENTS + 1)]
            for k in drop:
                del st.d["clients"][k]
            if len(st.d["clients"]) >= MAX_CLIENTS:
                log.debug("oauth register refused: max_clients")
                raise RegistrationError("invalid_client_metadata", "too many connected clients")
            st.d["clients"][client_info.client_id] = client_info.model_dump(mode="json")
            st.save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        st, now = self.store, time.time()
        rid = secrets.token_urlsafe(24)
        self.store.guard()
        st.pending = {k: v for k, v in st.pending.items() if v["t"] > now - PENDING_TTL}
        if len(st.pending) >= MAX_PENDING:
            log.debug("oauth authorize refused: max_pending")
            raise AuthorizeError("temporarily_unavailable", "too many sign-ins in progress; try again in 10 minutes")
        st.pending[rid] = {"t": now, "client_id": client.client_id,
                           "client_name": client.client_name or "unknown client",
                           "params": params.model_dump(mode="json")}
        return f"{self.public}/login?{urlencode({'req': rid})}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        self.store.guard()
        c = self.store.d["codes"].get(_h(authorization_code))
        if not c or c["client_id"] != client.client_id or c["expires_at"] < time.time():
            log.debug("oauth code refused: missing_or_expired")
            return None
        if not await self._grant_ok(c):
            return None
        return AuthorizationCode(code=authorization_code,
                                 **{k: v for k, v in c.items()
                                    if k not in ("code", "approved_by", "approved_at", "approval")})

    def _issue(self, client_id: str, scopes: list[str], resource: str | None, approved_by: str = "",
               approved_at: float = 0.0, approval: str = "", ttl: int = REFRESH_TTL) -> OAuthToken:
        st = self.store
        access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(40), int(time.time())
        mark = ({"approved_by": approved_by, "approved_at": float(approved_at), "approval": approval}
                if approved_by else {})
        st.d["access"][_h(access)] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                                      "expires_at": now + ACCESS_TTL, **mark}
        st.d["refresh"][_h(refresh)] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                                        "issued_at": now, "expires_at": now + ttl, "access": _h(access), **mark}
        st.save()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL, refresh_token=refresh,
                          scope=" ".join(scopes))

    async def _refresh_ttl(self) -> int:
        """The seconds without use a connector lasts, as set now; read off the event loop."""
        if self.connector_days is None:
            return REFRESH_TTL
        return await anyio.to_thread.run_sync(self.connector_days) * 86400

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        self.store.guard()
        peek = self.store.d["codes"].get(_h(authorization_code.code))
        ok = peek is not None and await self._grant_ok(peek)       # the Hub is asked outside the store's lock
        ttl = await self._refresh_ttl()
        with self.store.edit():
            c = self.store.d["codes"].pop(_h(authorization_code.code), None)
            if c is None:
                log.debug("oauth code exchange refused: already_used")
                raise TokenError("invalid_grant", "code already used")
            if not ok or c.get("approved_by") != peek.get("approved_by"):
                self.store.save()
                raise TokenError("invalid_grant", "an administrator must approve this connector")
            return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource,
                               str(c.get("approved_by") or ""), float(c.get("approved_at") or 0),
                               str(c.get("approval") or ""), ttl)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        st, key = self.store, _h(refresh_token)
        self.store.guard()
        r = st.d["refresh"].get(key)
        if not r:
            used = st.d["used"].get(key)
            if used and time.time() - used["at"] > REUSE_GRACE:  # replayed: someone else holds a copy
                log.debug("oauth refresh refused: replayed")
                self._end_client(used["client_id"])
            else:
                log.debug("oauth refresh refused: unknown")
            return None
        if r["client_id"] != client.client_id or r["expires_at"] < time.time():
            log.debug("oauth refresh refused: mismatch_or_expired")
            return None
        # fewer days count at once: the token's age is held against the days set now (one from before 0.8.3 has no
        # issue time and was issued REFRESH_TTL before its end)
        if r.get("issued_at", r["expires_at"] - REFRESH_TTL) + await self._refresh_ttl() < time.time():
            log.debug("oauth refresh refused: expired_by_setting")
            return None
        if not await self._grant_ok(r):
            return None
        return RefreshToken(token=refresh_token, client_id=r["client_id"], scopes=r["scopes"],
                            expires_at=r["expires_at"], resource=r.get("resource"))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        st = self.store
        self.store.guard()
        peek = st.d["refresh"].get(_h(refresh_token.token))
        ok = peek is not None and await self._grant_ok(peek)       # the Hub is asked outside the store's lock
        ttl = await self._refresh_ttl()
        with st.edit():
            old = st.d["refresh"].pop(_h(refresh_token.token), None)  # rotate
            if old is None:
                log.debug("oauth refresh exchange refused: already_used")
                raise TokenError("invalid_grant", "refresh token already used")
            st.d["access"].pop(old.get("access", ""), None)
            st.d["used"][_h(refresh_token.token)] = {"client_id": client.client_id, "at": time.time(),
                                                     "expires_at": old["expires_at"]}
            if not ok:
                st.save()
                raise TokenError("invalid_grant", "an administrator must approve this connector")
            return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource,
                               str(old.get("approved_by") or ""), float(old.get("approved_at") or 0),
                               str(old.get("approval") or ""), ttl)

    def _end_client(self, client_id: str) -> None:
        """Revoke every token of a client whose rotated-out refresh token came back (the copy leaked)."""
        st = self.store
        with st.edit():
            for k in ("access", "refresh"):
                st.d[k] = {t: v for t, v in st.d[k].items() if v["client_id"] != client_id}
            st.save(revocation=True)
        print(f"refresh token replay for client {client_id}: all its tokens revoked; reconnect in Claude",
              file=sys.stderr, flush=True)

    async def load_access_token(self, token: str) -> AccessToken | None:
        self.store.guard()
        a = self.store.d["access"].get(_h(token))
        if not a or a["expires_at"] < time.time():
            log.debug("oauth access token refused: missing_or_expired")
            return None
        if not await self._grant_ok(a):
            return None
        return AccessToken(token=token, client_id=a["client_id"], scopes=a["scopes"], expires_at=a["expires_at"],
                           resource=a.get("resource"))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        st = self.store
        with st.edit():
            key = _h(token.token)
            r = st.d["refresh"].pop(key, None)
            st.d["access"].pop(key, None)
            if r:
                st.d["access"].pop(r.get("access", ""), None)
            for k, v in list(st.d["refresh"].items()):  # revoking an access token ends its refresh token too
                if v.get("access") == key:
                    st.d["refresh"].pop(k)
            st.save(revocation=True)


def auth_settings(public_url: str) -> AuthSettings:
    public = public_url.rstrip("/")
    return AuthSettings(issuer_url=public, resource_server_url=f"{public}/mcp", validate_token_resource=False,
                        client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                                              default_scopes=[SCOPE]),
                        revocation_options=RevocationOptions(enabled=True), required_scopes=[SCOPE])


# ---------- passphrase + lockout ----------

def hash_passphrase(text: str) -> str:
    """'salt_hex digest_hex', salted scrypt (the format ops set_passphrase.py writes). ValueError for a passphrase
    shorter than MIN_PASSPHRASE characters: the login form faces the LAN, and five guesses per ten minutes only
    hold against a passphrase worth guessing."""
    if len(text or "") < MIN_PASSPHRASE:
        raise ValueError(f"the passphrase must be at least {MIN_PASSPHRASE} characters")
    salt = secrets.token_bytes(16)
    return f"{salt.hex()} {hashlib.scrypt(text.encode(), salt=salt, **SCRYPT).hex()}"


def check_passphrase(text: str, file: Path | str) -> bool | None:
    """True/False for a right/wrong passphrase; None (falsy) when no passphrase is set or the file is unreadable."""
    try:
        salt, digest = Path(file).read_text(encoding="utf-8").split()
        salt_b = bytes.fromhex(salt)
    except (OSError, ValueError):
        return None
    got = hashlib.scrypt(text.encode(), salt=salt_b, **SCRYPT).hex()
    return hmac.compare_digest(got, digest)


class Lockout:
    """At most LOCK_MAX (or the limit attempt() is given) wrong passphrases per LOCK_WINDOW seconds, counted over the
    whole web module (one shared instance for /login). Global, not per IP: only the LAN can reach the forms anyway.

    A sign-in calls attempt() before the (slow) passphrase check: the attempt is counted at once, under the lock,
    so parallel guesses cannot all pass the check-then-count gap (A-M1); a right passphrase release()s it."""

    def __init__(self, max_fails: int = LOCK_MAX, window: float = LOCK_WINDOW):
        self.max, self.window, self.fails = max_fails, window, []   # fails: [(time, attempt id)]
        self._lock = threading.Lock()
        self._ids = itertools.count()

    def _prune(self) -> None:
        now = time.time()
        self.fails[:] = [f for f in self.fails if f[0] > now - self.window]

    def attempt(self, limit: int | None = None) -> int | None:
        """Count one sign-in attempt; None (and nothing counted) when locked out. Pass the result to release()
        when the passphrase was right, or the check could not run. `limit`: the number now set (None: `max`);
        0 refuses nothing but still counts, so a limit set again sees the earlier failures."""
        limit = self.max if limit is None else limit
        with self._lock:
            self._prune()
            if limit and len(self.fails) >= limit:
                return None
            n = next(self._ids)
            self.fails.append((time.time(), n))
            return n

    def release(self, attempt: int | None) -> None:
        with self._lock:
            self.fails[:] = [f for f in self.fails if f[1] != attempt]


# ---------- sign-in page (LAN only) ----------

# the web app's own files only (stylesheet, appearance script, the Show button's script), no framing, nothing cached;
# the form may only post here and then go on to Claude's callback
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self' " + " ".join(sorted(CALLBACKS)),
    "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff"}


def _prefix(path: str) -> str:
    """The web app's address relative to the page at `path` (behind the proxy the browser's path has a prefix)."""
    return "../" * max(path.count("/") - 1, 0) + "intake"


def _home_only(client: str) -> list[str]:
    return [_say("signin_outside")] + ([IPV6_HINT] if over_ipv6(client) else [])


def _say(key: str, **values: str) -> str:
    return pages.text(pages.catalogue(_shared()), key, **values)


_SHARED: dict = {}


def _shared() -> dict:
    if not _SHARED:
        _SHARED.update(shared_files.load())
    return _SHARED


def _page(paras: list[str] | str, status: int = 200, *, path: str = "/login", heading: str | None = None,
          form: str = "") -> HTMLResponse:
    """The sign-in page on the web app's stylesheet: the mark, an optional heading, plain-text paragraphs
    and the form's markup. Text is escaped here; `form` is markup built by login()."""
    files = _shared()
    cat = pages.catalogue(files)
    paras = [paras] if isinstance(paras, str) else paras
    body = (f"<h1>{html.escape(heading)}</h1>" if heading else "") + "".join(f"<p>{html.escape(t)}</p>" for t in paras)
    return HTMLResponse(
        pages.head(_prefix(path), pages.text(cat, "signin_title")) + "<body><main class=standalone>"
        + pages.brand(files, cat) + body + form + "</main>"
        + (f"<script type='module' src='{_prefix(path)}/signin.js'></script>" if form else "") + "</body></html>",
        status_code=status, headers=PAGE_HEADERS)


def _admin_fields() -> str:
    """An administrator's sign-in (multi-user login on): username, password and the authenticator code."""
    e = html.escape

    def field(fid: str, name: str, key: str, attrs: str) -> str:
        return (f"<div class=field><label class=field__label for={fid}>{e(_say(key))}</label>"
                f"<div class=field__box><input class=field__control id={fid} name={name} {attrs}></div></div>")
    return (field("admin-user", "admin_username", "signin_admin_username",
                  "required autocomplete=username autocapitalize=off spellcheck=false")
            + field("admin-pass", "admin_password", "signin_admin_password", "type=password required autocomplete=off")
            + field("admin-code", "admin_code", "signin_admin_code",
                    "inputmode=numeric autocomplete=one-time-code autocapitalize=off spellcheck=false"))


def _form(rid: str, error: str | None = None, admin: bool = False, passphrase: bool = True) -> str:
    """The sign-in form and its Allow button: with `passphrase`, the field with its Show button (signin.js wires
    it); with `admin`, an administrator's sign-in before it."""
    label, e = _say("signin_passphrase"), html.escape
    err = f"<p class=field__error id=pass-error role=alert>{e(error)}</p>" if error else ""
    start = (f"<form method=post class=standalone__form><input type=hidden name=req value='{e(rid)}'>"
             + (_admin_fields() if admin else ""))
    allow = f"<button class='btn btn--primary standalone__wide' type=submit>{e(_say('common_allow'))}</button></form>"
    if not passphrase:
        return start + err + allow
    return (start +
            f"<div class='field field--secret'><label class=field__label for=pass>{e(label)}</label>"
            "<div class=field__box><input class=field__control id=pass type=password name=passphrase required autofocus "
            f"autocomplete=current-password autocapitalize=off spellcheck=false{' aria-describedby=pass-error aria-invalid=true' if error else ''}>"
            "<button class='btn btn--ghost field__action' type=button aria-controls=pass aria-pressed=false hidden "
            f"data-show='{e(_say('common_show'))}' data-hide='{e(_say('common_hide'))}' "
            f"data-show-name='{e(_say('signin_show'))}' data-hide-name='{e(_say('signin_hide'))}'>"
            f"{e(_say('common_show'))}</button></div>{err}</div>" + allow)


def _lan_path(path: str) -> bool:
    path = path.rstrip("/")
    return path in ("/authorize", "/login", "/intake") or path.startswith("/intake/")


def lan_only(app: Any, lan_cidrs: Iterable[str]) -> Any:
    """ASGI wrapper: the SDK's /authorize, /login and the intake web app only answer the LAN. Claude's servers never
    call them; the owner's own browser does, from home. This keeps outsiders from parking sign-in requests
    (MAX_PENDING) or starting one to lure the owner into approving."""
    nets = parse_lan(lan_cidrs)

    public = {f"/intake/shared/{n}" for n in pages.PUBLIC_SHARED} | {f"/intake/{n}" for n in pages.PUBLIC_OWN}

    async def wrapped(scope, receive, send):
        path, root = scope.get("path", ""), (scope.get("root_path") or "").rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root):] or "/"
        client = (scope.get("client") or ("",))[0]
        if scope["type"] == "http" and _lan_path(path) and path not in public and not is_lan(client, nets):
            log.debug("lan_only refused: non_lan_client")
            if path.rstrip("/") == "/intake" and scope.get("method") == "GET":     # the web app: its refusal page
                page = HTMLResponse(pages.refusal(_shared(), _prefix(path), client), 403,
                                    headers={**PAGE_HEADERS, "Content-Security-Policy": REFUSAL_CSP})
            elif path.startswith("/intake/api/"):
                page = JSONResponse({"error": "home network only"}, 403, headers={"Content-Security-Policy": "default-src 'none'"})
            else:
                page = _page(_home_only(client), 403, path=path)
            await page(scope, receive, send)
            return
        await app(scope, receive, send)

    return wrapped


def _is_store_unavailable(exc: BaseException) -> bool:
    try:
        from ..enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable, busy_reason
        return (isinstance(exc, (StoreUnavailable, RoleCheckError, SchemaIncompatibleError))
                or busy_reason(exc) is not None)
    except Exception:  # noqa: BLE001
        return False


def _db_unavailable_text(rights: bool = False) -> str:
    from ..station.page import catalogue_text

    if rights:    # the database answers: the text must not say that it is away
        from ..enterprise.store import refused
        return datastore_mode.db_unavailable_text(refused.sign_in_words())
    cat = pages.catalogue(_shared())
    if "ent_db_unavailable_banner" in cat:
        return datastore_mode.db_unavailable_text(pages.text(cat, "ent_db_unavailable_banner"))
    return datastore_mode.db_unavailable_text(catalogue_text(
        "ent_db_unavailable_banner",
        "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
    ))


def _db_page(path: str, exc: BaseException | None = None, *, busy: bool = False) -> HTMLResponse:
    """The sign-in page's 503 for the database: a busy one (`exc`, or `busy` when the Hub said so) says to try again."""
    if exc is not None:
        try:
            from ..enterprise.store.errors import busy_reason
            busy = busy_reason(exc) is not None
        except ImportError:
            pass
    if not busy:
        try:
            from ..enterprise.store.errors import rights_refused
        except ImportError:
            rights_refused = lambda _exc: False  # noqa: E731 - no Enterprise store, no rights to refuse
        return _page(_db_unavailable_text(rights_refused(exc)), 503, path=path)
    page = _page(_say("ent_db_busy"), 503, path=path)
    page.headers["Retry-After"] = "2"
    page.headers["Cache-Control"] = "no-store"
    return page


def _admins_local_only_text() -> str:
    from ..station.page import catalogue_text

    cat = pages.catalogue(_shared())
    if "ent_auth_admins_local_only_denied" in cat:
        return pages.text(cat, "ent_auth_admins_local_only_denied")
    return catalogue_text(
        "ent_auth_admins_local_only_denied",
        "Administrator accounts must sign in with a local account.",
    )


def login_routes(store: Store, public_url: str, passphrase_file: Path | str, *, lan_cidrs: Iterable[str] = (),
                 lockout: Lockout, admin_required=None, admin_check=None, tries=None,
                 passphrase_needed=None) -> list[Route]:
    """The /login page that turns a pending /authorize request into a code. It checks the LAN itself too (with no
    lan_cidrs only loopback counts as home). `lockout` is the web module's one Lockout, which counts every wrong passphrase
    (and every refused administrator sign-in). `tries()` is the number of them now allowed (0: no limit; None:
    LOCK_MAX) and `passphrase_needed()` whether allowing asks for the passphrase (None: it does); both are asked
    at each use, so a saved setting counts without a restart. `admin_required()` True (the Enterprise module's multi-user login is on):
    the approval also needs an administrator's sign-in, `admin_check(username, password, code, client)` -> None when
    the Hub accepted it as an administrator's from the browser's address `client` (the admin allow-list applies to it),
    or `{"id": <account id>}` for the same with the approver's identity (recorded on the grant, F-069), else the
    catalogue key of the refusal; with no `admin_check` it is refused."""
    nets, origin = parse_lan(lan_cidrs), _origin(public_url)

    def need_admin() -> bool:
        if admin_required is None:
            return False
        try:
            return bool(admin_required())
        except Exception as exc:  # noqa: BLE001 - DB outage -> 503; other policy errors fail closed
            if datastore_mode.refusal_from(exc) is not None or _is_store_unavailable(exc):
                raise
            log.warning("login: the enterprise policy cannot be read; an administrator's sign-in is asked")
            return True

    async def login(request: Request) -> Response:
        if not is_lan(request.client.host if request.client else "", nets):
            log.debug("login refused: non_lan_client")
            return _page(_home_only(request.client.host if request.client else ""), 403)
        if request.method == "POST" and request.headers.get("origin") != origin:  # another site posting via a browser
            log.debug("login refused: bad_origin")
            return _page(_say("signin_elsewhere"), 403)
        if request.method == "POST":
            try:    # the limit is checked while the body arrives, before it is parsed
                request._body = await http_body.read_bytes(request, http_body.DEFAULT_JSON_CAP)
            except http_body.BodyTooLarge:
                log.debug("login refused: body_too_large")
                return _page([http_body.too_large_text()], 413)
        form = await request.form() if request.method == "POST" else {}
        rid = str(form.get("req") or request.query_params.get("req", ""))
        pend = store.pending.get(rid)
        if not pend or pend["t"] < time.time() - PENDING_TTL:
            log.debug("login refused: pending_expired")
            return _page(_say("signin_expired"), 400)
        ask = {"heading": _say("signin_heading", name=pend["client_name"])}
        try:
            admin = await anyio.to_thread.run_sync(need_admin)
        except Exception as exc:  # noqa: BLE001
            mode_refused = datastore_mode.refusal_from(exc)
            if mode_refused is not None:
                fields = datastore_mode.refusal_fields(mode_refused)
                return _page([fields["message"], fields["action"]], 503, path=request.url.path)
            if _is_store_unavailable(exc):
                log.warning("login: Enterprise database unavailable while reading policy")
                return _db_page(request.url.path, exc)
            raise
        intro = [_say("signin_text")] + ([_say("signin_admin_text")] if admin else [])
        needed = True if passphrase_needed is None else await anyio.to_thread.run_sync(passphrase_needed)
        page_form = functools.partial(_form, rid, passphrase=needed)
        if request.method == "GET":
            return _page(intro, **ask, form=page_form(admin=admin))
        attempt = None                          # nothing to guess: neither a passphrase nor an administrator's sign-in
        if needed or admin:
            limit = None if tries is None else await anyio.to_thread.run_sync(tries)
            attempt = lockout.attempt(limit)    # counted before the check (A-M1)
            if attempt is None:
                log.debug("login refused: lockout")
                return _page(_say("signin_too_many"), 429)
        if needed:
            ok = await anyio.to_thread.run_sync(check_passphrase, str(form.get("passphrase", "")), passphrase_file)
            if ok is None:
                lockout.release(attempt)
                log.debug("login refused: passphrase_not_set")
                return _page(_say("signin_not_set"), 503)
            if not ok:
                log.debug("login refused: wrong_passphrase")
                return _page(intro, 401, **ask, form=page_form(_say("signin_wrong"), admin=admin))
        approved_by, approved_at, approval = "", 0.0, ""
        if admin:
            refused = "signin_admin_wrong"
            if admin_check is not None:
                try:
                    refused = await anyio.to_thread.run_sync(
                        admin_check, str(form.get("admin_username", "")).strip(), str(form.get("admin_password", "")),
                        str(form.get("admin_code", "")).strip(), request.client.host if request.client else "")
                except Exception as exc:  # noqa: BLE001 - DB outage -> 503; no answer is no approval
                    if _is_store_unavailable(exc):
                        lockout.release(attempt)
                        log.warning("login: Enterprise database unavailable during administrator check")
                        return _db_page(request.url.path, exc)
                    mode_refused = datastore_mode.refusal_from(exc)    # the database mode refuses
                    if mode_refused is not None:
                        lockout.release(attempt)
                        log.warning("login: the database mode refuses the administrator check (%s)",
                                    mode_refused.reason)
                        fields = datastore_mode.refusal_fields(mode_refused)
                        return _page([fields["message"], fields["action"]], 503, path=request.url.path)
                    log.exception("login: the administrator sign-in could not be checked")
                    refused = "signin_admin_unreachable"
            if refused in ("ent_db_unavailable_banner", "ent_db_rights_banner"):
                lockout.release(attempt)
                log.warning("login: Enterprise database unavailable reported by Hub")
                return _page(_db_unavailable_text(refused == "ent_db_rights_banner"), 503, path=request.url.path)
            if refused == "ent_db_unconfirmed":    # not a wrong sign-in: it may have gone through
                lockout.release(attempt)
                log.warning("login: the Hub did not confirm a change of the administrator sign-in")
                return _page(intro, 500, **ask, form=page_form(_say(refused), admin=True))
            if refused == "ent_db_busy":
                lockout.release(attempt)
                log.warning("login: Enterprise database busy reported by Hub")
                return _db_page(request.url.path, busy=True)
            if isinstance(refused, dict):       # accepted, with the approver's account id (F-069)
                approved_by, approval = str(refused.get("id") or ""), str(refused.get("approval") or "")
                try:
                    approved_at = float(refused.get("approved_at") or 0)
                except (TypeError, ValueError):
                    approved_at = 0.0
                refused = None
            if refused is not None:
                log.debug("login refused: administrator sign-in (%s)", refused)
                if refused == "ent_auth_admins_local_only_denied":
                    return _page(intro, 403, **ask, form=page_form(_admins_local_only_text(), admin=True))
                return _page(intro, 401, **ask, form=page_form(_say(refused), admin=True))
        lockout.release(attempt)
        p, now = pend["params"], time.time()
        code = secrets.token_urlsafe(32)
        try:
            with store.edit():
                store.d["codes"][_h(code)] = {"scopes": p.get("scopes") or [SCOPE], "expires_at": now + CODE_TTL,
                                              "client_id": pend["client_id"], "code_challenge": p["code_challenge"],
                                              "redirect_uri": p["redirect_uri"],
                                              "redirect_uri_provided_explicitly": p["redirect_uri_provided_explicitly"],
                                              "resource": p.get("resource"),
                                              **({"approved_by": approved_by, "approved_at": approved_at or now,
                                                  "approval": approval} if approved_by else {})}
                store.save()
        except datastore_mode.DatastoreRefused as exc:
            fields = datastore_mode.refusal_fields(exc)
            return _page([fields["message"], fields["action"]], 503, path=request.url.path)
        except slots.SlotError as exc:    # the Hub did not take the code: nothing was approved
            return _page([str(exc)], 503, path=request.url.path)
        store.pending.pop(rid, None)
        return RedirectResponse(construct_redirect_uri(p["redirect_uri"], code=code, state=p.get("state")), 302)

    return [Route("/login", login, methods=["GET", "POST"])]
