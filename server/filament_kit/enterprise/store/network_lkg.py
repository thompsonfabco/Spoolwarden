"""Last known network policy (`/etc/filament-kit/enterprise/network-lkg.xml`).

Every policy save writes the network controls it holds here: `mtls_enabled`, the admin allow-list and the trusted
proxies. When PostgreSQL is unreachable, the toggles and the network readers take them from this file instead of the
built-in defaults, so break-glass keeps the last known network policy: client certificates stay required and the
setup code works only from the allowed addresses.

- No file and `mtls_ca.pem` present: client certificates are required. No file: the allow-list and the trusted proxies
  are unknown, so admin paths are refused and a forwarded request has no address until the store is back. Root writes
  the file at every policy save and every `modules apply` (an upgraded Hub's first one included).
- The off switch is root's alone: `sudo spoolwarden enterprise break-glass --network-open` (break_glass.py) makes the
  outage readers use the open defaults, and is audited like every break-glass change.

The file is XML, written atomically by root with symlink refusal (`0640` root:filament-kit, perms.TABLE), and never
goes into a backup.
"""
from __future__ import annotations

import ipaddress
import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config
from . import break_glass

log = logging.getLogger("filament_kit.enterprise.network_lkg")

LKG_VERSION = "1"
MAX_ENTRIES = 512
MAX_FILE_BYTES = 64 * 1024


def lkg_path() -> Path:
    """Return `/etc/filament-kit/enterprise/network-lkg.xml` (respecting `FK_ETC`)."""
    return config.paths().etc / "enterprise" / "network-lkg.xml"


def _mtls_ca_present() -> bool:
    return (config.paths().etc / "enterprise" / "mtls_ca.pem").is_file()


def _clean_cidrs(raw: object) -> list[str]:
    out: list[str] = []
    for item in list(raw or [])[:MAX_ENTRIES] if isinstance(raw, (list, tuple)) else []:
        try:
            out.append(str(ipaddress.ip_network(str(item).strip(), strict=False)))
        except ValueError:
            continue
    return out


def from_policy(pol: dict) -> dict:
    """The network controls a policy holds: {"mtls_enabled", "admin_allowlist", "trusted_proxies"}."""
    net = (pol or {}).get("network") or {}
    return {
        "mtls_enabled": bool(((pol or {}).get("toggles") or {}).get("mtls_enabled", False)),
        "admin_allowlist": _clean_cidrs(net.get("admin_allowlist")),
        "trusted_proxies": _clean_cidrs(net.get("trusted_proxies")),
    }


def write(pol: dict) -> None:
    """Write the network controls of the policy just saved (root: the helper and the root command line)."""
    net = from_policy(pol)
    lines = [
        f'<network-lkg version={quoteattr(LKG_VERSION)} '
        f'saved_at={quoteattr(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))} '
        f'mtls_enabled={quoteattr("true" if net["mtls_enabled"] else "false")}>'
    ]
    for key in ("admin_allowlist", "trusted_proxies"):
        lines.append(f"  <{key}>")
        for cidr in net[key]:
            lines.append(f"    <entry>{escape(cidr)}</entry>")
        lines.append(f"  </{key}>")
    lines.append("</network-lkg>")
    break_glass._write_atomic_xml(lkg_path(), ("\n".join(lines) + "\n").encode("utf-8"))


def read() -> dict | None:
    """The last known network controls, or None when the file is missing, a link, not a regular file or malformed."""
    path = lkg_path()
    raw = break_glass._read_xml_bytes(path, max_bytes=MAX_FILE_BYTES)
    if raw is None or len(raw) > MAX_FILE_BYTES:
        return None
    try:
        el = DET.fromstring(raw)
    except (ET.ParseError, DefusedXmlException, ValueError) as exc:
        log.warning("network-lkg file %s failed XML parse: %s", path, exc)
        return None
    if el.tag != "network-lkg" or el.get("version") != LKG_VERSION:
        log.warning("network-lkg file %s has an unexpected root or version", path)
        return None
    out: dict = {"mtls_enabled": (el.get("mtls_enabled") or "").strip().lower() == "true"}
    for key in ("admin_allowlist", "trusted_proxies"):
        sub = el.find(key)
        entries = [e.text.strip() for e in sub.findall("entry") if e.text and e.text.strip()] if sub is not None else []
        out[key] = _clean_cidrs(entries)
    return out


def fallback() -> dict:
    """The network controls to use while the store is unavailable: the open defaults when root ran
    `break-glass --network-open`; else the last known ones; else (no file, or one that cannot be read) client
    certificates whenever `mtls_ca.pem` exists, and the allow-list and the trusted proxies unknown (None): an unknown
    allow-list refuses every admin path and unknown proxies give a forwarded request no address, never "every address"
    or "no proxies"."""
    if break_glass.network_open():
        return {"mtls_enabled": False, "admin_allowlist": [], "trusted_proxies": []}
    lkg = read()
    if lkg is not None:
        return lkg
    return {"mtls_enabled": _mtls_ca_present(), "admin_allowlist": None, "trusted_proxies": None}
