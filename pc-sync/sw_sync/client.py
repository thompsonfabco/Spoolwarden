"""HTTPS client for the Spoolwarden sync API, pinned to the Hub's certificate.

The Hub uses a self-signed certificate. Its SHA-256 fingerprint (of the DER leaf, lowercase hex,
the Hub's `pairing.fingerprint` and the Android app's pin) is stored in the sync config at pairing.
Each request connects TLS with no CA or hostname check, then compares the leaf's fingerprint with
the pinned one *before writing any request bytes*; on a mismatch the connection is closed unsent
and the next address is tried. So the Authorization header only ever goes to the pinned server.

The token is never put in a URL, logged or included in an exception message.
"""
import hashlib
import http.client
import json
import re
import socket
import ssl
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable

from . import __version__

DEFAULT_PORT = 8710
_FP = re.compile(r"^[0-9a-fA-F]{64}$")
_TOKEN = re.compile(r"^[!-~]{1,512}$")  # printable ASCII, no spaces: safe in a header, never echoed
PAIR_SCHEMES = ("fkit", "spoolwarden")  # pairing-link schemes: what Hubs emit today and the new name, both accepted
LINK_PREFIXES = ("fkit:", "spoolwarden:")  # how a pasted pairing link starts (lower case), as told from an address
HOST_PORT_FORM = re.compile(r"spoolwarden:\d+")  # `spoolwarden:8710`: a Hub named spoolwarden and its port, not a link


HUB_TEXT_MAX = 500  # Most characters of one text from the Hub that are kept or shown.
NO_NAME = "(no name)"  # Shown for a Hub or user name with nothing to see in it.
_LINE_ENDS = frozenset("\t\n\v\f\r\x1c\x1d\x1e\x85\u2028\u2029")  # Each becomes a space, so a text stays one line.
_DIRECTION_MARKS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")  # Removed.


def hub_text(value: object) -> str:
    """A text from the Hub made safe to keep and print: one line, no control characters, direction marks or lone
    surrogates, capped. Joined emoji, no-break and double spaces stay."""
    kept = "".join(
        " " if ch in _LINE_ENDS
        else "" if ch in _DIRECTION_MARKS or (not ch.isprintable() and unicodedata.category(ch) in ("Cc", "Cs"))
        else ch
        for ch in str(value).replace("\r\n", "\n"))
    return kept.strip(" ")[:HUB_TEXT_MAX]


def _seen(text: str) -> bool:
    """True when `text` holds a character that can be seen."""
    return any(unicodedata.category(ch) not in ("Cf", "Zs", "Mn") for ch in text)


def shown_name(value: object) -> str:
    """hub_text for a name: one with nothing visible in it is shown as NO_NAME."""
    text = hub_text(value)
    return text if _seen(text) else NO_NAME


NOT_REACHED = "the Hub was not reached"                    # no connection came about
CUT_OFF = "the connection to the Hub was cut off"          # it came about and broke
NOT_A_HUB = "what answered did not answer as a Hub"        # no TLS, or no HTTP
BAD_CERT = "the certificate could not be used"             # the TLS layer refused it


def _broken(e: Exception, connected: bool) -> str:
    """A broken connection in PC Sync's own words, by kind: no class name, and nothing the other end sent."""
    if isinstance(e, ssl.SSLError) and "CERT" in (getattr(e, "reason", None) or ""):
        return BAD_CERT
    if not connected:
        return NOT_A_HUB if isinstance(e, ssl.SSLError) and not isinstance(e, ssl.SSLEOFError) else NOT_REACHED
    # RemoteDisconnected is both a ConnectionError and an HTTPException: the line was dropped
    if isinstance(e, http.client.HTTPException) and not isinstance(e, (ConnectionError, http.client.IncompleteRead)):
        return NOT_A_HUB
    return CUT_OFF


class Offline(Exception):
    """No address of the Hub could be reached (or a connection broke mid-request)."""


class CertChanged(Exception):
    """Every reachable address presented a certificate other than the pinned one; nothing was sent."""

    def __init__(self, expected: str, actual: str):
        super().__init__(f"the Hub's certificate changed (pinned {expected}, now {actual}); if the Hub was "
                         "reinstalled, run 'spoolwarden-sync pair' again")
        self.expected = expected
        self.actual = actual


