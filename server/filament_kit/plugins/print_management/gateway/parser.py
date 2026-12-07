"""Deny-default request parser and ingress validator (runs before any upstream I/O)."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import re
from typing import Any
from urllib.parse import unquote, urlparse

from .protocols.base import ProfileSpec, RouteSpec

MAX_JSON_BYTES = 131072  # 128 KiB hard cap on JSON request bodies.
MAX_UPLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap on non-JSON request bodies.
MAX_JSON_DEPTH = 16  # Maximum JSON nesting depth before rejection.
MAX_PATH_LEN = 512  # Maximum URI path length.
MAX_QUERY_LEN = 512  # Maximum raw query string length.
HOST_LABEL_RE = re.compile(r"^[a-z0-9.-]{1,253}$")  # Allowed normalized Host/SNI characters.
HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
})  # HTTP hop-by-hop headers stripped at gateway ingress.
SSRF_BLOCKED_SCHEMES = (
    "http://",
    "https://",
    "file://",
    "ftp://",
    "ftps://",
    "gopher://",
    "ws://",
    "wss://",
    "mqtt://",
    "mqtts://",
)  # URI schemes rejected inside parameters/paths to block SSRF and protocol smuggling.
PATH_TRAVERSAL_TOKENS = ("..", "%2e", "%2e%2e", "%2e.", ".%2e", "\\", "\x00")  # Path traversal sequences.


class ParserRejection(Exception):
    """Raised when ingress validation rejects a request before any upstream I/O."""

    def __init__(self, status_code: int, error_code: str, detail: str = "") -> None:
        super().__init__(detail or error_code)
        self.status_code = int(status_code)
        self.error_code = str(error_code)
        self.detail = str(detail or error_code)


@dataclass(frozen=True)
class ParsedRequest:
    """Validated request metadata and parsed JSON body produced by the deny-default parser."""

    route: RouteSpec  # Matched allowlisted route specification.
    method: str  # Normalized uppercase HTTP method.
    path: str  # Validated canonical path.
    path_params: dict[str, str]  # Extracted template path parameters.
    json_body: dict | None  # Parsed JSON object when route expects JSON.
    raw_body: bytes  # Raw request bytes.
    headers: dict[str, str]  # Lowercased headers with hop-by-hop headers stripped.


def strip_hop_by_hop(headers: dict[str, str] | None) -> dict[str, str]:
    """Return lowercased headers with hop-by-hop and forwarding headers stripped."""
    if not headers:
        return {}
    cleaned: dict[str, str] = {}
    for key, val in headers.items():
        lk = str(key).strip().lower()
        if not lk or lk in HOP_BY_HOP_HEADERS or lk.startswith("x-forwarded-") or lk == "forwarded":
            continue
        cleaned[lk] = str(val)
    return cleaned


def validate_host_header(host: str | None, expected_host: str | None = None) -> str:
    """Validate Host/SNI value and enforce agreement with expected_host when configured."""
    if not host or not isinstance(host, str):
        raise ParserRejection(400, "invalid_host", "missing Host header")
    raw = host.strip().lower()
    if "@" in raw or "/" in raw:
        raise ParserRejection(400, "invalid_host", "malformed Host header")
    if raw.startswith("["):
        if "]" not in raw:
            raise ParserRejection(400, "invalid_host", "malformed IPv6 Host header")
        inner, rest = raw[1:].split("]", 1)
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            raise ParserRejection(400, "invalid_host", "invalid port on IPv6 Host header")
        try:
            ipaddress.ip_address(inner.split("%", 1)[0])
        except ValueError as exc:
            raise ParserRejection(400, "invalid_host", "invalid IPv6 Host literal") from exc
        hostname = f"[{inner}]"
    else:
        if "[" in raw or "]" in raw:
            raise ParserRejection(400, "invalid_host", "malformed Host header")
        hostname = raw.split(":", 1)[0]
        if not HOST_LABEL_RE.match(hostname) or hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
            raise ParserRejection(400, "invalid_host", "invalid Host syntax")
    if expected_host is not None and hostname != expected_host.strip().lower():
        raise ParserRejection(403, "host_mismatch", "Host does not match endpoint allowed_host")
    return hostname


def _unquote_variants(text: str, max_passes: int = 3) -> list[str]:
    variants = [text.lower()]
    cur = text
    for _ in range(max_passes):
        nxt = unquote(cur)
        variants.append(nxt.lower())
        if nxt == cur:
            break
        cur = nxt
    return variants


def validate_path_and_query(path: str, query: str = "") -> str:
    """Validate URI path and query string against traversal, control chars, and SSRF."""
    if not isinstance(path, str) or not path.startswith("/") or len(path) > MAX_PATH_LEN:
        raise ParserRejection(400, "invalid_path")
    if len(query or "") > MAX_QUERY_LEN:
        raise ParserRejection(414, "query_too_long")
    variants = _unquote_variants(path) + _unquote_variants(query or "")
    for text in variants:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
            raise ParserRejection(400, "invalid_characters")
        if any(tok in text for tok in PATH_TRAVERSAL_TOKENS):
            raise ParserRejection(400, "path_traversal_rejected")
        if any(scheme in text for scheme in SSRF_BLOCKED_SCHEMES):
            raise ParserRejection(400, "ssrf_scheme_rejected")
    if "//" in path:
        raise ParserRejection(400, "non_canonical_path")
    return path


def _check_depth(obj: Any, depth: int, max_depth: int) -> None:
    if depth > max_depth:
        raise ParserRejection(413, "json_too_deep")
    if isinstance(obj, dict):
        for val in obj.values():
            _check_depth(val, depth + 1, max_depth)
    elif isinstance(obj, list):
        for val in obj:
            _check_depth(val, depth + 1, max_depth)


def _is_blocked_ip(candidate: str) -> bool:
    try:
        ip = ipaddress.ip_address(candidate.split("%", 1)[0])
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified
    except ValueError:
        return False


def _is_ssrf_string(val: str) -> bool:
    low = val.strip().lower()
    if any(low.startswith(scheme) for scheme in SSRF_BLOCKED_SCHEMES):
        return True
    if "://" in low:
        parsed = urlparse(low)
        if parsed.scheme:
            return True
    if _is_blocked_ip(low):
        return True
    if low.startswith("[") and "]" in low:
        host_part, rest = low[1:].split("]", 1)
        if (not rest or (rest.startswith(":") and rest[1:].isdigit())) and _is_blocked_ip(host_part):
            return True
    elif ":" in low:
        host_part, port_part = low.rsplit(":", 1)
        if port_part.isdigit() and _is_blocked_ip(host_part):
            return True
    return False


def reject_ssrf_values(obj: Any) -> None:
    """Recursively reject SSRF URLs or raw private/loopback IP literals inside JSON values."""
    if isinstance(obj, str):
        if _is_ssrf_string(obj):
            raise ParserRejection(422, "ssrf_rejected")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and _is_ssrf_string(k):
                raise ParserRejection(422, "ssrf_rejected")
            reject_ssrf_values(v)
    elif isinstance(obj, list):
        for item in obj:
            reject_ssrf_values(item)


def _reject_non_finite(constant: str) -> None:
    raise ValueError(f"non-finite JSON constant: {constant}")


def parse_json_strict(
    raw: bytes,
    *,
    max_bytes: int = MAX_JSON_BYTES,
    max_depth: int = MAX_JSON_DEPTH,
) -> dict:
    """Parse a bounded JSON object, rejecting batches (arrays), NaN/Infinity, and deep nesting."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > max_bytes:
        raise ParserRejection(413, "payload_too_large")
    if not raw.strip():
        raise ParserRejection(400, "empty_json_body")
    try:
        text = bytes(raw).decode("utf-8")
        obj = json.loads(text, parse_constant=_reject_non_finite)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ParserRejection(400, "invalid_json") from exc
    if not isinstance(obj, dict):
        raise ParserRejection(400, "json_object_required")
    _check_depth(obj, 1, max_depth)
    reject_ssrf_values(obj)
    return obj


