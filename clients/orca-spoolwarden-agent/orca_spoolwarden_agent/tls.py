"""Strict TLS and origin validation for HTTPS and WSS connections."""
from __future__ import annotations

import ssl
import urllib.parse
from pathlib import Path

ALLOWED_HTTP_SCHEMES = frozenset({"https"})  # only HTTPS is permitted for HTTP requests
ALLOWED_WS_SCHEMES = frozenset({"wss"})  # only WSS is permitted for WebSocket status streams


def build_strict_ssl_context(
    *,
    ca_file: str | Path | None = None,
    client_cert: str | Path | None = None,
    client_key: str | Path | None = None,
) -> ssl.SSLContext:
    """Create a strict TLSv1.2+ SSLContext with CERT_REQUIRED and hostname verification enabled."""
    cafile_arg = str(ca_file) if ca_file is not None else None
    ctx = ssl.create_default_context(cafile=cafile_arg)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if client_cert is not None:
        ctx.load_cert_chain(
            certfile=str(client_cert),
            keyfile=str(client_key) if client_key is not None else None,
        )
    return ctx


def validate_https_origin(url: str) -> str:
    """Validate an HTTPS base URL and return its canonical `https://host[:port]` origin."""
    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme.lower() not in ALLOWED_HTTP_SCHEMES:
        raise ValueError(f"insecure or unsupported scheme {parsed.scheme!r}; https is required")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")
    if parsed.username or parsed.password:
        raise ValueError("embedded URL credentials are forbidden")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    if parsed.port is None or parsed.port == 443:
        return f"https://{host.lower()}"
    return f"https://{host.lower()}:{parsed.port}"


def validate_wss_url(url: str) -> urllib.parse.SplitResult:
    """Validate a WSS URL and return the parsed SplitResult."""
    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme.lower() not in ALLOWED_WS_SCHEMES:
        raise ValueError(f"insecure or unsupported WebSocket scheme {parsed.scheme!r}; wss is required")
    if not parsed.hostname:
        raise ValueError("WSS URL must include a hostname")
    if parsed.username or parsed.password:
        raise ValueError("embedded URL credentials are forbidden")
    return parsed
