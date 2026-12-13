"""Wire framing, JSON validation, `Refused` error, and input sanitizers for the root helper."""

from __future__ import annotations

import json
import os
import socket
import stat
import struct
import sys
import time
from typing import Any

from spoolwarden import setup_code
from spoolwarden.core.constants import BodyLimit, FileMode

MAX_REQUEST = min(16 * 1024, BodyLimit.SMALL_JSON)
PEM_MAX = 256 * 1024    # one PEM field the certificate ops take (the page's declared _MAX_PEM_BYTES, RTA-X0165)
# the ops that may send a request line above MAX_REQUEST, and their own cap: their PEM fields as JSON (newline escapes
# included) plus the envelope; every other op keeps MAX_REQUEST
OP_REQUEST_CAPS = {
    "cert_upload": 3 * PEM_MAX + 128 * 1024,       # certificate, key and chain
    "cert_ca_bundle": PEM_MAX + 64 * 1024,
    "cert_acme_renew": PEM_MAX + 64 * 1024,
}
MAX_LARGE_REQUEST = max(OP_REQUEST_CAPS.values())  # the most a request line may be read to, for any op
READ_TIMEOUT = 5.0
MAX_DEPTH = 12          # nesting of objects and lists in a request (F-121): deeper is refused before it is read
SOCKET_MODE = FileMode.SECRET_FILE


class Refused(Exception):
    """Structured refusal raised by helper validation, access control, or op handlers."""

    def __init__(self, status: int, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def _text(req: dict, key: str, limit: int, *, word: bool = False, blank: bool = False) -> str:
    """A text field: at most `limit` characters, printable; `word`: no spaces inside; `blank`: may be empty."""
    v = req.get(key)
    if not isinstance(v, str):
        raise Refused(400, f"{key} must be text", field=key)
    v = v.strip()
    if (not v and not blank) or len(v) > limit or not v.isprintable() or (word and any(c.isspace() for c in v)):
        raise Refused(400, f"{key} is not usable" + (": one word of printable characters" if word else ""), field=key)
    return v


def _bad(key: str, why: str) -> Refused:
    return Refused(400, f"{key} {why}", field=key)


def _n_raw(limit: int = MAX_REQUEST):
    """Text kept exactly as sent (a password, a PEM block, a secret)."""
    def norm(key, v):
        if not isinstance(v, str) or len(v) > limit:
            raise _bad(key, "must be text")
        return v
    return norm


def _n_text(limit: int = 1024):
    """Text, stripped of surrounding white space (Unicode spaces too)."""
    def norm(key, v):
        if not isinstance(v, str):
            raise _bad(key, "must be text")
        v = v.strip()
        if len(v) > limit:
            raise _bad(key, "is too long")
        return v
    return norm


def _n_choice(*allowed: str):
    """One of a closed list: stripped, case-folded, then compared exactly."""
    def norm(key, v):
        if not isinstance(v, str) or v.strip().casefold() not in allowed:
            raise _bad(key, "must be one of: " + ", ".join(allowed))
        return v.strip().casefold()
    return norm


def _n_flag(key, v):
    """A real true or false: no strings, no numbers (F-089, F-088)."""
    if not isinstance(v, bool):
        raise _bad(key, "must be true or false")
    return v


def _n_int(key, v):
    if not isinstance(v, int) or isinstance(v, bool):
        raise _bad(key, "must be a whole number")
    return v


def _n_number(key, v):
    """A finite number (a time in epoch seconds); never true or false."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        raise _bad(key, "must be a number")
    return v


def _n_port(key, v):
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise _bad(key, "must be a port number")
    return v


def _depth(value) -> int:
    """How deep `value` nests (iterative, so a deep value cannot overflow the stack)."""
    deepest, todo = 0, [(value, 1)]
    while todo:
        v, d = todo.pop()
        if isinstance(v, (dict, list)):
            deepest = max(deepest, d)
            if d > MAX_DEPTH:
                return d
            todo.extend((x, d + 1) for x in (v.values() if isinstance(v, dict) else v))
    return deepest


def _n_obj(key, v):
    """An object, checked further by the handler (sections, settings, a SCIM payload)."""
    if not isinstance(v, dict) or _depth(v) > MAX_DEPTH - 1:
        raise _bad(key, "must be an object")
    return v


def _n_value(key, v):
    """Any JSON value the handler checks by its own key (GENERAL's value)."""
    if _depth(v) > MAX_DEPTH - 1:
        raise _bad(key, "is nested too deeply")
    return v


def _n_list(item, limit: int):
    def norm(key, v):
        if not isinstance(v, list) or len(v) > limit:
            raise _bad(key, f"must be a list of at most {limit}")
        return [item(key, x) for x in v]
    return norm


def _n_role(key, v):
    """A role id that exists, as it is stored (role ids are lower case: "Administrator" is no role, F-089)."""
    from .tx import _pg_get_role
    if not isinstance(v, str):
        raise _bad(key, "must be a role id")
    v = v.strip()
    if not v:
        return None                     # the handler's default
    if _pg_get_role(v) is None:
        raise _bad(key, f"is not a role: {v[:64]!r}")
    return v


_IGNORED = object()


def _n_ignored(key, v):
    """Accepted for older pages and dropped: the helper takes it from the session it resolved itself (F-090)."""
    return _IGNORED


# certificate material goes through the certificate ops (PEM checks, mTLS sync, cert.changed), never here (F-088)
_CERT_SECRETS = frozenset({"ca_bundle", "saml_sp_key", "saml_sp_cert", "acme_account_key"})
_ENTERPRISE_SECRETS = frozenset({
    "ldap_bind_pw",
    "saml_sp_key",
    "saml_sp_cert",
    "ca_bundle",
    "siem_webhook_secret",
    "oidc_client_secret",
    "scim_token",
    "acme_account_key",
})


def _n_secret_name(key, v):
    if not isinstance(v, str):
        raise _bad(key, "must be a secret's name")
    name = v.strip().casefold()
    if name in _CERT_SECRETS:
        raise Refused(400, f"{name} is certificate material: set it on the Certificates page", field=key)
    if name not in _ENTERPRISE_SECRETS:
        raise Refused(400, f"unknown enterprise secret {name[:64]!r}", field=key)
    return name


_ENVELOPE = {"op": _n_text(64), "code": _n_raw(256), "client": _n_raw(256), "enterprise_session": _n_raw(512)}
_USER_REF = {"user_id": _n_text(128), "username": _n_text(128)}
_SEALS = {"all": _n_flag, "session_ids": _n_list(_n_text(128), 10000)}


def normalise(req, schemas: dict[str, dict] | None = None) -> dict:
    """The request as its op's schema takes it; Refused 400 for a field it does not take or a value it cannot use."""
    if schemas is None:
        from .dispatch import _SCHEMAS
        schemas = _SCHEMAS
    if not isinstance(req, dict) or not isinstance(req.get("op"), str) or req["op"] not in schemas:
        raise Refused(400, "unknown request")
    schema = {**_ENVELOPE, **schemas[req["op"]]}
    out: dict = {}
    for key, value in req.items():
        if not isinstance(key, str) or key not in schema:
            raise Refused(400, f"unknown field {str(key)[:40]!r} for {req['op']}", field=str(key)[:40])
        if value is None:
            out[key] = None             # as the handler always saw it: "not given" where it has a default
            continue
        got = schema[key](key, value)
        if got is not None and got is not _IGNORED:
            out[key] = got
    return out


def _stdin_fd() -> int | None:
    try:
        return sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None


def _is_socket(fd: int) -> bool:
    try:
        return stat.S_ISSOCK(os.fstat(fd).st_mode)
    except OSError:
        return False


def _allowed_uids() -> set[int]:
    uids = {0}
    try:
        import pwd
        uids.add(pwd.getpwnam(setup_code.GROUP).pw_uid)
    except (ImportError, KeyError):
        pass
    return uids


def _peer_ok(fd: int) -> bool | None:
    """True/False: the peer of the unix socket `fd` is / is not root or the service user (SO_PEERCRED); None when
    `fd` is no unix socket (run by hand at a terminal: then the caller's own rights apply)."""
    if fd < 0 or not _is_socket(fd) or not hasattr(socket, "SO_PEERCRED"):
        return None
    s = socket.socket(fileno=os.dup(fd))
    try:
        _pid, uid, _gid = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                           struct.calcsize("3i")))
    except OSError:
        return False
    finally:
        s.close()
    return uid in _allowed_uids()


