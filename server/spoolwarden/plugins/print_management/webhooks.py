"""Opt-in scoped webhooks for print management events with egress allowlisting, redaction, and HMAC signing."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import logging
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ... import config, moved_store
from ...datastore_mode import DatastoreRefused, guard_store
from ...enterprise import egress

log = logging.getLogger(__name__)  # this module's logger
API_VERSION = "1"  # Wire version header for signed webhook deliveries.
MAX_SUBSCRIPTIONS_PER_OWNER = 16  # Maximum active webhook subscriptions per owner.
MAX_PAYLOAD_BYTES = 16384  # Maximum serialized JSON payload size in bytes.
MAX_DEAD_LETTER_QUEUE = 100  # Maximum retained failed deliveries before oldest eviction.
MAX_DLQ_PER_OWNER = 100  # Maximum retained failed deliveries per owner before oldest eviction.
MAX_QUEUE_PER_OWNER = 500  # Maximum pending queued deliveries per owner.
MAX_SEEN_PER_OWNER = 1000  # Maximum retained idempotency keys per owner.
MAX_RETRY_ATTEMPTS = 4  # Maximum delivery attempts before moving to the dead-letter queue.
BASE_BACKOFF_S = 1.0  # Initial retry backoff in seconds.
MAX_BACKOFF_S = 30.0  # Maximum retry backoff cap in seconds.
CLAIM_LEASE_S = 300.0  # Seconds a delivery stays claimed by one sender before another may take it (crash recovery).

# Allowlisted production event kinds that can be subscribed to via webhooks.
ALLOWED_EVENT_KINDS = frozenset({
    "job.held",
    "job.approved",
    "attempt.state_changed",
    "command.admitted",
    "command.reconciled",
    "maintenance.changed",
    "work_order.updated",
})

_SENSITIVE_KEYS = frozenset({
    "secret",
    "token",
    "password",
    "passwd",
    "access_code",
    "authorization",
    "cookie",
    "private_key",
    "api_key",
    "client_secret",
    "signing_secret",
    "bearer",
    "auth",
})  # Case-insensitive key substrings redacted from outbound webhook payloads.

_QUERY_CREDENTIAL_KEYS = _SENSITIVE_KEYS | frozenset({"key", "sig", "signature", "pwd"})  # Forbidden query parameter names in destination URLs.
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")  # Matches IPv4 addresses and optional ports.
_HOST_PORT_RE = re.compile(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z0-9-]+:\d{1,5}|\[[0-9a-fA-F:]+\]:\d{1,5}")  # Matches host:port strings without matching ISO timestamps.
_URL_USERINFO_RE = re.compile(r"(https?://)([^/@\s]+@)", re.I)  # Matches embedded credentials in URLs.
_AUTH_HEADER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", re.I)  # Matches inline Bearer/Basic tokens.
_KV_SECRET_RE = re.compile(
    r"(?i)\b(secret|token|password|passwd|access_code|authorization|cookie|private_key|api_key|client_secret)\s*([:=])\s*([^\s,;\"']+)"
)  # Matches inline credential assignments in free-form text.

_LOCK = threading.RLock()  # Serializes state file reads, mutations, and atomic writes.
_REDACTED = "[REDACTED]"  # Replacement marker for redacted secrets.
_REDACTED_IP = "[REDACTED_IP]"  # Replacement marker for redacted IPv4/host:port endpoints.
_MAX_SEEN_IDEMPOTENCY = 1000  # Bound on retained idempotency keys per store file.
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # RFC 6598 shared CGNAT address space blocked from public webhook egress.
# Well-known and local-use NAT64 prefixes blocked from public webhook egress.
_NAT64_NETS = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


class WebhookError(Exception):
    """Base error for webhook validation, state, and delivery failures."""


class WebhookValidationError(WebhookError, ValueError):
    """Raised when a subscription, URL, or payload fails validation."""


class WebhookLimitError(WebhookError):
    """Raised when an owner exceeds MAX_SUBSCRIPTIONS_PER_OWNER."""


class WebhookNotFoundError(WebhookError):
    """Raised when a subscription or delivery does not exist for the caller."""


class WebhookRevokedError(WebhookError):
    """Raised when replaying or delivering to a revoked subscription."""


class WebhookStateError(WebhookError):
    """Raised when the stored webhook state exists but cannot be read; the file is left untouched for recovery."""


def _in_db() -> bool:
    """True in ENTERPRISE_PG: the state is in the `delivery.pm_webhook_*` tables, not in webhooks.json."""
    return moved_store.in_database("O42")


def _pg() -> Any:
    from ...enterprise.store.repos import pm_webhooks
    return pm_webhooks


def in_database() -> bool:
    """True when the state is in PostgreSQL: a caller's right can then be checked inside the write (`opener`)."""
    return _in_db()


def _opened(opener: Callable[[], Any] | None) -> Any:
    """The write transaction of a change: `opener()` when the caller gave one (it checks the caller's right inside
    the transaction it opens, webhooks_api), else the service's own (`moved_store.write`)."""
    return opener() if opener is not None else moved_store.write()


def _sealed() -> Any:
    """The subscription secrets in the database, keyed by subscription id."""
    from ...enterprise.store.repos import forms
    return forms.Sealed("O42")


def _state_dir() -> Path:
    return config.paths().state / "print-management"


def _store_path() -> Path:
    return _state_dir() / "webhooks.json"


def _key_path() -> Path:
    return _state_dir() / "webhooks.key"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            pending = memoryview(data)
            while len(pending):
                written = os.write(fd, pending)
                if written <= 0:
                    raise OSError("short write to webhook state file")
                pending = pending[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_or_create_key() -> bytes:
    path = _key_path()
    guard_store("O43", path, backend="file")
    if path.exists():
        try:
            raw = path.read_bytes().strip()
            key = base64.b64decode(raw, validate=True)
        except (OSError, ValueError) as exc:
            raise RuntimeError("corrupted webhooks.key") from exc
        if len(key) != 32:
            raise RuntimeError("invalid webhooks.key length")
        return key
    key = AESGCM.generate_key(bit_length=256)
    _atomic_write_bytes(path, base64.b64encode(key))
    return key


def _seal_secret(secret: str, sub_id: str) -> str:
    key = _load_or_create_key()
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, secret.encode("utf-8"), sub_id.encode("utf-8"))
    return base64.b64encode(nonce + ct).decode("ascii")


