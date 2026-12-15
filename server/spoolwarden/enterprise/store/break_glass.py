"""Break-glass login override (`/etc/filament-kit/enterprise/break-glass.xml`).

Root at the Hub can pause Enterprise login enforcement when PostgreSQL is unreachable or
administrators are locked out. While `break-glass.xml` holds `login="off"`,
`overlay_toggles()` overlays `multiuser_login = False` and `rbac = False` so the Hub falls
back to base-install setup-code operation without touching the database.

The file is always XML (never JSON), written atomically with symlink refusal (`0640`
root:filament-kit), and every activation or clear emits an `enterprise.break_glass` audit
event (directly to PostgreSQL when reachable, otherwise to the root audit spool) plus a
root journal line.
"""
from __future__ import annotations

import errno
import logging
import os
import re
import secrets
import stat
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config, perms, safe_fs

log = logging.getLogger("spoolwarden.enterprise.break_glass")

# Dedicated security logger at INFO so root journal captures break-glass changes regardless
# of Hub log_level configuration.
_SECURITY_LOG = logging.getLogger("spoolwarden.enterprise.break_glass.security")
_SECURITY_LOG.setLevel(logging.INFO)

BREAK_GLASS_VERSION = "1"
BREAK_GLASS_MODE = 0o640
MAX_FILE_BYTES = 8192
MAX_REASON_LEN = 500
MAX_ACTOR_LEN = 200

_BAD_CHARS = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_CTRL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_OPEN_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


def break_glass_path() -> Path:
    """Return `/etc/filament-kit/enterprise/break-glass.xml` (respecting `FK_ETC`)."""
    return config.paths().etc / "enterprise" / "break-glass.xml"


def _clean_text(value: str, *, limit: int, default: str = "") -> str:
    text = _CTRL_CHARS.sub(" ", _BAD_CHARS.sub(" ", str(value or ""))).strip()
    if len(text) > limit:
        text = text[:limit]
    return text or default


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _apply_file_perms(fd: int, path: Path) -> None:
    if not perms.supported():
        return
    key = perms.key_of(path)
    if key and perms.lookup(key) is not None:
        perms.apply(key, fd)
        return
    if getattr(os, "geteuid", lambda: -1)() == 0:
        gid = -1
        try:
            import grp
            gid = grp.getgrnam(config.KIT_USER).gr_gid
        except (ImportError, KeyError):
            gid = -1
        try:
            os.fchown(fd, 0, gid)
        except OSError:
            pass
    try:
        os.fchmod(fd, BREAK_GLASS_MODE)
    except OSError:
        pass


def _ensure_enterprise_etc_dir(parent: Path) -> None:
    if safe_fs.supported():
        if safe_fs.is_link(parent):
            raise OSError(errno.ELOOP, f"{parent} is a symbolic link")
        safe_fs.makedirs(parent)
        try:
            safe_fs.chmod(parent, 0o750)
        except OSError:
            pass
    else:
        parent.mkdir(parents=True, exist_ok=True)


def _write_atomic_xml(path: Path, payload: bytes) -> None:
    parent = path.parent
    _ensure_enterprise_etc_dir(parent)
    if safe_fs.is_link(path):
        raise OSError(errno.ELOOP, f"{path} is a symbolic link")
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS
    fd = -1
    try:
        if safe_fs.supported():
            fd = safe_fs.open_path(tmp, flags, BREAK_GLASS_MODE)
        else:
            fd = os.open(tmp, flags, BREAK_GLASS_MODE)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        _apply_file_perms(fd, path)
        os.close(fd)
        fd = -1
        if safe_fs.supported():
            safe_fs.rename(tmp, path)
            safe_fs.fsync_dir(parent)
        else:
            os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if safe_fs.supported():
                safe_fs.unlink(tmp, missing_ok=True)
            else:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_xml_bytes(path: Path, max_bytes: int = MAX_FILE_BYTES) -> bytes | None:
    flags = os.O_RDONLY | _OPEN_FLAGS
    try:
        if safe_fs.supported():
            fd = safe_fs.open_path(path, flags)
        else:
            fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except (safe_fs.Refused, OSError) as exc:
        log.warning("break-glass file %s refused or unreadable: %s", path, exc)
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            log.warning("break-glass path %s is not a regular file", path)
            return None
        if st.st_size > max_bytes:
            log.warning("break-glass file %s exceeds %d bytes", path, max_bytes)
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return fh.read(max_bytes + 1)
    except OSError as exc:
        log.warning("break-glass file %s read error: %s", path, exc)
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def read_state() -> dict[str, str] | None:
    """Parse `/etc/filament-kit/enterprise/break-glass.xml`, returning attributes or None.

    Missing, symlinked, or malformed files return None (fail closed: login enforcement is
    never accidentally disabled by a damaged file).
    """
    path = break_glass_path()
    raw = _read_xml_bytes(path)
    if raw is None or len(raw) > MAX_FILE_BYTES:
        return None
    try:
        el = DET.fromstring(raw)
    except (ET.ParseError, DefusedXmlException, ValueError) as exc:
        log.warning("break-glass file %s failed XML parse: %s", path, exc)
        return None
    if el.tag != "break-glass":
        log.warning("break-glass file %s has unexpected root tag %r", path, el.tag)
        return None
    if el.get("version") != BREAK_GLASS_VERSION:
        log.warning("break-glass file %s has unsupported version %r", path, el.get("version"))
        return None
    login_val = (el.get("login") or "").strip().lower()
    if login_val != "off":
        return None
    return {
        "version": BREAK_GLASS_VERSION,
        "login": "off",
        "network": "open" if (el.get("network") or "").strip().lower() == "open" else "",
        "set_at": str(el.get("set_at") or ""),
        "set_by": str(el.get("set_by") or ""),
        "reason": str(el.get("reason") or ""),
    }