def _read_request(fd: int) -> bytes | None:
    """One line from the socket `fd` within READ_TIMEOUT seconds in all; None when it does not come in time. More
    than MAX_LARGE_REQUEST bytes come back as they are (the caller refuses them, and `oversized` any line above its
    op's cap)."""
    s = socket.socket(fileno=os.dup(fd))
    data = bytearray()
    end = time.monotonic() + READ_TIMEOUT
    try:
        while b"\n" not in data and len(data) <= MAX_LARGE_REQUEST:
            left = end - time.monotonic()
            if left <= 0:
                return None
            s.settimeout(left)
            try:
                chunk = s.recv(65536)
            except (TimeoutError, socket.timeout):
                return None
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    data = bytes(data)
    return data.split(b"\n", 1)[0] if b"\n" in data else data


def oversized(raw: bytes) -> bool:
    """True when the request line is larger than its op may send: MAX_REQUEST for every op, up to OP_REQUEST_CAPS for
    the certificate ops (their PEM fields). A large line that is not a JSON object naming one of those ops is
    oversized; it is read with the depth check first (F-121)."""
    if len(raw) <= MAX_REQUEST:
        return False
    if len(raw) > MAX_LARGE_REQUEST or not _json_depth_ok(raw):
        return True
    try:
        req = json.loads(raw)
    except (ValueError, RecursionError):
        return True
    op = req.get("op") if isinstance(req, dict) else None
    return not isinstance(op, str) or len(raw) > OP_REQUEST_CAPS.get(op, MAX_REQUEST)


def _json_depth_ok(raw: bytes) -> bool:
    """False when the request's objects and lists nest deeper than MAX_DEPTH, decided on the bytes before any
    parsing (a deeply nested line would otherwise raise RecursionError in the parser, F-121)."""
    depth, in_str, esc = 0, False, False
    for b in raw:
        if in_str:
            if esc:
                esc = False
            elif b == 0x5C:                     # backslash
                esc = True
            elif b == 0x22:                     # closing quote
                in_str = False
        elif b == 0x22:
            in_str = True
        elif b in (0x7B, 0x5B):                 # { [
            depth += 1
            if depth > MAX_DEPTH:
                return False
        elif b in (0x7D, 0x5D):                 # } ]
            depth -= 1
    return True
