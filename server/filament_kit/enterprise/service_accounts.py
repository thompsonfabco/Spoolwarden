"""Enterprise API service accounts (`fka_` bearer tokens in `etc/enterprise/service_accounts.xml`)."""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import ipaddress
import logging
import secrets
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo
from . import rbac
from .policy import _locked_file, _read_nofollow, _write_atomic

log = logging.getLogger("filament_kit.enterprise.service_accounts")

class ServiceAccountError(ValueError):
    """Raised on invalid service account creation or management operations."""


def _accounts_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "service_accounts.xml", "enterprise/service_accounts.xml")


def _usage_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "sa_usage.xml", "enterprise/sa_usage.xml")


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat(timespec="seconds")


def _strip_ctrl(val: str | None) -> str:
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _public_account(acc: dict) -> dict:
    out = copy.deepcopy(acc)
    out.pop("token_hash", None)
    return out


def _parse_accounts_xml(raw: bytes) -> list[dict]:
    if not raw.strip():
        return []
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise ServiceAccountError(f"Malformed service accounts XML: {exc}") from exc
    if root.tag != "service-accounts":
        raise ServiceAccountError("Invalid service accounts root element")

    accounts: list[dict] = []
    for el in root.findall("account"):
        sa_id = el.attrib.get("id", "").strip()
        if not sa_id:
            continue
        cidrs = [c.text.strip() for c in el.findall("cidr") if c.text and c.text.strip()]
        accounts.append(
            {
                "id": sa_id,
                "name": el.attrib.get("name", ""),
                "role": el.attrib.get("role", ""),
                "token_hash": el.attrib.get("token_hash", ""),
                "active": el.attrib.get("active", "true").lower() == "true",
                "created_at": el.attrib.get("created_at", ""),
                "expires_at": el.attrib.get("expires_at", ""),
                "last_used_at": el.attrib.get("last_used_at", ""),
                "created_by": el.attrib.get("created_by", ""),
                "owner_id": el.attrib.get("owner_id", ""),
                "allowed_cidrs": cidrs,
            }
        )
    return accounts