def _unseal_secret(sealed: str, sub_id: str) -> str:
    key = _load_or_create_key()
    blob = base64.b64decode(sealed.encode("ascii"))
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(key).decrypt(nonce, ct, sub_id.encode("utf-8")).decode("utf-8")


def _default_state() -> dict[str, Any]:
    return {
        "version": API_VERSION,
        "egress_allowlist": [],
        "subscriptions": {},
        "queue": [],
        "dead_letter_queue": [],
        "dropped_by_owner": {},
        "seen_idempotency_by_owner": {},
    }


def _load_state() -> dict[str, Any]:
    path = _store_path()
    guard_store("O42", path, backend="file")
    if not path.exists():
        return _default_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_state()
    except (OSError, ValueError) as exc:
        raise WebhookStateError("webhook state file is unreadable; it was left unchanged") from exc
    if not isinstance(data, dict):
        raise WebhookStateError("webhook state file is not a JSON object; it was left unchanged")
    state = _default_state()
    for key in state:
        if key in data:
            state[key] = data[key]
    if not isinstance(state["dropped_by_owner"], dict):
        state["dropped_by_owner"] = {}
    if not isinstance(state["seen_idempotency_by_owner"], dict):
        state["seen_idempotency_by_owner"] = {}
    return state


def _save_state(state: dict[str, Any]) -> None:
    path = _store_path()
    guard_store("O42", path, backend="file")
    payload = json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
    _atomic_write_bytes(path, payload)


def _assert_public_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_private
        or addr.is_unspecified
        or not addr.is_global
    ):
        raise WebhookValidationError("webhook destination address is not public")
    if addr.version == 4 and addr in _CGNAT_NET:
        raise WebhookValidationError("webhook destination address is not public")
    if addr.version == 6 and (
        addr.ipv4_mapped is not None
        or addr.sixtofour is not None
        or addr.teredo is not None
        or any(addr in net for net in _NAT64_NETS)
    ):
        raise WebhookValidationError("webhook destination address is not public")


def _normalize_allowlist_entry(entry: str) -> str:
    if not isinstance(entry, str):
        raise WebhookValidationError("allowlist host must be a string")
    host = entry.strip().lower().rstrip(".")
    if not host:
        raise WebhookValidationError("allowlist host cannot be empty")
    is_wildcard = host.startswith("*.")
    check = host[2:] if is_wildcard else host
    if not egress.valid_host(check) or egress.host_refused(check) is not None:
        raise WebhookValidationError(f"disallowed allowlist host: {entry!r}")
    try:
        ip = egress.literal_address(check)
    except ValueError as exc:
        raise WebhookValidationError(f"disallowed allowlist host: {entry!r}") from exc
    if is_wildcard:
        if ip is not None or check.split(".")[-1].isdigit():
            raise WebhookValidationError(f"disallowed allowlist wildcard: {entry!r}")
    elif ip is not None:
        _assert_public_address(ip)
    elif check.split(".")[-1].isdigit():
        raise WebhookValidationError(f"disallowed allowlist host: {entry!r}")
    return host