def is_active() -> bool:
    """Return True iff `break-glass.xml` is present, valid XML, and sets `login="off"`, and the database mode lets
    break-glass answer requests (plan 4.6, T02-D2: never in ENTERPRISE_PG, MIGRATING or RECOVERY_REQUIRED)."""
    from ... import datastore_mode
    if not datastore_mode.network_break_glass_allowed():
        return False
    state = read_state()
    return state is not None and state.get("login") == "off"


def network_open() -> bool:
    """True iff break-glass is active and root also opened the network controls (`break-glass --network-open`): while
    the store is unavailable, mTLS, the admin allow-list and the trusted proxies then fall back to the open defaults
    instead of the last known network policy (network_lkg.py). Never in ENTERPRISE_PG, MIGRATING or RECOVERY_REQUIRED
    (plan 4.6, T02-D2)."""
    from ... import datastore_mode
    if not datastore_mode.network_break_glass_allowed():
        return False
    state = read_state()
    return state is not None and state.get("network") == "open"


def overlay_toggles(toggles: dict[str, bool]) -> dict[str, bool]:
    """Return a copy of `toggles` with `multiuser_login=False` and `rbac=False` when active."""
    out = dict(toggles)
    if is_active():
        out["multiuser_login"] = False
        out["rbac"] = False
    return out


def _emit_break_glass_event(
    *,
    state: str,
    actor: str,
    reason: str,
    severity: str,
    at: datetime,
    network: str = "",
) -> None:
    subject = {"type": "hub", "id": "break_glass", "name": "break-glass"}
    actor_obj = {"type": "cli", "id": actor, "name": actor}
    data: dict[str, str] = {"state": state, "login": "off" if state == "on" else "restored"}
    if network:
        data["network"] = network
    if reason:
        data["reason"] = reason

    _SECURITY_LOG.warning(
        "enterprise.break_glass state=%s actor=%s reason=%s at=%s",
        state,
        actor,
        reason or "-",
        _format_utc(at),
    )

    # Prefer direct DB append when PostgreSQL is reachable; fall back to root spool when down.
    try:
        from . import get as get_store
        store = get_store("helper")
        if store.write is not None:
            with store.write.helper() as tx:
                tx.event(
                    "enterprise.break_glass",
                    subject,
                    actor_obj,
                    data,
                    severity=severity,
                    at=at,
                    has_state_change=False,
                )
            return
    except Exception as exc:  # noqa: BLE001 - DB may be unreachable during break-glass
        log.info("break-glass event could not write to PostgreSQL (%s); spooling locally", exc)

    try:
        from . import audit_spool
        audit_spool.spool_event(
            kind="enterprise.break_glass",
            severity=severity,
            subject=subject,
            actor=actor_obj,
            data=data,
            at=at,
            source="root",
        )
    except Exception as exc:  # noqa: BLE001 - break-glass itself must not fail on spool error
        log.error("break-glass event could not be spooled: %s", exc)


def set_login_off(*, reason: str, actor: str, network_open: bool = False) -> None:
    """Write `/etc/filament-kit/enterprise/break-glass.xml` with `login="off"` and audit it. `network_open`: also open
    the network controls while the store is unavailable (`break-glass --network-open`, root only)."""
    now = datetime.now(timezone.utc)
    clean_actor = _clean_text(actor, limit=MAX_ACTOR_LEN, default="cli")
    clean_reason = _clean_text(reason, limit=MAX_REASON_LEN, default="emergency unlock")

    attrs = {
        "version": BREAK_GLASS_VERSION,
        "login": "off",
        "set_at": _format_utc(now),
        "set_by": clean_actor,
        "reason": clean_reason,
    }
    if network_open:
        attrs["network"] = "open"
    el = ET.Element("break-glass", attrs)
    payload = ET.tostring(el, encoding="utf-8", xml_declaration=False) + b"\n"
    _write_atomic_xml(break_glass_path(), payload)
    _emit_break_glass_event(
        state="on",
        actor=clean_actor,
        reason=clean_reason,
        severity="warn",
        at=now,
        network="open" if network_open else "",
    )


def clear(*, actor: str) -> bool:
    """Remove `/etc/filament-kit/enterprise/break-glass.xml` if present and audit the clear.

    Returns True if an override file was present and removed, False if already absent.
    """
    path = break_glass_path()
    st = safe_fs.lstat(path)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, f"{path} is a symbolic link")

    if safe_fs.supported():
        safe_fs.unlink(path)
        safe_fs.fsync_dir(path.parent)
    else:
        path.unlink(missing_ok=True)

    now = datetime.now(timezone.utc)
    clean_actor = _clean_text(actor, limit=MAX_ACTOR_LEN, default="cli")
    _emit_break_glass_event(
        state="off",
        actor=clean_actor,
        reason="cleared",
        severity="info",
        at=now,
    )
    return True