def parse_json_rpc(profile_spec: ProfileSpec, raw: bytes) -> dict:
    """Parse and validate a single JSON-RPC 2.0 request against profile_spec.rpc_methods."""
    obj = parse_json_strict(raw)
    if obj.get("jsonrpc") != "2.0":
        raise ParserRejection(400, "invalid_jsonrpc_version")
    method = obj.get("method")
    if not isinstance(method, str) or method not in profile_spec.rpc_methods:
        raise ParserRejection(403, "rpc_method_denied")
    params = obj.get("params")
    if params is not None and not isinstance(params, dict):
        raise ParserRejection(422, "invalid_rpc_params")
    req_id = obj.get("id")
    if req_id is not None and (isinstance(req_id, bool) or not isinstance(req_id, (str, int))):
        raise ParserRejection(400, "invalid_rpc_id")
    return obj


def _match_route(pattern: str, path: str) -> dict[str, str] | None:
    if pattern == path:
        return {}
    if pattern.endswith("/*"):
        prefix = pattern[:-1]
        if path.startswith(prefix):
            return {"tail": path[len(prefix):]}
        return None
    p_parts = pattern.strip("/").split("/")
    a_parts = path.strip("/").split("/")
    if len(p_parts) != len(a_parts):
        return None
    params: dict[str, str] = {}
    for pp, ap in zip(p_parts, a_parts):
        if pp.startswith("{") and pp.endswith("}"):
            key = pp[1:-1]
            if not ap:
                return None
            params[key] = ap
        elif pp != ap:
            return None
    return params


def parse_profile_request(
    profile_spec: ProfileSpec,
    method: str,
    path: str,
    *,
    query: str = "",
    body_bytes: bytes = b"",
    headers: dict[str, str] | None = None,
) -> ParsedRequest:
    """Match and validate an incoming HTTP request against profile_spec before any upstream I/O."""
    norm_method = str(method or "").upper()
    clean_path = validate_path_and_query(path, query)
    clean_headers = strip_hop_by_hop(headers)

    path_matched = False
    for route in profile_spec.routes:
        params = _match_route(route.path_pattern, clean_path)
        if params is not None:
            path_matched = True
            if route.method == norm_method:
                if route.requires_json:
                    json_body = parse_json_strict(body_bytes)
                else:
                    if not isinstance(body_bytes, (bytes, bytearray)) or len(body_bytes) > MAX_UPLOAD_BYTES:
                        raise ParserRejection(413, "payload_too_large")
                    json_body = None
                return ParsedRequest(
                    route=route,
                    method=norm_method,
                    path=clean_path,
                    path_params=params,
                    json_body=json_body,
                    raw_body=body_bytes,
                    headers=clean_headers,
                )
    if path_matched:
        raise ParserRejection(405, "method_not_allowed")
    raise ParserRejection(404, "route_not_allowed")