ENT_DB_UNAVAILABLE_CODE = "ent_db_unavailable"
ENT_DB_UNAVAILABLE_MSG = "Enterprise database is unavailable. Sign-in and changes are paused until it returns."
STATUS_WORDS = {  # PC Sync's words, by status, for a refusal the Hub sends without any
    400: "The Hub does not take this request.",
    401: "The Hub does not accept this sign-in.",
    403: "This sign-in is not allowed to do that.",
    404: "The Hub does not know it.",
    409: "The Hub does not take this just now.",
    413: "The request is too large for the Hub.",
    422: "The Hub does not take this request.",
    429: "The Hub takes no more requests just now; wait and try again.",
    500: "The Hub had an error of its own.",
    502: "The Hub could not be reached through its web address.",
    503: "The Hub is not available for this just now.",
    504: "The Hub did not answer in time.",
}
NO_WORDS = "The Hub gave no reason."  # for a status that has no words above


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        code, message = hub_text(code), hub_text(message)
        super().__init__(f"server said {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message

    @property
    def is_db_unavailable(self) -> bool:
        return self.status == 503 and self.code == ENT_DB_UNAVAILABLE_CODE


@dataclass(frozen=True)
class PairLink:
    host: str
    port: int
    token: str
    fp: str
    ips: list[str] = field(default_factory=list)


def is_pair_link(text: str) -> bool:
    """True if `text` starts like a pairing link (`fkit:` or `spoolwarden:`), so it must never be shown or used as an
    address; whether it is a valid one is parse_link's answer. `spoolwarden:8710` (only a port after the colon) stays
    an address: a Hub may be called spoolwarden. A mistyped link such as `spoolwarden:/pair?...` is still a link, so
    its token is never echoed in an address error."""
    head = (text or "").strip().lower()
    return head.startswith(LINK_PREFIXES) and not HOST_PORT_FORM.fullmatch(head)


def parse_link(text: str) -> PairLink:
    """Parse `fkit://pair?h=<host>&p=<port>&t=<token>&fp=<sha256>&ip=<ip>...` (ip repeats 0..n times); the scheme may
    also be `spoolwarden`."""
    text = (text or "").strip()
    try:
        u = urllib.parse.urlsplit(text)
    except ValueError:
        raise ValueError("not a Spoolwarden pairing link") from None
    if u.scheme.lower() not in PAIR_SCHEMES or u.netloc.lower() != "pair":
        raise ValueError("not a Spoolwarden pairing link")
    try:
        params = urllib.parse.parse_qs(u.query, keep_blank_values=True, strict_parsing=bool(u.query))
    except ValueError:
        raise ValueError("the pairing link is not correctly encoded") from None

    def single(key: str) -> str:
        values = params.get(key, [])
        if len(values) > 1:
            raise ValueError(f"the pairing link has more than one '{key}' value")
        if not values or not values[0]:
            raise ValueError(f"the pairing link is missing '{key}'")
        return values[0]

    host = single("h")
    port_s = single("p")
    if not port_s.isdigit() or not 1 <= int(port_s) <= 65535:
        raise ValueError("the pairing link has an invalid port")
    token = single("t")
    if not _TOKEN.match(token):
        raise ValueError("the pairing link has an invalid token")
    fp = single("fp")
    if not _FP.match(fp):
        raise ValueError("the pairing link has an invalid certificate fingerprint")
    ips = [ip for ip in params.get("ip", []) if ip]
    return PairLink(host=host, port=int(port_s), token=token, fp=fp.lower(), ips=ips)


def _context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # trust comes from the pinned fingerprint, compared before sending
    return ctx


def leaf_fingerprint(sock: ssl.SSLSocket) -> str:
    der = sock.getpeercert(binary_form=True)
    return hashlib.sha256(der or b"").hexdigest()


def fetch_peer(host: str, port: int, timeout: float = 10) -> tuple[str, str]:
    """(fingerprint, IP actually connected to) for host:port (TLS handshake only; nothing is sent)."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            ip = raw.getpeername()[0]
            with _context().wrap_socket(raw, server_hostname=host) as tls:
                return leaf_fingerprint(tls), ip
    except (OSError, ssl.SSLError) as e:
        raise Offline(f"could not reach {host}:{port} ({_broken(e, False)})") from None


def fetch_fingerprint(host: str, port: int, timeout: float = 10) -> str:
    """The fingerprint of the certificate host:port presents (TLS handshake only; nothing is sent)."""
    return fetch_peer(host, port, timeout)[0]


class _Mismatch(Exception):
    def __init__(self, actual: str):
        self.actual = actual


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, fp: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=_context())
        self._fp = fp

    def connect(self):
        super().connect()  # TCP + TLS handshake only; no HTTP bytes yet
        actual = leaf_fingerprint(self.sock)
        if actual != self._fp:
            self.sock.close()
            self.sock = None
            raise _Mismatch(actual)


CLIENT_HEADER = f"slicer-sync/{__version__}"      # sent on every call: the Hub shows the PC's kind and version in Devices
HUB_PORTS = (443, DEFAULT_PORT)     # a bare host: the web address's own port first, then the Hub's older one


def find_hub(host: str, ports=None, timeout: float = 10) -> tuple[int, str, str]:
    """(port, fingerprint, IP connected to) of the first port where a Hub answers. Only a Hub counts: a TLS answer alone does not
    (the Remote access proxy owns 443 on a machine whose Hub sits on 8710), so each port is asked /api/info and must answer as a Hub."""
    tried, ports = [], ports or HUB_PORTS
    for port in ports:
        try:
            fp, ip = fetch_peer(host, port, timeout)
            info = Client({"host": host, "port": port, "fp": fp, "ips": [ip]}, None, timeout=timeout).info()
        except (Offline, CertChanged, ApiError, ValueError) as e:
            tried.append(f"{port}: {e}")
            continue
        if isinstance(info, dict) and isinstance(info.get("api"), int) and isinstance(info.get("name"), str):
            return port, fp, ip
        tried.append(f"{port}: not a Hub")
    raise Offline(f"could not reach a Hub at {host} on port {' or '.join(str(p) for p in ports)} ({'; '.join(tried)})")


class Client:
    def __init__(self, cfg: dict, token: str | None, timeout: float = 60,
                 log: Callable[[str], None] | None = None, *, pc_token: str | None = None):
        self.host = cfg["host"]
        self.port = int(cfg.get("port") or DEFAULT_PORT)
        self.fp = str(cfg["fp"]).lower()
        self.ips = [ip for ip in (cfg.get("ips") or []) if ip]
        if token is not None and not _TOKEN.match(token):
            raise ValueError("the stored token is not valid; run 'spoolwarden-sync pair' again")
        if pc_token is not None and not _TOKEN.match(pc_token):
            raise ValueError("the stored PC token is not valid; run 'spoolwarden-sync pair' again")
        self._token = token
        self._pc_token = pc_token if pc_token != token else None
        self.timeout = timeout
        self._good: str | None = None
        self._log = log

    def __repr__(self):  # never show the token
        return f"Client({self.host}:{self.port})"

    def _addresses(self) -> list[str]:
        addrs = []
        for a in [self._good, self.host, *self.ips]:
            if a and a not in addrs:
                addrs.append(a)
        return addrs

    def _request(self, method: str, path: str, body: bytes | None = None, ctype: str | None = None,
                 *, raw: bool = False, auth: bool = True, max_bytes: int | None = None):
        mismatch, mismatched, offline = None, [], []
        for addr in self._addresses():
            conn = _PinnedConnection(addr, self.port, self.fp, self.timeout)
            try:
                conn.connect()
            except _Mismatch as e:
                mismatch = mismatch or e.actual
                mismatched.append(addr)
                conn.close()
                continue
            except (OSError, ssl.SSLError) as e:
                offline.append(f"{addr}: {_broken(e, False)}")
                conn.close()
                continue
            headers = {"Accept": "application/json", "Connection": "close", "X-Spoolwarden-Client": CLIENT_HEADER}
            if ctype:
                headers["Content-Type"] = ctype
            if auth and self._token:
                headers["Authorization"] = f"Bearer {self._token}"
                if self._pc_token is not None and path.startswith("/api/sync/"):
                    headers["X-Spoolwarden-PC"] = self._pc_token
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
                if max_bytes is not None and len(data) > max_bytes:
                    raise ValueError("Hub response exceeds download limit")
                status = resp.status
            except (OSError, ssl.SSLError, http.client.HTTPException) as e:
                raise Offline(f"{addr}:{self.port}: {_broken(e, True)}") from None
            finally:
                conn.close()
            self._good = addr
            if mismatched and self._log:
                for bad in mismatched:
                    self._log(f"certificate mismatch on {bad}, using {addr}")
            return self._result(status, data, raw)
        if mismatch:
            raise CertChanged(self.fp, mismatch)
        raise Offline(f"could not reach the Hub ({'; '.join(offline) or 'no address'})")

    @staticmethod
    def _result(status: int, data: bytes, raw: bool):
        if status >= 400:
            code, message = f"http_{status}", ""
            try:
                body = json.loads(data)
                if isinstance(body, dict):
                    named, said = body.get("code") or body.get("error"), body.get("message")
                    code = named if isinstance(named, str) and _seen(hub_text(named)) else code
                    message = said if isinstance(said, str) else ""
            except (ValueError, RecursionError):     # RecursionError: nested deeper than can be read
                pass
            if status == 503 and code == ENT_DB_UNAVAILABLE_CODE and not message:
                message = ENT_DB_UNAVAILABLE_MSG
            if not _seen(hub_text(message)):
                message = STATUS_WORDS.get(status, NO_WORDS)
            raise ApiError(status, code, message)
        if raw:
            return data
        try:
            return json.loads(data) if data else {}
        except ValueError:
            raise ApiError(status, "bad_response", "the Hub's answer is not JSON") from None
        except RecursionError:
            raise ApiError(status, "bad_response", "the Hub's answer is not in a form PC Sync can read") from None

    # --- routes -----------------------------------------------------------------------------

    def info(self) -> dict:
        res = _object(self._request("GET", "/api/info", auth=False))
        if "name" in res:  # the Hub's name is logged and printed: cleaned as it arrives
            if isinstance(res["name"], str):
                res["name"] = shown_name(res["name"])
            else:
                del res["name"]
        if not isinstance(res.get("enterprise", {}), dict):
            del res["enterprise"]
        return res

    def enterprise_info(self) -> dict:
        res = self.info()
        ent = res.get("enterprise")
        if isinstance(ent, dict):
            return {
                "enabled": bool(ent.get("enabled")),
                "login_required": bool(ent.get("login_required")),
                "methods": ent["methods"] if isinstance(ent.get("methods"), list) else [],
            }
        return {"enabled": False, "login_required": False, "methods": []}

    def login_required(self) -> bool:
        return bool(self.enterprise_info().get("login_required"))

    def login_password(self, username: str, password: str, client: str = "spoolwarden-sync") -> dict:
        payload: dict[str, object] = {"username": username, "password": password, "client": client}
        res = self._request(
            "POST",
            "/api/auth/login",
            json.dumps(payload).encode(),
            "application/json",
            auth=False,
        )
        return _complete_session(res)

    def exchange_pkce(self, code: str, verifier: str, redirect_uri: str | None = None) -> dict:
        payload = {"code": code, "code_verifier": verifier}
        if redirect_uri:
            payload["redirect_uri"] = redirect_uri
        res = self._request(
            "POST",
            "/api/auth/exchange",
            json.dumps(payload).encode(),
            "application/json",
            auth=False,
        )
        return _complete_session(res)

    def me(self) -> dict:
        return self._request("GET", "/api/auth/me")

    def logout(self) -> dict:
        return self._request("POST", "/api/auth/logout", b"{}", "application/json")

    def pair(self, code: str) -> str:
        res = self._request("POST", "/api/pair", json.dumps({"code": code}).encode(), "application/json", auth=False)
        token = res.get("token") if isinstance(res, dict) else None
        if not isinstance(token, str) or not token:
            raise ApiError(200, "bad_response", "the Hub did not return a token")
        return token

    def state(self) -> dict:
        return _object(self._request("GET", "/api/sync/state"))

    def pairing_state(self) -> dict:
        """Confirm the paired identity before Enterprise user login."""
        return _object(self._request("GET", "/api/sync/state?pairing=1"))

    def upload(self, kind: str, data: bytes, user_id: str | None = None, partial: str | None = None,
               fresh: bool = False) -> dict:
        """`partial` (live and orca_live): the stamp of a build whose install stopped part-way in this folder.
        `fresh` (live only): the Bambu Studio folder changed; this is that folder's first sync.
        `orca_live` / `orca_system` go to the same routes with `?target=orca` (no user id; )."""
        if kind == "live":
            q = {k: v for k, v in (("user_id", user_id), ("partial", partial), ("fresh", "1" if fresh else None))
                 if v}
            path = "/api/sync/live" + (f"?{urllib.parse.urlencode(q)}" if q else "")
        elif kind == "system":
            path = "/api/sync/system"
        elif kind == "orca_live":
            q = {"target": "orca", **({"partial": partial} if partial else {})}
            path = f"/api/sync/live?{urllib.parse.urlencode(q)}"
        elif kind == "orca_system":
            path = "/api/sync/system?target=orca"
        else:
            raise ValueError(f"unknown upload kind {kind!r}")
        return self._request("PUT", path, data, "application/zip")

    def heartbeat(self, outcome: str, waiting_since: float | None = None, app: str | None = None) -> dict:
        """Tell the Hub the sync is waiting for `app` to close since `waiting_since` (outcome
        studio_running), or that the wait is over (another outcome). Three plain fields; no live data."""
        body = {"outcome": outcome, "waiting_since": waiting_since, "app": app}
        return self._request("POST", "/api/sync/heartbeat", json.dumps(body).encode(), "application/json")

    def rebuild(self, live_hash: str | None, orca_live_hash: str | None = None) -> dict:
        body = {}
        if live_hash:
            body["live_hash"] = live_hash
        if orca_live_hash:
            body["orca_live_hash"] = orca_live_hash      #
        return self._request("POST", "/api/sync/rebuild", json.dumps(body).encode(), "application/json")

    def build(self, stamp: str) -> bytes:
        # format=xml: the manifest as BUILD.xml; a Hub that does not know it answers with BUILD.json, which
        # unpack_build reads too
        return self._request("GET", f"/api/sync/build?{urllib.parse.urlencode({'stamp': stamp, 'format': 'xml'})}",
                             raw=True)

    def export_state(self) -> dict:
        """Explicitly negotiate download-only export capabilities with the Hub."""
        return self._request("GET", "/api/sync/state?exports=1", max_bytes=2 << 20)

    def export(self, stamp: str, target: str, *, format: str, schema_version: int,
               manifest_sha256: str) -> dict[str, bytes]:
        """Download and validate an export; never install or extract it automatically."""
        from .slicer_exports import MAX_TOTAL, MAX_MANIFEST, read_archive

        query = urllib.parse.urlencode({"stamp": stamp, "export": target, "export_version": 1})
        data = self._request("GET", f"/api/sync/build?{query}", raw=True,
                             max_bytes=MAX_TOTAL + MAX_MANIFEST + (2 << 20))
        return read_archive(data, target=target, format=format, schema_version=schema_version,
                            manifest_sha256=manifest_sha256, expected_build=stamp)

    def installed(self, stamp: str, trees: list[str] | None = None, written: dict | None = None,
                  install_id: str | None = None) -> dict:
        """Report an install; `trees` = what went in: "base" (Bambu Studio), "orca" or both; `written` = the
        presets written per tree ({"base"|"orca": [names]}: new ones and accepted updates; the rest were kept);
        `install_id` = this installation's ID, the same in every retry (a Hub that knows it changes nothing;
        an older Hub ignores it)."""
        body = {"stamp": stamp} if trees is None else {"stamp": stamp, "trees": list(trees)}
        if written is not None:
            body["written"] = {t: list(v) for t, v in written.items()}
        if install_id is not None:
            body["install_id"] = install_id
        return self._request("POST", "/api/sync/installed", json.dumps(body).encode(), "application/json")


def _object(res) -> dict:
    """An answer that has to be an object, or ApiError."""
    if not isinstance(res, dict):
        raise ApiError(200, "bad_response", "the Hub's answer is not an object")
    return res


def _complete_session(res) -> dict:
    """A sign-in answer that is a complete session, or ApiError: an answer that asks for another step (multi-factor,
    password change, factor enrolment, any restriction) never counts as a sign-in, and its token is not handed out."""
    if not isinstance(res, dict):
        raise ApiError(200, "bad_response", "the Hub did not return a token")
    if res.get("mfa_required") or res.get("state") in ("NEED", "CHALLENGE"):
        raise ApiError(200, "mfa_required", str(res.get("message") or "this account needs a second sign-in step, "
                                                "which Slicer Sync cannot do; sign in on the Hub's web page"))
    if res.get("must_change_password") or res.get("password_change_required"):
        raise ApiError(200, "password_change_required", str(res.get("message") or "change your password on the "
                                                            "Hub's web page first, then sign in here again"))
    if res.get("mfa_enroll_required"):
        raise ApiError(200, "mfa_enroll_required",
                       "set up multi-factor sign-in on the Hub's web page first, then sign in here again")
    restrictions = res.get("restrictions") or []
    if res.get("phr_enroll_required") or restrictions:
        what = ", ".join(str(r) for r in restrictions) if isinstance(restrictions, list) else str(restrictions)
        raise ApiError(200, "restricted", "this account must finish its setup on the Hub's web page first"
                                          + (f" ({what})" if what else "") + ", then sign in here again")
    token = res.get("token")
    if not isinstance(token, str) or not token:
        raise ApiError(200, "bad_response", "the Hub did not return a token")
    if not _TOKEN.fullmatch(token):
        raise ApiError(200, "bad_response", "the Hub returned a sign-in token that cannot be used")
    # The user's name, role and permissions are kept in the session and shown.
    user = res.get("user")
    if isinstance(user, dict):
        if user.get("username") is not None:
            res["user"] = {**user, "username": shown_name(user["username"])}
    elif user:
        res["user"] = shown_name(user)
    if res.get("role") is not None:
        res["role"] = hub_text(res["role"])
    if res.get("permissions"):
        perms = res["permissions"]
        res["permissions"] = [hub_text(p) for p in perms] if isinstance(perms, list) else []
    return res
