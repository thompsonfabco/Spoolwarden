"""Non-blocking SIEM forwarding (RFC 5424 syslog over TLS/TCP, HTTPS webhook) and hash-chained audit export."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .. import demo
from . import policy, users

log = logging.getLogger("filament_kit.enterprise.siem")

_QUEUE: queue.Queue = queue.Queue(maxsize=2048)
_WORKER_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None
_TIMEOUT_S = 5.0
_WEBHOOK_RETRIES = 2


class SiemError(RuntimeError):
    """Raised when synchronous SIEM delivery or configuration fails."""


def _cef_escape_header(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("|", "\\|")


def _cef_escape_ext(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _format_payload(event: dict, fmt: str) -> str:
    if str(fmt or "json").lower() == "cef":
        kind = _cef_escape_header(str(event.get("kind") or "event"))
        ts = _cef_escape_ext(str(event.get("at") or event.get("ts") or ""))
        actor = event.get("actor") or {}
        subject = event.get("subject") or {}
        actor_name = _cef_escape_ext(str(actor.get("name") or actor.get("type") or ""))
        actor_type = _cef_escape_ext(str(actor.get("type") or ""))
        subj_id = _cef_escape_ext(str(subject.get("id") or ""))
        msg = _cef_escape_ext(json.dumps(event.get("data") or {}, separators=(",", ":"), default=str))
        return f"CEF:0|ThompsonFab|Spoolwarden|1.0|{kind}|{kind}|5|rt={ts} suser={actor_name} src={actor_type} cs1={subj_id} msg={msg}"
    return json.dumps(event, separators=(",", ":"), default=str)


def _format_syslog(event: dict, fmt: str) -> str:
    ts = str(event.get("at") or event.get("ts") or datetime.now(timezone.utc).isoformat())
    hostname = (socket.gethostname() or "localhost").split()[0]
    kind = str(event.get("kind") or "event").replace(" ", "_")[:32] or "-"
    payload = _format_payload(event, fmt)
    return f"<134>1 {ts} {hostname} spoolwarden - {kind} - {payload}"


def _ssl_context() -> ssl.SSLContext:
    ca_bundle = users.get_secret("ca_bundle")
    if ca_bundle:
        return ssl.create_default_context(cadata=ca_bundle)
    return ssl.create_default_context()


def _send_syslog(event: dict, cfg: dict) -> None:
    host = str(cfg.get("syslog_host") or "").strip()
    if not host:
        return
    port = int(cfg.get("syslog_port") or 6514)
    use_tls = bool(cfg.get("syslog_tls", True))
    fmt = str(cfg.get("format") or "json")
    line = (_format_syslog(event, fmt) + "\n").encode("utf-8")

    sock = socket.create_connection((host, port), timeout=_TIMEOUT_S)
    try:
        sock.settimeout(_TIMEOUT_S)
        if use_tls:
            ctx = _ssl_context()
            with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
                tls_sock.settimeout(_TIMEOUT_S)
                tls_sock.sendall(line)
        else:
            sock.sendall(line)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _validate_webhook_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise SiemError(f"Disallowed or invalid SIEM webhook URL: {url!r}")


def _send_webhook(event: dict, cfg: dict) -> None:
    url = str(cfg.get("webhook_url") or "").strip()
    if not url:
        return
    _validate_webhook_url(url)
    body = json.dumps(event, separators=(",", ":"), default=str).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    secret = users.get_secret("siem_webhook_secret")
    if secret:
        sig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-Spoolwarden-Signature"] = f"sha256={sig}"

    ctx = _ssl_context() if url.lower().startswith("https://") else None
    last_exc: Exception | None = None
    for attempt in range(_WEBHOOK_RETRIES + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT_S, context=ctx) as resp:
                resp.read()
            return
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_exc = exc
            if attempt < _WEBHOOK_RETRIES:
                time.sleep(0.1 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _deliver_event(event: dict, cfg: dict) -> None:
    if cfg.get("syslog_host"):
        try:
            _send_syslog(event, cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("SIEM syslog delivery failed: %s", exc)
    if cfg.get("webhook_url"):
        try:
            _send_webhook(event, cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("SIEM webhook delivery failed: %s", exc)


def _worker_loop() -> None:
    while True:
        event, cfg = _QUEUE.get()
        try:
            _deliver_event(event, cfg)
        except Exception:  # noqa: BLE001
            log.exception("Unexpected SIEM worker error")
        finally:
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(
                target=_worker_loop,
                name="spoolwarden-siem",
                daemon=True,
            )
            _WORKER.start()


def enqueue(event_dict: dict) -> None:
    """Queue an event for background SIEM forwarding; never raises."""
    try:
        if demo.is_on():
            return
        pol = policy.load_policy()
        if not pol.get("toggles", {}).get("siem_forwarding", False):
            return
        siem_cfg = pol.get("siem") or {}
        if not (siem_cfg.get("syslog_host") or siem_cfg.get("webhook_url")):
            return
        _ensure_worker()
        _QUEUE.put_nowait((dict(event_dict), dict(siem_cfg)))
    except Exception:  # noqa: BLE001 - SIEM forwarding must never break event emission
        pass


def test_siem(cfg: dict | None = None) -> dict:
    """Synchronously send a test event to configured SIEM targets; raises `SiemError` on failure."""
    if cfg is not None and isinstance(cfg, dict) and isinstance(cfg.get("siem"), dict):
        siem_cfg = cfg["siem"]
    elif cfg is not None:
        siem_cfg = cfg
    else:
        siem_cfg = policy.load_policy().get("siem", {})

    host = str(siem_cfg.get("syslog_host") or "").strip()
    webhook = str(siem_cfg.get("webhook_url") or "").strip()
    if not host and not webhook:
        raise SiemError("No SIEM target configured (syslog_host or webhook_url required)")
    if webhook:
        _validate_webhook_url(webhook)

    test_event = {
        "kind": "siem.test",
        "ts": datetime.now(timezone.utc).isoformat(),
        "actor": {"type": "system", "name": "spoolwarden"},
        "subject": {"type": "siem", "id": "test"},
        "data": {"message": "Spoolwarden SIEM connectivity test"},
    }
    targets: list[str] = []
    if host:
        try:
            _send_syslog(test_event, siem_cfg)
        except Exception as exc:
            raise SiemError(f"Syslog delivery failed: {exc}") from exc
        targets.append("syslog")
    if webhook:
        try:
            _send_webhook(test_event, siem_cfg)
        except Exception as exc:
            raise SiemError(f"Webhook delivery failed: {exc}") from exc
        targets.append("webhook")
    return {"ok": True, "targets": targets}


def hash_chain_events(events: list[dict]) -> list[dict]:
    """Return copies of `events` annotated with `prev_hash` and `entry_hash` SHA-256 chain."""
    prev_hash = "0" * 64
    chained: list[dict] = []
    for ev in events:
        item = dict(ev)
        item.pop("prev_hash", None)
        item.pop("entry_hash", None)
        canonical = json.dumps(item, sort_keys=True, separators=(",", ":"), default=str)
        entry_hash = hashlib.sha256((canonical + prev_hash).encode("utf-8")).hexdigest()
        item["prev_hash"] = prev_hash
        item["entry_hash"] = entry_hash
        chained.append(item)
        prev_hash = entry_hash
    return chained