def set_egress_allowlist(hosts: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    """Configure the explicit HTTPS destination host allowlist for webhook deliveries."""
    if isinstance(hosts, (str, bytes)) or not isinstance(hosts, (list, tuple, set)):
        raise WebhookValidationError("egress_allowlist must be a list of hosts")
    normalized = sorted({_normalize_allowlist_entry(h) for h in hosts})
    if _in_db():
        with moved_store.write() as tx:
            _pg().set_egress(tx, normalized)
        return normalized
    with _LOCK:
        state = _load_state()
        state["egress_allowlist"] = normalized
        _save_state(state)
    return normalized


def get_egress_allowlist() -> list[str]:
    """Return the configured webhook egress allowlist (empty list by default)."""
    if _in_db():
        with moved_store.read() as tx:
            return _pg().egress(tx)
    with _LOCK:
        return list(_load_state().get("egress_allowlist") or [])


def _host_matches_allowlist(host: str, allowlist: list[str]) -> bool:
    for pattern in allowlist:
        pat = pattern.strip().lower().rstrip(".")
        if pat == host:
            return True
        if pat.startswith("*.") and host.endswith(pat[1:]) and len(host) > len(pat[1:]):
            return True
    return False


def validate_destination_url(url: str, allowlist: list[str] | None = None) -> str:
    """Validate that a webhook URL is HTTPS, non-SSRF, credential-free, and in the egress allowlist."""
    if not isinstance(url, str) or not url.strip():
        raise WebhookValidationError("webhook url must be a non-empty string")
    raw = url.strip()
    if any(ch.isspace() for ch in raw):
        raise WebhookValidationError("webhook url must not contain whitespace")
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise WebhookValidationError("invalid webhook url") from exc
    if parsed.scheme.lower() != "https":
        raise WebhookValidationError("webhook url must use https://")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise WebhookValidationError("webhook url must not embed credentials")
    if port is not None and not (1 <= port <= 65535):
        raise WebhookValidationError("invalid webhook url port")
    for qkey, _ in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        low_q = qkey.strip().lower()
        if any(tok in low_q for tok in _QUERY_CREDENTIAL_KEYS):
            raise WebhookValidationError("webhook url must not carry query credentials")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or not egress.valid_host(host):
        raise WebhookValidationError("webhook url has an invalid host")
    why = egress.host_refused(host)
    if why is not None:
        raise WebhookValidationError(f"webhook destination host is refused ({why})")
    try:
        ip = egress.literal_address(host)
    except ValueError as exc:
        raise WebhookValidationError("webhook url has an invalid host") from exc
    if ip is not None:
        _assert_public_address(ip)
    elif host.split(".")[-1].isdigit():
        raise WebhookValidationError("webhook url has an invalid host")
    active_allowlist = get_egress_allowlist() if allowlist is None else list(allowlist)
    if not active_allowlist or not _host_matches_allowlist(host, active_allowlist):
        raise WebhookValidationError("webhook destination host is not in the egress allowlist")
    return raw


def _is_sensitive_key(key: str) -> bool:
    low = str(key).strip().lower()
    return any(tok in low for tok in _SENSITIVE_KEYS)


def _redact_string(text: str) -> str:
    out = _URL_USERINFO_RE.sub(rf"\1{_REDACTED}@", text)
    out = _AUTH_HEADER_RE.sub(rf"\1 {_REDACTED}", out)
    out = _KV_SECRET_RE.sub(rf"\1\2{_REDACTED}", out)
    out = _IPV4_RE.sub(_REDACTED_IP, out)
    out = _HOST_PORT_RE.sub(_REDACTED_IP, out)
    return out


def redact_payload(obj: Any) -> Any:
    """Recursively redact secrets, credentials, and printer/host IP endpoints from webhook data."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = _REDACTED
            else:
                cleaned[key_str] = redact_payload(v)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [redact_payload(item) for item in obj]
    if isinstance(obj, str):
        return _redact_string(obj)
    return obj


def sign_payload(secret: str, timestamp: int | str, delivery_id: str, body_bytes: bytes) -> str:
    """Compute the X-Spoolwarden-Signature-256 HMAC-SHA256 header value."""
    signed = f"{timestamp}.{delivery_id}.".encode("utf-8") + body_bytes
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_signature(secret: str, timestamp: int | str, delivery_id: str, body_bytes: bytes, signature: str) -> bool:
    """Constant-time verification for X-Spoolwarden-Signature-256."""
    expected = sign_payload(secret, timestamp, delivery_id, body_bytes)
    return hmac.compare_digest(expected, str(signature or ""))


def build_headers(secret: str, timestamp: int | str, delivery_id: str, idempotency_key: str, body_bytes: bytes) -> dict[str, str]:
    """Build signed outbound webhook HTTP headers."""
    return {
        "Content-Type": "application/json",
        "X-Spoolwarden-Webhook-Version": API_VERSION,
        "X-Spoolwarden-Delivery-Id": delivery_id,
        "X-Spoolwarden-Idempotency-Key": idempotency_key,
        "X-Spoolwarden-Timestamp": str(timestamp),
        "X-Spoolwarden-Signature-256": sign_payload(secret, timestamp, delivery_id, body_bytes),
    }


def _public_subscription(sub: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": sub["id"],
        "api_version": API_VERSION,
        "owner_id": sub["owner_id"],
        "project_key": sub["project_key"],
        "pool_id": sub["pool_id"],
        "url": sub["url"],
        "event_kinds": list(sub["event_kinds"]),
        "description": sub.get("description", ""),
        "secret_fingerprint": sub["secret_fingerprint"],
        "created_at": sub["created_at"],
        "revoked_at": sub.get("revoked_at"),
    }


def _public_delivery(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivery_id": rec["delivery_id"],
        "subscription_id": rec["subscription_id"],
        "owner_id": rec["owner_id"],
        "event_kind": rec["event_kind"],
        "idempotency_key": rec["idempotency_key"],
        "attempt": rec["attempt"],
        "status": rec["status"],
        "last_error": rec.get("last_error"),
        "last_status_code": rec.get("last_status_code"),
        "created_at": rec["created_at"],
        "next_attempt_at": rec.get("next_attempt_at"),
        "failed_at": rec.get("failed_at"),
    }


def create_subscription(
    *,
    owner_id: str,
    url: str,
    event_kinds: list[str],
    project_key: str = "default",
    pool_id: str = "default",
    description: str = "",
    opener: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Create a scoped webhook subscription and return its signing secret once. `opener` (PostgreSQL only) opens the
    write transaction with the caller's right checked inside it."""
    if not isinstance(owner_id, str):
        raise WebhookValidationError("owner_id is required")
    owner_id = owner_id.strip()
    if not owner_id:
        raise WebhookValidationError("owner_id is required")
    if not isinstance(project_key, str) or not project_key.strip():
        raise WebhookValidationError("project_key is required")
    if not isinstance(pool_id, str) or not pool_id.strip():
        raise WebhookValidationError("pool_id is required")
    if not isinstance(event_kinds, list) or not event_kinds:
        raise WebhookValidationError("event_kinds must be a non-empty list")
    if any(not isinstance(k, str) or k not in ALLOWED_EVENT_KINDS for k in event_kinds):
        raise WebhookValidationError("event_kinds contains an unsupported event kind")
    if len(set(event_kinds)) != len(event_kinds):
        raise WebhookValidationError("event_kinds must not contain duplicates")
    if _in_db():
        return _pg_create_subscription(owner_id, url, event_kinds, project_key, pool_id, description, opener)

    with _LOCK:
        state = _load_state()
        allowlist = list(state.get("egress_allowlist") or [])
        validated_url = validate_destination_url(url, allowlist=allowlist)
        active_for_owner = sum(
            1 for sub in state["subscriptions"].values()
            if sub["owner_id"] == owner_id and sub.get("revoked_at") is None
        )
        if active_for_owner >= MAX_SUBSCRIPTIONS_PER_OWNER:
            raise WebhookLimitError("maximum active webhook subscriptions reached for owner")

        sub_id = f"whsub_{uuid.uuid4().hex}"
        raw_secret = f"whsec_{secrets.token_urlsafe(32)}"
        fingerprint = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()[:16]
        secret_hash = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()
        now = time.time()
        record = {
            "id": sub_id,
            "owner_id": owner_id.strip(),
            "project_key": project_key.strip(),
            "pool_id": pool_id.strip(),
            "url": validated_url,
            "event_kinds": list(event_kinds),
            "description": str(description or "")[:200],
            "secret_fingerprint": fingerprint,
            "secret_sha256": secret_hash,
            "secret_sealed": _seal_secret(raw_secret, sub_id),
            "created_at": now,
            "revoked_at": None,
        }
        state["subscriptions"][sub_id] = record
        _save_state(state)

    out = _public_subscription(record)
    out["signing_secret"] = raw_secret
    return out


def _reading(tx: Any) -> Any:
    """The caller's open transaction (`tx`), so its rows and the caller's scope come from one snapshot; else a read
    of its own."""
    if tx is not None:
        return contextlib.nullcontext(tx)
    return moved_store.read()


def list_subscriptions(owner_id: str, *, tx: Any = None) -> list[dict[str, Any]]:
    """List webhook subscriptions owned by owner_id without exposing secret material. `tx` (PostgreSQL only): read in
    the caller's transaction."""
    if _in_db():
        with _reading(tx) as tx:
            subs = [_public_subscription(sub) for sub in _pg().subscriptions(tx, owner_id)]
        subs.sort(key=lambda item: item["created_at"])
        return subs
    with _LOCK:
        state = _load_state()
        subs = [
            _public_subscription(sub)
            for sub in state["subscriptions"].values()
            if sub["owner_id"] == owner_id
        ]
    subs.sort(key=lambda item: item["created_at"])
    return subs


def get_subscription(subscription_id: str, owner_id: str, *, tx: Any = None) -> dict[str, Any] | None:
    """Return a single subscription and its dead-letter entries if owned by owner_id. `tx` (PostgreSQL only): read
    in the caller's transaction."""
    if _in_db():
        pg = _pg()
        with _reading(tx) as tx:
            sub = pg.subscription(tx, subscription_id)
            if sub is None or sub["owner_id"] != owner_id:
                return None
            out = _public_subscription(sub)
            out["queued_count"] = pg.queued_count(tx, subscription_id)
            out["dead_letters"] = [_public_delivery(item) for item in pg.dead_letters(tx, owner_id, subscription_id)]
        return out
    with _LOCK:
        state = _load_state()
        sub = state["subscriptions"].get(subscription_id)
        if sub is None or sub["owner_id"] != owner_id:
            return None
        out = _public_subscription(sub)
        out["queued_count"] = sum(1 for item in state["queue"] if item["subscription_id"] == subscription_id)
        out["dead_letters"] = [
            _public_delivery(item)
            for item in state["dead_letter_queue"]
            if item["subscription_id"] == subscription_id
        ]
        return out


def revoke_subscription(subscription_id: str, owner_id: str, *,
                        opener: Callable[[], Any] | None = None) -> dict[str, Any] | None:
    """Revoke a subscription, purge queued deliveries, and block future delivery or replay. `opener` (PostgreSQL
    only) opens the write transaction with the caller's right checked inside it."""
    if _in_db():
        pg = _pg()
        with _opened(opener) as tx:
            pg.lock_owner(tx, owner_id)    # before the subscription, in enqueue's order
            sub = pg.subscription(tx, subscription_id, lock=True)
            if sub is None or sub["owner_id"] != owner_id:
                return None
            pg.revoke(tx, subscription_id, pg.exact(time.time()))
            _sealed().delete(tx, subscription_id)
            pg.purge_queued(tx, subscription_id)
            return _public_subscription(pg.subscription(tx, subscription_id))
    with _LOCK:
        state = _load_state()
        sub = state["subscriptions"].get(subscription_id)
        if sub is None or sub["owner_id"] != owner_id:
            return None
        if sub.get("revoked_at") is None:
            sub["revoked_at"] = time.time()
        sub["secret_sealed"] = ""
        state["queue"] = [item for item in state["queue"] if item["subscription_id"] != subscription_id]
        _save_state(state)
        return _public_subscription(sub)


def _scope_matches(sub: dict[str, Any], owner_id: str, project_key: str, pool_id: str) -> bool:
    if sub["owner_id"] != owner_id:
        return False
    if sub["project_key"] != "*" and sub["project_key"] != project_key:
        return False
    if sub["pool_id"] != "*" and sub["pool_id"] != pool_id:
        return False
    return True


def _idempotency_seen(state: dict[str, Any], owner_id: str, sub_id: str, idempotency_key: str) -> bool:
    token = f"{sub_id}:{idempotency_key}"
    owner_seen = (state.get("seen_idempotency_by_owner") or {}).get(owner_id) or []
    if token in owner_seen:
        return True
    for bucket in (state["queue"], state["dead_letter_queue"]):
        if any(item["subscription_id"] == sub_id and item["idempotency_key"] == idempotency_key for item in bucket):
            return True
    return False


def _record_idempotency(state: dict[str, Any], owner_id: str, sub_id: str, idempotency_key: str) -> None:
    token = f"{sub_id}:{idempotency_key}"
    by_owner = state.setdefault("seen_idempotency_by_owner", {})
    seen = by_owner.setdefault(owner_id, [])
    if token not in seen:
        seen.append(token)
        if len(seen) > MAX_SEEN_PER_OWNER:
            del seen[: len(seen) - MAX_SEEN_PER_OWNER]


def _append_owner_queue(state: dict[str, Any], rec: dict[str, Any]) -> None:
    owner_id = rec["owner_id"]
    queue = state["queue"]
    queue.append(rec)
    owner_indices = [idx for idx, item in enumerate(queue) if item["owner_id"] == owner_id]
    dropped_by_owner = state.setdefault("dropped_by_owner", {})
    while len(owner_indices) > MAX_QUEUE_PER_OWNER:
        evict_idx = owner_indices.pop(0)
        queue.pop(evict_idx)
        owner_indices = [i - 1 if i > evict_idx else i for i in owner_indices]
        dropped_by_owner[owner_id] = int(dropped_by_owner.get(owner_id) or 0) + 1


def enqueue_scoped_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Redact, validate, and enqueue an event for matching active subscriptions."""
    if not isinstance(event, dict):
        raise WebhookValidationError("event must be a mapping")
    event_kind = event.get("event_kind") or event.get("kind")
    if not isinstance(event_kind, str) or event_kind not in ALLOWED_EVENT_KINDS:
        raise WebhookValidationError("unsupported webhook event_kind")
    owner_id = str(event.get("owner_id") or "").strip()
    project_key = str(event.get("project_key") or "default").strip()
    pool_id = str(event.get("pool_id") or "default").strip()
    if not owner_id:
        raise WebhookValidationError("event owner_id is required")
    idempotency_key = str(event.get("idempotency_key") or event.get("event_id") or uuid.uuid4().hex).strip()
    redacted = redact_payload(event.get("payload") or {})
    envelope = {
        "api_version": API_VERSION,
        "event_kind": event_kind,
        "owner_id": owner_id,
        "project_key": project_key,
        "pool_id": pool_id,
        "idempotency_key": idempotency_key,
        "payload": redacted,
    }
    body_text = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
    if len(body_text.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise WebhookValidationError("webhook payload exceeds MAX_PAYLOAD_BYTES")

    if _in_db():
        return _pg_enqueue(owner_id, project_key, pool_id, event_kind, idempotency_key, body_text)
    now = time.time()
    created: list[dict[str, Any]] = []
    with _LOCK:
        state = _load_state()
        for sub_id, sub in state["subscriptions"].items():
            if sub.get("revoked_at") is not None:
                continue
            if event_kind not in sub["event_kinds"]:
                continue
            if not _scope_matches(sub, owner_id, project_key, pool_id):
                continue
            if _idempotency_seen(state, owner_id, sub_id, idempotency_key):
                continue
            delivery_id = f"whdel_{uuid.uuid4().hex}"
            rec = {
                "delivery_id": delivery_id,
                "subscription_id": sub_id,
                "owner_id": owner_id,
                "event_kind": event_kind,
                "idempotency_key": idempotency_key,
                "body": body_text,
                "attempt": 0,
                "status": "queued",
                "last_error": None,
                "last_status_code": None,
                "created_at": now,
                "next_attempt_at": now,
                "failed_at": None,
            }
            _append_owner_queue(state, rec)
            _record_idempotency(state, owner_id, sub_id, idempotency_key)
            created.append(_public_delivery(rec))
        if created:
            _save_state(state)
    return created


def _default_sender(url: str, headers: dict[str, str], body_bytes: bytes) -> tuple[int, str]:
    validated = validate_destination_url(url)
    target = urllib.parse.urlsplit(validated)
    host = (target.hostname or "").strip().lower().rstrip(".")
    port = target.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return 0, _redact_string(str(exc))[:160]
    pinned: list[tuple[int, tuple[Any, ...]]] = []
    for family, _, _, _, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise WebhookValidationError("webhook destination resolved to unsupported address family")
        addr = ipaddress.ip_address(sockaddr[0])
        _assert_public_address(addr)
        pinned.append((family, sockaddr))
    if not pinned:
        raise WebhookValidationError("webhook destination resolved to no addresses")
    family, sockaddr = pinned[0]
    conn = http.client.HTTPSConnection(host, port=port, timeout=egress.DEFAULT_TIMEOUT_S)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(egress.DEFAULT_TIMEOUT_S)
            raw.connect(sockaddr)
            conn.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            path = target.path or "/"
            if target.query:
                path = f"{path}?{target.query}"
            conn.request("POST", path, body=body_bytes, headers=headers)
            response = conn.getresponse()
            status = int(response.status)
            if 200 <= status < 300:
                return status, ""
            return status, f"http_{status}"
    except OSError as exc:
        return 0, _redact_string(str(exc))[:160]
    finally:
        conn.close()


def _is_claimed(rec: dict[str, Any], now: float) -> bool:
    """True while another sender holds an unexpired claim on this delivery."""
    return float(rec.get("claim_until") or 0) > now


def _release_claim(subscription_id: str, delivery_id: str) -> None:
    """Drop the claim on one delivery after its send raised, so a later attempt can take it."""
    with _LOCK:
        state = _load_state()
        for bucket in (state["dead_letter_queue"], state["queue"]):
            for item in bucket:
                if item["subscription_id"] == subscription_id and item["delivery_id"] == delivery_id:
                    if item.pop("claim_until", None) is not None:
                        _save_state(state)
                    return


def _push_dead_letter(state: dict[str, Any], rec: dict[str, Any], now: float) -> None:
    rec["status"] = "dead_letter"
    rec["failed_at"] = now
    owner_id = rec["owner_id"]
    dlq = state["dead_letter_queue"]
    dlq.append(rec)
    owner_indices = [idx for idx, item in enumerate(dlq) if item["owner_id"] == owner_id]
    dropped_by_owner = state.setdefault("dropped_by_owner", {})
    while len(owner_indices) > MAX_DLQ_PER_OWNER:
        evict_idx = owner_indices.pop(0)
        dlq.pop(evict_idx)
        owner_indices = [i - 1 if i > evict_idx else i for i in owner_indices]
        dropped_by_owner[owner_id] = int(dropped_by_owner.get(owner_id) or 0) + 1


def _send_one(
    sub: dict[str, Any],
    rec: dict[str, Any],
    allowlist: list[str],
    sender: Callable[[str, dict[str, str], bytes], int | tuple[int, str]],
    now: float,
    secret: str | None = None,
) -> tuple[bool, int, str]:
    """One signed send. `secret` is the subscription's signing secret when the caller has it (the database store);
    otherwise it is unsealed from the file record."""
    validate_destination_url(sub["url"], allowlist=allowlist)
    if secret is None:
        secret = _unseal_secret(sub["secret_sealed"], sub["id"])
    body_bytes = rec["body"].encode("utf-8")
    headers = build_headers(secret, int(now), rec["delivery_id"], rec["idempotency_key"], body_bytes)
    try:
        res = sender(sub["url"], headers, body_bytes)
        if isinstance(res, tuple):
            code, err = int(res[0]), str(res[1] or "")
        else:
            code, err = int(res), ""
    except DatastoreRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - delivery transport failures become bounded retries
        return False, 0, _redact_string(str(exc))[:160]
    if 200 <= code < 300:
        return True, code, ""
    return False, code, _redact_string(err or f"http_{code}")[:160]


def deliver_pending(
    *,
    sender: Callable[[str, dict[str, str], bytes], int | tuple[int, str]] | None = None,
    now: float | None = None,
    max_items: int | None = None,
) -> dict[str, int]:
    """Attempt delivery of due queued webhooks with bounded exponential backoff and DLQ capping."""
    tx_sender = sender or _default_sender
    current_time = float(time.time() if now is None else now)
    if _in_db():
        return _pg_deliver_pending(tx_sender, current_time, max_items)
    delivered = 0
    retried = 0
    dead_lettered = 0
    purged = 0

    due: list[tuple[dict[str, Any], dict[str, Any]]] = []
    with _LOCK:
        state = _load_state()
        allowlist = list(state.get("egress_allowlist") or [])
        for rec in state["queue"]:
            sub = state["subscriptions"].get(rec["subscription_id"])
            if sub is None or sub.get("revoked_at") is not None:
                continue
            if max_items is not None and len(due) >= max_items:
                continue
            if float(rec.get("next_attempt_at") or 0) > current_time:
                continue
            if _is_claimed(rec, current_time):
                continue
            due.append((dict(sub), dict(rec)))
            rec["claim_until"] = current_time + CLAIM_LEASE_S
        if due:
            _save_state(state)

    results: dict[str, tuple[bool, int, str]] = {}
    for sub_snap, rec_snap in due:
        try:
            results[rec_snap["delivery_id"]] = _send_one(sub_snap, rec_snap, allowlist, tx_sender, current_time)
        except WebhookValidationError as exc:
            results[rec_snap["delivery_id"]] = (False, 0, _redact_string(str(exc))[:160])

    with _LOCK:
        state = _load_state()
        remaining: list[dict[str, Any]] = []
        for rec in state["queue"]:
            sub = state["subscriptions"].get(rec["subscription_id"])
            if sub is None or sub.get("revoked_at") is not None:
                purged += 1
                continue
            delivery_id = rec["delivery_id"]
            if delivery_id not in results:
                remaining.append(rec)
                continue
            rec.pop("claim_until", None)
            ok, code, err = results[delivery_id]
            if ok:
                delivered += 1
                continue
            rec["attempt"] = int(rec.get("attempt") or 0) + 1
            rec["last_status_code"] = code or None
            rec["last_error"] = _redact_string(err or "delivery_failed")[:160]
            if rec["attempt"] >= MAX_RETRY_ATTEMPTS:
                _push_dead_letter(state, rec, current_time)
                dead_lettered += 1
            else:
                backoff = min(BASE_BACKOFF_S * (2 ** rec["attempt"]), MAX_BACKOFF_S)
                rec["status"] = "retrying"
                rec["next_attempt_at"] = current_time + backoff
                remaining.append(rec)
                retried += 1
        state["queue"] = remaining
        _save_state(state)

    return {
        "delivered": delivered,
        "retried": retried,
        "dead_lettered": dead_lettered,
        "purged": purged,
    }


def replay_delivery(
    subscription_id: str,
    delivery_id: str,
    owner_id: str,
    *,
    sender: Callable[[str, dict[str, str], bytes], int | tuple[int, str]] | None = None,
    now: float | None = None,
    opener: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Replay a queued or dead-lettered delivery with a fresh timestamp and the same idempotency key. `opener`
    (PostgreSQL only) opens the transaction that leases the delivery, with the caller's right checked inside it; the
    send itself happens after that transaction ended."""
    tx_sender = sender or _default_sender
    current_time = float(time.time() if now is None else now)
    if _in_db():
        return _pg_replay_delivery(subscription_id, delivery_id, owner_id, tx_sender, current_time, opener)
    with _LOCK:
        state = _load_state()
        sub = state["subscriptions"].get(subscription_id)
        if sub is None or sub["owner_id"] != owner_id:
            raise WebhookNotFoundError("webhook subscription not found")
        if sub.get("revoked_at") is not None:
            raise WebhookRevokedError("cannot replay delivery for a revoked subscription")
        allowlist = list(state.get("egress_allowlist") or [])
        rec_snap = None
        for bucket in (state["dead_letter_queue"], state["queue"]):
            for item in bucket:
                if item["subscription_id"] == subscription_id and item["delivery_id"] == delivery_id:
                    if _is_claimed(item, current_time):
                        return {
                            "status": "in_flight",
                            "subscription_id": subscription_id,
                            "delivery_id": delivery_id,
                            "idempotency_key": item["idempotency_key"],
                            "timestamp": int(current_time),
                        }
                    item["claim_until"] = current_time + CLAIM_LEASE_S
                    rec_snap = dict(item)
                    break
            if rec_snap is not None:
                break
        if rec_snap is None:
            raise WebhookNotFoundError("webhook delivery not found")
        _save_state(state)
        sub_snap = dict(sub)

    try:
        ok, code, err = _send_one(sub_snap, rec_snap, allowlist, tx_sender, current_time)
    except BaseException:
        _release_claim(subscription_id, delivery_id)
        raise

    with _LOCK:
        state = _load_state()
        sub = state["subscriptions"].get(subscription_id)
        if sub is None or sub["owner_id"] != owner_id:
            raise WebhookNotFoundError("webhook subscription not found")
        if sub.get("revoked_at") is not None:
            raise WebhookRevokedError("cannot replay delivery for a revoked subscription")
        target_bucket = None
        target_idx = -1
        for bucket in (state["dead_letter_queue"], state["queue"]):
            for idx, item in enumerate(bucket):
                if item["subscription_id"] == subscription_id and item["delivery_id"] == delivery_id:
                    target_bucket = bucket
                    target_idx = idx
                    break
            if target_bucket is not None:
                break
        if target_bucket is None:
            raise WebhookNotFoundError("webhook delivery not found")
        rec = target_bucket[target_idx]
        rec.pop("claim_until", None)
        if ok:
            target_bucket.pop(target_idx)
            _save_state(state)
            return {
                "status": "delivered",
                "subscription_id": subscription_id,
                "delivery_id": delivery_id,
                "idempotency_key": rec["idempotency_key"],
                "timestamp": int(current_time),
            }
        rec["last_status_code"] = code or None
        rec["last_error"] = _redact_string(err or "replay_failed")[:160]
        _save_state(state)
        return {
            "status": "failed",
            "subscription_id": subscription_id,
            "delivery_id": delivery_id,
            "idempotency_key": rec["idempotency_key"],
            "timestamp": int(current_time),
            "last_status_code": rec["last_status_code"],
            "last_error": rec["last_error"],
        }


def get_dead_letter_queue(owner_id: str, subscription_id: str | None = None) -> dict[str, Any]:
    """Return dead-lettered deliveries visible to owner_id without secret material."""
    if _in_db():
        pg = _pg()
        with moved_store.read() as tx:
            items = [_public_delivery(item) for item in pg.dead_letters(tx, owner_id, subscription_id)]
            return {"items": items, "dropped_count": pg.dropped(tx, owner_id)}
    with _LOCK:
        state = _load_state()
        items = [
            _public_delivery(item)
            for item in state["dead_letter_queue"]
            if item["owner_id"] == owner_id and (subscription_id is None or item["subscription_id"] == subscription_id)
        ]
        dropped_count = int((state.get("dropped_by_owner") or {}).get(owner_id) or 0)
    return {"items": items, "dropped_count": dropped_count}


# ---- ENTERPRISE_PG: the same answers from the delivery.pm_webhook_* tables. No transaction stays open over a send:
# a delivery is leased in one transaction, sent, and its result written in another, matched on that lease. A sender
# that dies after the receiver took the delivery leaves the lease; once it runs out the same delivery id is sent again.

def _pg_create_subscription(owner_id: str, url: str, event_kinds: list[str], project_key: str, pool_id: str,
                            description: str, opener: Callable[[], Any] | None = None) -> dict[str, Any]:
    pg = _pg()
    with _opened(opener) as tx:
        pg.lock_owner(tx, owner_id)
        validated_url = validate_destination_url(url, allowlist=pg.egress(tx))
        if pg.count_active(tx, owner_id) >= MAX_SUBSCRIPTIONS_PER_OWNER:
            raise WebhookLimitError("maximum active webhook subscriptions reached for owner")
        sub_id = f"whsub_{uuid.uuid4().hex}"
        raw_secret = f"whsec_{secrets.token_urlsafe(32)}"
        record = {
            "id": sub_id,
            "owner_id": owner_id,
            "project_key": project_key.strip(),
            "pool_id": pool_id.strip(),
            "url": validated_url,
            "event_kinds": list(event_kinds),
            "description": str(description or "")[:200],
            "secret_fingerprint": hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()[:16],
            "secret_sha256": hashlib.sha256(raw_secret.encode("utf-8")).hexdigest(),
            "created_at": pg.exact(time.time()),
            "revoked_at": None,
        }
        pg.add_subscription(tx, record)
        _sealed().put(tx, sub_id, raw_secret, actor=owner_id)
    out = _public_subscription(record)
    out["signing_secret"] = raw_secret
    return out


def _pg_enqueue(owner_id: str, project_key: str, pool_id: str, event_kind: str, idempotency_key: str,
                body_text: str) -> list[dict[str, Any]]:
    pg = _pg()
    now = pg.exact(time.time())
    created: list[dict[str, Any]] = []
    with moved_store.write() as tx:
        pg.lock_owner(tx, owner_id)
        for sub in pg.subscriptions(tx, owner_id, active=True):
            sub_id = sub["id"]
            if event_kind not in sub["event_kinds"] or not _scope_matches(sub, owner_id, project_key, pool_id):
                continue
            if pg.seen(tx, owner_id, sub_id, idempotency_key):
                continue
            rec = {
                "delivery_id": f"whdel_{uuid.uuid4().hex}",
                "subscription_id": sub_id,
                "owner_id": owner_id,
                "event_kind": event_kind,
                "idempotency_key": idempotency_key,
                "body": body_text,
                "attempt": 0,
                "status": "queued",
                "last_error": None,
                "last_status_code": None,
                "created_at": now,
                "next_attempt_at": now,
                "failed_at": None,
            }
            pg.add_delivery(tx, rec)
            evicted = pg.cap_queue(tx, owner_id, MAX_QUEUE_PER_OWNER)
            if evicted:
                pg.add_dropped(tx, owner_id, evicted)
            pg.record_seen(tx, owner_id, sub_id, idempotency_key, MAX_SEEN_PER_OWNER)
            created.append(_public_delivery(rec))
    return created


def _pg_keys(tx: Any, sealed: Any, subscription_ids: Any) -> dict[str, str | None]:
    """Each subscription's signing secret. One that cannot be opened is None and logged (its delivery then fails and backs off);
    when two or more fail and none opens, the error."""
    from ...enterprise.secrets_store import SecretsError
    keys: dict[str, str | None] = {}
    bad: list[Exception] = []  # why each unreadable secret did not open
    for sid in subscription_ids:
        try:
            keys[sid] = sealed.get(tx, sid)
        except SecretsError as e:
            keys[sid] = None
            bad.append(e)
            log.warning("webhook subscription %s: its secret cannot be opened", sid)
    if len(bad) > 1 and not any(keys.values()):
        raise bad[-1]
    return keys


def _pg_deliver_pending(tx_sender: Callable[[str, dict[str, str], bytes], int | tuple[int, str]], current_time: float,
                        max_items: int | None) -> dict[str, int]:
    pg = _pg()
    sealed = _sealed()
    lease = pg.exact(current_time + CLAIM_LEASE_S)
    with moved_store.write() as tx:
        allowlist = pg.egress(tx)
        claimed = pg.claim_due(tx, now=current_time, lease_until=lease, limit=max_items)
        subs = {sid: pg.subscription(tx, sid) for sid in {rec["subscription_id"] for rec in claimed}}
        keys = _pg_keys(tx, sealed, subs)

    results: dict[str, tuple[bool, int, str]] = {}
    for rec in claimed:
        sid = rec["subscription_id"]
        if keys[sid] is None:
            results[rec["delivery_id"]] = (False, 0, "subscription secret is missing")
            continue
        try:
            results[rec["delivery_id"]] = _send_one(subs[sid], rec, allowlist, tx_sender, current_time, secret=keys[sid])
        except WebhookValidationError as exc:
            results[rec["delivery_id"]] = (False, 0, _redact_string(str(exc))[:160])

    delivered = retried = dead_lettered = 0
    with moved_store.write() as tx:
        for owner_id in sorted({rec["owner_id"] for rec in claimed}):
            pg.lock_owner(tx, owner_id)
        purged = pg.purge_revoked(tx)
        failed_owners: set[str] = set()
        for rec in claimed:
            delivery_id = rec["delivery_id"]
            row = pg.delivery(tx, delivery_id, lock=True)
            if row is None or row["lease_until"] != lease:
                continue  # purged, evicted, or leased again by another sender after this lease ran out
            ok, code, err = results[delivery_id]
            if ok:
                pg.delete_delivery(tx, delivery_id)
                delivered += 1
                continue
            attempt = int(row["attempt"] or 0) + 1
            values: dict[str, Any] = {"lease_until": None, "attempt": attempt, "last_status_code": code or None,
                                      "last_error": _redact_string(err or "delivery_failed")[:160]}
            if attempt >= MAX_RETRY_ATTEMPTS:
                values.update(status=pg.DEAD_LETTER, failed_at=current_time)
                failed_owners.add(row["owner_id"])
                dead_lettered += 1
            else:
                values.update(status="retrying",
                              next_attempt_at=current_time + min(BASE_BACKOFF_S * (2 ** attempt), MAX_BACKOFF_S))
                retried += 1
            pg.change_delivery(tx, delivery_id, values)
        for owner_id in sorted(failed_owners):
            evicted = pg.cap_dead_letters(tx, owner_id, MAX_DLQ_PER_OWNER)
            if evicted:
                pg.add_dropped(tx, owner_id, evicted)
    return {"delivered": delivered, "retried": retried, "dead_lettered": dead_lettered, "purged": purged}


def _pg_replay_delivery(subscription_id: str, delivery_id: str, owner_id: str,
                        tx_sender: Callable[[str, dict[str, str], bytes], int | tuple[int, str]],
                        current_time: float, opener: Callable[[], Any] | None = None) -> dict[str, Any]:
    pg = _pg()
    lease = pg.exact(current_time + CLAIM_LEASE_S)

    def _subscription(tx: Any) -> dict[str, Any]:
        sub = pg.subscription(tx, subscription_id)
        if sub is None or sub["owner_id"] != owner_id:
            raise WebhookNotFoundError("webhook subscription not found")
        if sub["revoked_at"] is not None:
            raise WebhookRevokedError("cannot replay delivery for a revoked subscription")
        return sub

    def _delivery(tx: Any) -> dict[str, Any]:
        rec = pg.delivery(tx, delivery_id, lock=True)
        if rec is None or rec["subscription_id"] != subscription_id:
            raise WebhookNotFoundError("webhook delivery not found")
        return rec

    with _opened(opener) as tx:
        sub = _subscription(tx)
        allowlist = pg.egress(tx)
        rec = _delivery(tx)
        if rec["lease_until"] is not None and rec["lease_until"] > current_time:
            return {
                "status": "in_flight",
                "subscription_id": subscription_id,
                "delivery_id": delivery_id,
                "idempotency_key": rec["idempotency_key"],
                "timestamp": int(current_time),
            }
        secret = _sealed().get(tx, subscription_id)
        if secret is None:
            raise WebhookStateError("the subscription's signing secret is missing")
        pg.change_delivery(tx, delivery_id, {"lease_until": lease})

    try:
        ok, code, err = _send_one(sub, rec, allowlist, tx_sender, current_time, secret=secret)
    except BaseException:
        with moved_store.write() as tx:
            row = pg.delivery(tx, delivery_id, lock=True)
            if row is not None and row["lease_until"] == lease:
                pg.change_delivery(tx, delivery_id, {"lease_until": None})
        raise

    with moved_store.write() as tx:
        _subscription(tx)
        rec = _delivery(tx)
        answer = {
            "subscription_id": subscription_id,
            "delivery_id": delivery_id,
            "idempotency_key": rec["idempotency_key"],
            "timestamp": int(current_time),
        }
        if ok:
            pg.delete_delivery(tx, delivery_id)
            return {"status": "delivered", **answer}
        last_status_code = code or None
        last_error = _redact_string(err or "replay_failed")[:160]
        pg.change_delivery(tx, delivery_id, {"lease_until": None, "last_status_code": last_status_code,
                                             "last_error": last_error})
    return {"status": "failed", **answer, "last_status_code": last_status_code, "last_error": last_error}