def _render_accounts_xml(accounts: list[dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<service-accounts version="1">']
    for acc in accounts:
        attrs = [
            f'id={quoteattr(str(acc["id"]))}',
            f'name={quoteattr(_strip_ctrl(acc["name"]))}',
            f'role={quoteattr(_strip_ctrl(acc["role"]))}',
            f'token_hash={quoteattr(str(acc["token_hash"]))}',
            f'active={quoteattr("true" if acc.get("active", True) else "false")}',
            f'created_at={quoteattr(str(acc.get("created_at", "")))}',
            f'expires_at={quoteattr(str(acc.get("expires_at", "")))}',
            f'last_used_at={quoteattr(str(acc.get("last_used_at", "")))}',
            f'created_by={quoteattr(_strip_ctrl(acc.get("created_by", "")))}',
            f'owner_id={quoteattr(_strip_ctrl(acc.get("owner_id", "")))}',
        ]
        cidrs = acc.get("allowed_cidrs") or []
        if not cidrs:
            lines.append(f'  <account {" ".join(attrs)}/>')
        else:
            lines.append(f'  <account {" ".join(attrs)}>')
            for cidr in cidrs:
                lines.append(f"    <cidr>{_strip_ctrl(cidr)}</cidr>")
            lines.append("  </account>")
    lines.append("</service-accounts>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _parse_usage_xml(raw: bytes) -> dict[str, str]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise ServiceAccountError(f"Malformed service account usage XML: {exc}") from exc
    if root.tag != "service-account-usage":
        raise ServiceAccountError("Invalid service account usage root element")
    usage: dict[str, str] = {}
    for el in root.findall("usage"):
        sa_id = el.attrib.get("id", "").strip()
        last_used = el.attrib.get("last_used_at", "").strip()
        if sa_id and last_used:
            usage[sa_id] = last_used
    return usage


def _render_usage_xml(usage: dict[str, str]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<service-account-usage version="1">']
    for sa_id in sorted(usage):
        last_used = usage[sa_id]
        if sa_id and last_used:
            lines.append(
                f'  <usage id={quoteattr(_strip_ctrl(sa_id))} last_used_at={quoteattr(_strip_ctrl(last_used))}/>'
            )
    lines.append("</service-account-usage>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def create_service_account(
    name: str,
    role: str,
    *,
    expires_in_days: int = 90,
    allowed_cidrs: list[str] | None = None,
    created_by: str = "",
    owner_id: str = "",
) -> tuple[str, dict]:
    """Create a new service account and return `(raw_token, public_dict)`.

    `owner_id` is the id of the user who created it: deleting or deactivating that user disables the account.
    """
    clean_name = _strip_ctrl(name).strip()
    if not clean_name:
        raise ServiceAccountError("Service account name cannot be empty")

    clean_role = _strip_ctrl(role).strip()
    if not clean_role or rbac.get_role(clean_role) is None:
        raise ServiceAccountError(f"Unknown role: {role!r}")

    if isinstance(expires_in_days, bool) or not isinstance(expires_in_days, int) or not (1 <= expires_in_days <= 3650):
        raise ServiceAccountError("expires_in_days must be an integer between 1 and 3650")

    norm_cidrs: list[str] = []
    for raw_cidr in allowed_cidrs or []:
        text = str(raw_cidr or "").strip()
        if not text:
            continue
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ServiceAccountError(f"Invalid CIDR {raw_cidr!r}: {exc}") from exc
        norm_cidrs.append(str(net))

    raw_token = f"fka_{secrets.token_urlsafe(32)}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now = _now_utc()
    created_at = now.isoformat(timespec="seconds")
    expires_at = (now + dt.timedelta(days=expires_in_days)).isoformat(timespec="seconds")

    acc = {
        "id": f"sa_{secrets.token_hex(8)}",
        "name": clean_name,
        "role": clean_role,
        "token_hash": token_hash,
        "active": True,
        "created_at": created_at,
        "expires_at": expires_at,
        "last_used_at": "",
        "created_by": _strip_ctrl(created_by).strip(),
        "owner_id": _strip_ctrl(owner_id).strip(),
        "allowed_cidrs": norm_cidrs,
    }

    path = _accounts_path()
    with _locked_file(path):
        accounts = _parse_accounts_xml(_read_nofollow(path))
        accounts.append(acc)
        _write_atomic(path, _render_accounts_xml(accounts), 0o640)

    return raw_token, _public_account(acc)


def list_service_accounts() -> list[dict]:
    """Return all service accounts without token hashes."""
    path = _accounts_path()
    with _locked_file(path, readonly=True):
        accounts = _parse_accounts_xml(_read_nofollow(path))
    usage_path = _usage_path()
    with _locked_file(usage_path, readonly=True):
        usage = _parse_usage_xml(_read_nofollow(usage_path))
    disabled = _read_disabled()
    for acc in accounts:
        if acc["id"] in usage:
            acc["last_used_at"] = usage[acc["id"]]
        if acc["id"] in disabled:
            acc["active"] = False
    return [_public_account(a) for a in accounts]


def revoke_service_account(sa_id: str) -> bool:
    """Deactivate a service account by id; return True if found."""
    clean_id = (sa_id or "").strip()
    if not clean_id:
        return False
    path = _accounts_path()
    with _locked_file(path):
        accounts = _parse_accounts_xml(_read_nofollow(path))
        target = next((a for a in accounts if a["id"] == clean_id), None)
        if target is None:
            return False
        target["active"] = False
        _write_atomic(path, _render_accounts_xml(accounts), 0o640)
    return True


def _disabled_path() -> Path:
    # Under the state folder, which the kit service can write (its /etc is read-only); the root helper writes the
    # /etc account store instead. verify_token reads both.
    return demo.where(config.paths().state / "enterprise" / "sa_disabled.xml", "enterprise/sa_disabled.xml")


def _read_disabled() -> dict[str, dict]:
    path = _disabled_path()
    with _locked_file(path, readonly=True):
        raw = _read_nofollow(path)
    return _parse_disabled_xml(raw)


def _parse_disabled_xml(raw: bytes) -> dict[str, dict]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise ServiceAccountError(f"Malformed service account disable list XML: {exc}") from exc
    if root.tag != "service-accounts-disabled":
        raise ServiceAccountError("Invalid service account disable list root element")
    return {
        el.attrib["id"]: dict(el.attrib)
        for el in root.findall("account")
        if el.attrib.get("id")
    }


def _render_disabled_xml(entries: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<service-accounts-disabled version="1">']
    for sa_id in sorted(entries):
        e = entries[sa_id]
        lines.append(
            f"  <account id={quoteattr(_strip_ctrl(sa_id))} owner_id={quoteattr(_strip_ctrl(e.get('owner_id', '')))} "
            f"reason={quoteattr(_strip_ctrl(e.get('reason', '')))} at={quoteattr(_strip_ctrl(e.get('at', '')))}/>"
        )
    lines.append("</service-accounts-disabled>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def disable_owned_by(user_id: str, username: str = "") -> list[str]:
    """Disable every active service account owned by `user_id` (or, for an account made before owners were
    recorded, created by `username`); return their ids and emit one event each.

    The disable is written to both stores this process may write: the `active` flag in /etc (the root helper's)
    and the disable list in the state folder (the kit service's). verify_token reads both, so the tokens stay
    refused, also after the owner is re-activated (an administrator makes a new account). If neither store can be
    written, a `disable_failed` event says so.
    """
    clean_id = (user_id or "").strip()
    clean_name = (username or "").strip().lower()
    if not clean_id:
        return []
    path = _accounts_path()
    with _locked_file(path, readonly=True):
        accounts = _parse_accounts_xml(_read_nofollow(path))
    owned = [
        acc for acc in accounts
        if acc.get("active")
        and (
            acc.get("owner_id") == clean_id
            or (not acc.get("owner_id") and clean_name and (acc.get("created_by") or "").strip().lower() == clean_name)
        )
    ]
    if not owned:
        return []
    try:
        already = _read_disabled()
    except (OSError, ServiceAccountError):
        already = {}
    owned = [acc for acc in owned if acc["id"] not in already]
    if not owned:
        return []
    ids = {acc["id"] for acc in owned}
    # Two stores, written independently: the root helper may write only /etc, the kit service only the state
    # folder. verify_token reads both, so either one makes the disable stick.
    state_ok = etc_ok = False
    try:
        flag_path = _disabled_path()
        with _locked_file(flag_path):
            entries = _parse_disabled_xml(_read_nofollow(flag_path))
            for acc in owned:
                entries.setdefault(acc["id"], {"owner_id": clean_id, "reason": "owner_removed", "at": _now_iso()})
            _write_atomic(flag_path, _render_disabled_xml(entries), 0o640)
        state_ok = True
    except (OSError, ServiceAccountError) as exc:
        log.info("Service account disable list not writable here (%s); using the account store", exc)
    try:
        with _locked_file(path):
            accounts = _parse_accounts_xml(_read_nofollow(path))
            for acc in accounts:
                if acc["id"] in ids:
                    acc["active"] = False
            _write_atomic(path, _render_accounts_xml(accounts), 0o640)
        etc_ok = True
    except (OSError, ServiceAccountError) as exc:
        log.info("Service account store not writable here (%s); using the disable list", exc)
    from .. import event_sink

    action = "disabled_owner_removed" if (state_ok or etc_ok) else "disable_failed"
    if action == "disable_failed":
        log.error("Could not record the disable of service accounts %s owned by %s", sorted(ids), clean_id)
    for acc in owned:
        event_sink.emit(
            "enterprise.service_account_changed",
            {"type": "hub", "id": acc["id"]},
            {"target": acc["id"], "action": action, "role": acc.get("role", "")},
        )
    return sorted(ids) if (state_ok or etc_ok) else []


def _owner_usable(owner_id: str, role: str = "") -> bool:
    """True when the owning user still exists, is active and still holds every right of the key's `role` (P7: a key
    minted by an administrator stops when that administrator is demoted); unreadable user store = not usable (fail
    closed)."""
    from . import rbac, users

    try:
        owner = users.get_user(owner_id)
        if owner is None or owner.get("active") is not True:
            return False
        return not role or rbac.is_subset_of(role, str(owner.get("role") or ""))
    except (OSError, ValueError):
        return False


def verify_token(raw_token: str, *, client_ip: str = "") -> dict | None:
    """Verify a raw `fka_` token, enforce expiry/CIDR, update `last_used_at`, and return identity."""
    if not isinstance(raw_token, str) or not raw_token.startswith("fka_"):
        return None
    digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now = _now_utc()

    path = _accounts_path()
    with _locked_file(path, readonly=True):
        accounts = _parse_accounts_xml(_read_nofollow(path))
        matched = None
        for acc in accounts:
            stored_hash = acc.get("token_hash") or ""
            if stored_hash and hmac.compare_digest(stored_hash, digest):
                matched = acc
        if matched is None:
            return None
        if not matched.get("active"):
            return None
        exp = _parse_iso_utc(matched.get("expires_at", ""))
        if exp is None or exp <= now:
            return None
        if matched.get("owner_id") and not _owner_usable(matched["owner_id"], str(matched.get("role") or "")):
            return None
        try:
            if matched["id"] in _read_disabled():
                return None
        except (OSError, ServiceAccountError):
            return None  # an unreadable disable list fails closed

        cidrs = matched.get("allowed_cidrs") or []
        if cidrs:
            if not client_ip:
                return None
            try:
                addr = ipaddress.ip_address(client_ip.strip())
                addr = getattr(addr, "ipv4_mapped", None) or addr
            except ValueError:
                return None
            if not any(addr in ipaddress.ip_network(c, strict=False) for c in cidrs):
                return None

    usage_path = _usage_path()
    with _locked_file(usage_path):
        usage = _parse_usage_xml(_read_nofollow(usage_path))
        usage[matched["id"]] = now.isoformat(timespec="seconds")
        _write_atomic(usage_path, _render_usage_xml(usage), 0o600)

    return {
        "id": matched["id"],
        "name": matched["name"],
        "role": matched["role"],
        "type": "service",
    }
