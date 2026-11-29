"""Enterprise user accounts, scrypt password hashing, per-user lockout, and secrets storage."""
from __future__ import annotations

import copy
import datetime as dt
import errno
import hashlib
import hmac
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo
from . import secrets_store
from .policy import _locked_file, _read_nofollow, _write_atomic, load_policy

SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 2 ** 26}
SECRET_KEYS = frozenset(
    {
        "ldap_bind_pw",
        "saml_sp_key",
        "saml_sp_cert",
        "ca_bundle",
        "siem_webhook_secret",
        "oidc_client_secret",
        "scim_token",
        "acme_account_key",
    }
)
VALID_SOURCES = frozenset({"local", "ldap", "saml", "oidc", "scim"})
_COMMON_PASSWORDS = frozenset(
    {
        "password1234",
        "password12345",
        "password123456",
        "admin1234567",
        "admin12345678",
        "administrator",
        "123456789012",
        "1234567890123",
        "qwertyuiopas",
        "qwerty123456",
        "letmein12345",
        "welcome12345",
        "changeme1234",
        "spoolwarden1",
        "filamentkit1",
        "password",
        "12345678",
        "1234567890",
        "qwerty12345",
        "password123!",
        "admin123456!",
        "changeme12345",
        "changeme123456",
        "welcome123456",
        "letmein123456",
        "000000000000",
        "111111111111",
        "abcdefghijkl",
        "iloveyou1234",
        "monkey123456",
        "dragon123456",
        "sunshine1234",
        "princess1234",
        "football1234",
        "baseball1234",
        "trustno12345",
        "superman1234",
        "batman123456",
        "master123456",
        "shadow123456",
        "ashley123456",
        "michael12345",
        "jennifer1234",
        "jordan123456",
        "harley123456",
        "ranger123456",
        "buster123456",
        "thomas123456",
        "robert123456",
        "daniel123456",
        "andrew123456",
        "joshua123456",
        "charlie12345",
        "pepper123456",
        "ginger123456",
        "summer123456",
        "winter123456",
        "spring123456",
        "autumn123456",
        "p@ssword1234",
        "passw0rd1234",
        "p@ssw0rd1234",
        "spoolwarden12",
        "filamentkit12",
        "3dprinter123",
        "printer12345",
        "klipper12345",
        "octoprint123",
        "mainsail1234",
        "fluidd123456",
    }
)
_DUMMY_HASH_LOCK = threading.Lock()
_DUMMY_HASH: str | None = None
_AUTH_USER_LOCKS_MAX = 4096
_AUTH_USER_LOCKS_GUARD = threading.Lock()
_AUTH_USER_LOCKS: dict[str, threading.Lock] = {}


def _auth_lock_for(clean_username: str) -> threading.Lock:
    with _AUTH_USER_LOCKS_GUARD:
        lock = _AUTH_USER_LOCKS.get(clean_username)
        if lock is None:
            if len(_AUTH_USER_LOCKS) >= _AUTH_USER_LOCKS_MAX:
                for k in list(_AUTH_USER_LOCKS):
                    if not _AUTH_USER_LOCKS[k].locked():
                        del _AUTH_USER_LOCKS[k]
                        if len(_AUTH_USER_LOCKS) < _AUTH_USER_LOCKS_MAX:
                            break
                if len(_AUTH_USER_LOCKS) >= _AUTH_USER_LOCKS_MAX:
                    del _AUTH_USER_LOCKS[next(iter(_AUTH_USER_LOCKS))]
            lock = threading.Lock()
            _AUTH_USER_LOCKS[clean_username] = lock
        return lock


class UserError(ValueError):
    """Raised on invalid user management operations."""


class AuthError(UserError):
    """Raised on authentication or lockout failures."""

    def __init__(self, message: str, *, reason: str = "auth_failed") -> None:
        super().__init__(message)
        self.reason = reason


def _users_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "users.xml", "enterprise/users.xml")


def _ext_users_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "ext_users.xml", "enterprise/ext_users.xml")


def _mfa_state_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "mfa_state.xml", "enterprise/mfa_state.xml")


def _parse_mfa_state_xml(raw: bytes) -> dict[str, dict]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError, ValueError):
        return {}
    if root.tag != "enterprise-mfa-state":
        return {}
    state: dict[str, dict] = {}
    for el in root.findall("user"):
        uid = (el.attrib.get("id") or "").strip()
        if not uid:
            continue
        entry: dict = {}
        if "mfa_enabled" in el.attrib:
            entry["mfa_enabled"] = el.attrib["mfa_enabled"].strip().lower() in ("1", "true", "yes")
        if "mfa_secret_enc" in el.attrib:
            entry["mfa_secret_enc"] = el.attrib["mfa_secret_enc"]
        if "mfa_recovery_hashes" in el.attrib:
            entry["mfa_recovery_hashes"] = el.attrib["mfa_recovery_hashes"]
        if "mfa_last_step" in el.attrib:
            try:
                entry["mfa_last_step"] = int(el.attrib.get("mfa_last_step", "0") or "0")
            except ValueError:
                entry["mfa_last_step"] = 0
        state[uid] = entry
    return state


def _render_mfa_state_xml(state: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-mfa-state version="1">']
    for uid, entry in sorted(state.items()):
        attrs = [f"id={quoteattr(_strip_ctrl(uid))}"]
        if "mfa_enabled" in entry:
            attrs.append(f"mfa_enabled={quoteattr('1' if entry['mfa_enabled'] else '0')}")
        if "mfa_secret_enc" in entry:
            attrs.append(f"mfa_secret_enc={quoteattr(_strip_ctrl(str(entry['mfa_secret_enc'] or '')))}")
        step = int(entry.get("mfa_last_step", 0) or 0)
        raw_hashes = entry.get("mfa_recovery_hashes", "")
        if isinstance(raw_hashes, (list, tuple, set)):
            rec_str = ",".join(_strip_ctrl(str(h)) for h in raw_hashes if str(h))
        else:
            rec_str = _strip_ctrl(str(raw_hashes or ""))
        attrs.append(f"mfa_last_step={quoteattr(str(step))}")
        attrs.append(f"mfa_recovery_hashes={quoteattr(rec_str)}")
        lines.append(f"  <user {' '.join(attrs)} />")
    lines.append("</enterprise-mfa-state>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _read_mfa_state_file(path: Path) -> dict[str, dict]:
    with _locked_file(path, readonly=True):
        return _parse_mfa_state_xml(_read_nofollow(path))


def _read_users_file(path: Path) -> list[dict]:
    with _locked_file(path, readonly=True):
        return _parse_users_xml(_read_nofollow(path))


def _load_merged_users() -> list[dict]:
    etc_users = _read_users_file(_users_path())
    ext_users = _read_users_file(_ext_users_path())
    seen_ids = {u["id"] for u in etc_users}
    seen_names = {u["username"].lower() for u in etc_users}
    merged = list(etc_users)
    for u in ext_users:
        if u["id"] not in seen_ids and u["username"].lower() not in seen_names:
            merged.append(u)
            seen_ids.add(u["id"])
            seen_names.add(u["username"].lower())
    mfa_state = _read_mfa_state_file(_mfa_state_path())
    if mfa_state:
        for u in merged:
            entry = mfa_state.get(u["id"])
            if not entry:
                continue
            for k in ("mfa_enabled", "mfa_secret_enc", "mfa_recovery_hashes", "mfa_last_step"):
                if k in entry:
                    u[k] = entry[k]
    return merged


def _is_admin_role(role_id: str) -> bool:
    from . import rbac

    return rbac.is_admin_role(role_id)


def _is_rofs_error(exc: OSError) -> bool:
    return exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)


def _lockouts_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "lockouts.xml", "enterprise/lockouts.xml")


def _secrets_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "secrets.xml", "enterprise/secrets.xml")


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _strip_ctrl(val: str | None) -> str:
    """Strip XML-illegal ASCII control characters (ord < 0x20)."""
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT).hex()
    return f"{salt.hex()} {digest}"


def _verify_password(password: str, stored: str) -> bool:
    if not stored or " " not in stored:
        return False
    try:
        salt_hex, digest_hex = stored.split(" ", 1)
        salt_b = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    got = hashlib.scrypt(password.encode("utf-8"), salt=salt_b, **SCRYPT).hex()
    return hmac.compare_digest(got, digest_hex)


def _get_dummy_hash() -> str:
    global _DUMMY_HASH
    with _DUMMY_HASH_LOCK:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = _hash_password("dummy-constant-time-password-0000")
        return _DUMMY_HASH


def _validate_new_password(
    password: object,
    pw_cfg: dict,
    *,
    min_len_override: int | None = None,
    history_hashes: list[str] | tuple[str, ...] = (),
    username: str = "",
) -> None:
    min_len = int(min_len_override if min_len_override is not None else pw_cfg.get("min_length", 12))
    if not isinstance(password, str) or len(password) < min_len:
        raise UserError(f"Password must be at least {min_len} characters")
    if len(set(password)) <= 2:
        raise UserError("Password must contain more than 2 distinct characters")
    clean_username = str(username or "").strip().lower()
    if len(clean_username) >= 3 and clean_username in password.lower():
        raise UserError("Password must not contain the username")
    if bool(pw_cfg.get("check_common", True)) and password.strip().lower() in _COMMON_PASSWORDS:
        raise UserError("Password is too common; choose a stronger password")
    history_count = max(0, int(pw_cfg.get("history_count", 5)))
    if history_count > 0 and history_hashes:
        for old_hash in history_hashes[:history_count]:
            if old_hash and _verify_password(password, old_hash):
                raise UserError("Password was used recently; choose a different password")


def _public_user(user: dict) -> dict:
    out = copy.deepcopy(user)
    out.pop("password_hash", None)
    out.pop("fails", None)
    out.pop("mfa_secret_enc", None)
    out.pop("mfa_recovery_hashes", None)
    out.pop("password_history", None)
    return out


def _parse_users_xml(raw: bytes) -> list[dict]:
    if not raw.strip():
        return []
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise UserError(f"Malformed users XML: {exc}") from exc
    if root.tag != "enterprise-users":
        raise UserError("Invalid users root element")

    users: list[dict] = []
    for el in root.findall("user"):
        fails: list[float] = []
        for f_el in el.findall("fail"):
            try:
                fails.append(float(f_el.attrib.get("t", "0")))
            except ValueError:
                continue
        pw_history: list[str] = [
            h_el.attrib.get("h", "")
            for h_el in el.findall("pw_hist")
            if h_el.attrib.get("h", "")
        ]
        try:
            mfa_last_step = int(el.attrib.get("mfa_last_step", "0") or "0")
        except ValueError:
            mfa_last_step = 0
        users.append(
            {
                "id": el.attrib.get("id", ""),
                "username": el.attrib.get("username", ""),
                "role": el.attrib.get("role", "viewer"),
                "display_name": el.attrib.get("display_name", ""),
                "email": el.attrib.get("email", ""),
                "source": el.attrib.get("source", "local"),
                "external_id": el.attrib.get("external_id", ""),
                "active": el.attrib.get("active", "true").lower() == "true",
                "must_change_password": el.attrib.get("must_change_password", "false").lower() == "true",
                "password_hash": el.attrib.get("password_hash", ""),
                "password_changed_at": el.attrib.get("password_changed_at", ""),
                "mfa_enabled": el.attrib.get("mfa_enabled", "false").lower() == "true",
                "mfa_secret_enc": el.attrib.get("mfa_secret_enc", ""),
                "mfa_recovery_hashes": el.attrib.get("mfa_recovery_hashes", ""),
                "mfa_last_step": mfa_last_step,
                "created_at": el.attrib.get("created_at", ""),
                "updated_at": el.attrib.get("updated_at", ""),
                "last_login_at": el.attrib.get("last_login_at", ""),
                "disabled_by": el.attrib.get("disabled_by", ""),
                "fails": fails,
                "password_history": pw_history,
            }
        )
    return users


def _render_users_xml(users: list[dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-users version="1">']
    for u in users:
        attrs = (
            f"id={quoteattr(_strip_ctrl(u['id']))} "
            f"username={quoteattr(_strip_ctrl(u['username']))} "
            f"role={quoteattr(_strip_ctrl(u['role']))} "
            f"display_name={quoteattr(_strip_ctrl(u.get('display_name', '')))} "
            f"email={quoteattr(_strip_ctrl(u.get('email', '')))} "
            f"source={quoteattr(_strip_ctrl(u.get('source', 'local')))} "
            f"external_id={quoteattr(_strip_ctrl(u.get('external_id', '')))} "
            f"active={quoteattr('true' if u.get('active', True) else 'false')} "
            f"must_change_password={quoteattr('true' if u.get('must_change_password') else 'false')} "
            f"password_hash={quoteattr(_strip_ctrl(u.get('password_hash', '')))} "
            f"password_changed_at={quoteattr(_strip_ctrl(u.get('password_changed_at', '')))} "
            f"mfa_enabled={quoteattr('true' if u.get('mfa_enabled') else 'false')} "
            f"mfa_secret_enc={quoteattr(_strip_ctrl(u.get('mfa_secret_enc', '')))} "
            f"mfa_recovery_hashes={quoteattr(_strip_ctrl(u.get('mfa_recovery_hashes', '')))} "
            f"mfa_last_step={quoteattr(str(int(u.get('mfa_last_step', 0))))} "
            f"created_at={quoteattr(_strip_ctrl(u.get('created_at', '')))} "
            f"updated_at={quoteattr(_strip_ctrl(u.get('updated_at', '')))} "
            f"last_login_at={quoteattr(_strip_ctrl(u.get('last_login_at', '')))} "
            f"disabled_by={quoteattr(_strip_ctrl(u.get('disabled_by', '')))}"
        )
        fails = u.get("fails") or []
        pw_history = u.get("password_history") or []
        if fails or pw_history:
            lines.append(f"  <user {attrs}>")
            for t in fails:
                lines.append(f"    <fail t={quoteattr(repr(float(t)))}/>")
            for h in pw_history:
                if h:
                    lines.append(f"    <pw_hist h={quoteattr(_strip_ctrl(h))}/>")
            lines.append("  </user>")
        else:
            lines.append(f"  <user {attrs}/>")
    lines.append("</enterprise-users>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _parse_lockouts_xml(raw: bytes) -> dict[str, list[float]]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise UserError(f"Malformed lockouts XML: {exc}") from exc
    if root.tag != "enterprise-lockouts":
        raise UserError("Invalid lockouts root element")

    lockouts: dict[str, list[float]] = {}
    for el in root.findall("user"):
        uid = el.attrib.get("id", "")
        if not uid:
            continue
        fails: list[float] = []
        for f_el in el.findall("fail"):
            try:
                fails.append(float(f_el.attrib.get("t", "0")))
            except ValueError:
                continue
        if fails:
            lockouts[uid] = fails
    return lockouts


def _render_lockouts_xml(lockouts: dict[str, list[float]]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-lockouts version="1">']
    for uid, fails in lockouts.items():
        if not uid or not fails:
            continue
        lines.append(f"  <user id={quoteattr(_strip_ctrl(uid))}>")
        for t in fails:
            lines.append(f"    <fail t={quoteattr(repr(float(t)))}/>")
        lines.append("  </user>")
    lines.append("</enterprise-lockouts>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _active_admin_count(users: list[dict], *, exclude_id: str | None = None) -> int:
    return sum(
        1
        for u in users
        if u["id"] != exclude_id and u.get("active", True) and u.get("role") == "administrator"
    )


def _admin_login_path_lost(remaining: list[dict]) -> bool:
    """True when, under the current policy, no active administrator in `remaining` could sign in."""
    from .policy import admin_login_path_exists

    toggles = load_policy()["toggles"]
    return bool(
        toggles.get("multiuser_login")
        and not toggles.get("setup_code_fallback")
        and not admin_login_path_exists(toggles, remaining)
    )


def _require_admin_login_path(remaining: list[dict]) -> None:
    """Refuse a change that would leave no active administrator able to sign in under the current policy."""
    if _admin_login_path_lost(remaining):
        raise UserError("Cannot leave no active administrator who can sign in with an enabled method")


def _check_admin_removal(target: dict, merged: list[dict], deprovision: bool, *, deleting: bool) -> bool:
    """Guard the removal of an active administrator. A Hub change is refused when it would remove the last one or
    the last one able to sign in. Deprovisioning by the directory (SCIM, LDAP sync) always goes through; the
    return value says whether it took the last admin sign-in away, so the caller raises the alarm."""
    remaining = [u for u in merged if u["id"] != target["id"]]
    if not deprovision:
        if _active_admin_count(merged, exclude_id=target["id"]) == 0:
            raise UserError(
                "Cannot delete the last active administrator" if deleting
                else "Cannot demote or disable the last active administrator"
            )
        _require_admin_login_path(remaining)
        return False
    return _active_admin_count(merged, exclude_id=target["id"]) == 0 or _admin_login_path_lost(remaining)


def _alarm_admin_login_lost(target: dict, reason: str) -> None:
    """Directory deprovisioning removed the last administrator able to sign in: a bad security event (SIEM,
    activity log). The way back is the root command line: `spoolwarden enterprise enable-local-accounts`."""
    from .. import event_sink

    event_sink.emit(
        "enterprise.admin_login_lost",
        {"type": "hub", "id": target.get("username") or target.get("id", "")},
        {"target": target.get("username") or target.get("id", ""), "reason": reason},
    )


def list_users() -> list[dict]:
    """Return all user accounts (without password hashes)."""
    return [_public_user(u) for u in _load_merged_users()]


def get_user(user_id: str) -> dict | None:
    """Return a user account by id, or None."""
    for u in _load_merged_users():
        if u["id"] == user_id:
            return _public_user(u)
    return None


def get_by_username(username: str) -> dict | None:
    """Return a user account by case-insensitive username, or None."""
    clean = (username or "").strip().lower()
    if not clean:
        return None
    for u in _load_merged_users():
        if u["username"].lower() == clean:
            return _public_user(u)
    return None


def create_user(
    username: str,
    role: str,
    password: str | None = None,
    display_name: str = "",
    email: str = "",
    source: str = "local",
    external_id: str = "",
    must_change_password: bool = False,
) -> dict:
    """Create a new local or external user account."""
    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    if source not in VALID_SOURCES:
        raise UserError(f"Invalid user source: {source!r}")
    clean_role = _strip_ctrl(role).strip()
    if not clean_role:
        raise UserError("Role cannot be empty")

    pw_hash = ""
    if password is not None:
        pw_cfg = load_policy().get("password", {})
        _validate_new_password(password, pw_cfg, username=clean_user)
        pw_hash = _hash_password(password)

    now = _now_iso()
    etc_path = _users_path()
    ext_path = _ext_users_path()
    is_local = source == "local"
    target_path = etc_path if is_local else ext_path
    other_path = ext_path if is_local else etc_path
    other_users = _read_users_file(other_path)
    try:
        with _locked_file(target_path):
            users = _parse_users_xml(_read_nofollow(target_path))
            if any(u["username"].lower() == clean_user.lower() for u in users) or any(
                u["username"].lower() == clean_user.lower() for u in other_users
            ):
                raise UserError(f"Username {clean_user!r} already exists")
            user = {
                "id": f"usr_{secrets.token_hex(8)}",
                "username": clean_user,
                "role": clean_role,
                "display_name": _strip_ctrl(display_name),
                "email": _strip_ctrl(email),
                "source": source,
                "external_id": _strip_ctrl(external_id),
                "active": True,
                "must_change_password": bool(must_change_password),
                "password_hash": pw_hash,
                "password_changed_at": now if pw_hash else "",
                "mfa_enabled": False,
                "mfa_secret_enc": "",
                "mfa_recovery_hashes": "",
                "mfa_last_step": 0,
                "created_at": now,
                "updated_at": now,
                "last_login_at": "",
                "fails": [],
                "password_history": [],
            }
            users.append(user)
            _write_atomic(target_path, _render_users_xml(users), 0o640)
            return _public_user(user)
    except OSError as exc:
        if is_local and _is_rofs_error(exc):
            raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
        raise


def update_user(
    user_id: str,
    *,
    role: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    active: bool | None = None,
    must_change_password: bool | None = None,
    disabled_by: str = "hub",
    deprovision: bool = False,
) -> dict:
    """Update user metadata or role; refuses demoting or disabling the last active administrator.

    `disabled_by` records who turned the account off (`hub`, `scim`, `ldap_sync`), so SCIM can only turn back on
    an account that SCIM turned off. `deprovision=True` (SCIM or LDAP sync removing a leaver) is never refused by
    the keep-an-administrator guards; taking the last admin sign-in away then raises a bad security event.
    """
    etc_path = _users_path()
    ext_path = _ext_users_path()
    target: dict | None = None
    new_active = True
    role_changed = False
    admin_lost = [False]

    def _apply_update(users: list[dict], path: Path, merged_for_admin: list[dict]) -> dict | None:
        nonlocal new_active, role_changed
        found = next((u for u in users if u["id"] == user_id), None)
        if found is None:
            return None
        new_role = str(role).strip() if role is not None else found["role"]
        new_active = bool(active) if active is not None else found["active"]
        was_active_admin = found["active"] and found["role"] == "administrator"
        will_be_active_admin = new_active and new_role == "administrator"
        if was_active_admin and not will_be_active_admin:
            admin_lost[0] = _check_admin_removal(found, merged_for_admin, deprovision, deleting=False)
        role_changed = new_role != found["role"]
        if found["active"] and not new_active:
            found["disabled_by"] = _strip_ctrl(disabled_by) or "hub"
        elif new_active:
            found["disabled_by"] = ""
        found["role"] = new_role
        found["active"] = new_active
        if display_name is not None:
            found["display_name"] = _strip_ctrl(str(display_name))
        if email is not None:
            found["email"] = _strip_ctrl(str(email))
        if must_change_password is not None:
            found["must_change_password"] = bool(must_change_password)
        found["updated_at"] = _now_iso()
        try:
            _write_atomic(path, _render_users_xml(users), 0o640)
        except OSError as exc:
            if _is_rofs_error(exc):
                raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
            raise
        return found

    with _locked_file(ext_path, readonly=True):
        in_ext = any(u["id"] == user_id for u in _parse_users_xml(_read_nofollow(ext_path)))

    if in_ext:
        with _locked_file(ext_path):
            ext_users = _parse_users_xml(_read_nofollow(ext_path))
            target = _apply_update(ext_users, ext_path, _read_users_file(etc_path) + ext_users)
    else:
        try:
            with _locked_file(etc_path):
                etc_users = _parse_users_xml(_read_nofollow(etc_path))
                target = _apply_update(etc_users, etc_path, etc_users + _read_users_file(ext_path))
        except OSError as exc:
            if _is_rofs_error(exc):
                raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
            raise

    if target is None:
        raise UserError(f"User {user_id!r} not found")
    if (active is not None and not new_active) or role_changed:
        from . import sessions

        try:
            sessions.revoke_user_sessions(user_id)
        except OSError:
            # setup_helper runs with ProtectSystem=strict where /var/lib/filament-kit is read-only;
            # enterprise_tab.py in filament-kit.service handles session revocation.
            pass
    if active is not None and not new_active:
        _disable_owned_service_accounts(user_id, target.get("username", ""))
    if admin_lost[0]:
        _alarm_admin_login_lost(target, disabled_by or "deprovisioned")
    return _public_user(target)


def _disable_owned_service_accounts(user_id: str, username: str = "") -> None:
    """Disable the service accounts `user_id` owns (recorded in the state folder, writable by every process).
    Should that fail, tokens of a gone or inactive owner are still refused at verification."""
    from . import service_accounts

    try:
        service_accounts.disable_owned_by(user_id, username)
    except (OSError, service_accounts.ServiceAccountError):
        pass


def delete_user(user_id: str, *, deprovision: bool = False) -> None:
    """Delete a user account; refuses deleting the last active administrator unless `deprovision` (SCIM)."""
    admin_lost = False
    etc_path = _users_path()
    ext_path = _ext_users_path()

    with _locked_file(ext_path, readonly=True):
        in_ext = any(u["id"] == user_id for u in _parse_users_xml(_read_nofollow(ext_path)))

    if in_ext:
        with _locked_file(ext_path):
            ext_users = _parse_users_xml(_read_nofollow(ext_path))
            target = next((u for u in ext_users if u["id"] == user_id), None)
            if target is None:
                raise UserError(f"User {user_id!r} not found")
            merged = _read_users_file(etc_path) + ext_users
            if target["active"] and target["role"] == "administrator":
                admin_lost = _check_admin_removal(target, merged, deprovision, deleting=True)
            ext_users = [u for u in ext_users if u["id"] != user_id]
            _write_atomic(ext_path, _render_users_xml(ext_users), 0o640)
    else:
        try:
            with _locked_file(etc_path):
                etc_users = _parse_users_xml(_read_nofollow(etc_path))
                target = next((u for u in etc_users if u["id"] == user_id), None)
                if target is None:
                    raise UserError(f"User {user_id!r} not found")
                merged = etc_users + _read_users_file(ext_path)
                if target["active"] and target["role"] == "administrator":
                    admin_lost = _check_admin_removal(target, merged, deprovision, deleting=True)
                etc_users = [u for u in etc_users if u["id"] != user_id]
                _write_atomic(etc_path, _render_users_xml(etc_users), 0o640)
        except OSError as exc:
            if _is_rofs_error(exc):
                raise UserError("User store is read-only; modify this account from the Hub Setup Console") from exc
            raise
    from . import sessions

    try:
        sessions.revoke_user_sessions(user_id)
    except OSError:
        # setup_helper runs with ProtectSystem=strict where /var/lib/filament-kit is read-only;
        # enterprise_tab.py in filament-kit.service handles session revocation.
        pass
    _disable_owned_service_accounts(user_id, target.get("username", ""))
    if admin_lost:
        _alarm_admin_login_lost(target, "scim_deleted")


def set_password(
    user_id: str,
    password: str,
    min_length: int | None = None,
    *,
    keep_session_id: str | None = None,
) -> None:
    """Set or replace a user's local password, enforcing policy and revoking other sessions."""
    pw_cfg = load_policy().get("password", {})
    history_count = max(0, int(pw_cfg.get("history_count", 5)))
    path = _users_path()
    with _locked_file(path):
        users = _parse_users_xml(_read_nofollow(path))
        target = next((u for u in users if u["id"] == user_id), None)
        if target is None:
            raise UserError(f"User {user_id!r} not found")
        recent_hashes = (
            ([target["password_hash"]] if target.get("password_hash") else [])
            + list(target.get("password_history", []))
        )
        _validate_new_password(
            password,
            pw_cfg,
            min_len_override=min_length,
            history_hashes=recent_hashes,
            username=target["username"],
        )
        pw_hash = _hash_password(password)
        if target.get("password_hash") and history_count > 0:
            new_history = [target["password_hash"]] + list(target.get("password_history", []))
            target["password_history"] = new_history[:history_count]
        elif history_count == 0:
            target["password_history"] = []
        now = _now_iso()
        target["password_hash"] = pw_hash
        target["password_changed_at"] = now
        target["must_change_password"] = False
        target["fails"] = []
        target["updated_at"] = now
        _write_atomic(path, _render_users_xml(users), 0o640)

    try:
        clear_user_fails(user_id)
    except OSError:
        pass

    from . import sessions

    try:
        sessions.revoke_user_sessions(user_id, except_session_id=keep_session_id)
        sessions.sync_user_sessions(user_id, must_change_password=False)
    except OSError:
        pass


def authenticate_local(
    username: str,
    password: str,
    policy: dict | None = None,
    *,
    record_lockout: bool = True,
) -> dict:
    """Authenticate a local user with constant-time dummy verification and per-user lockout."""
    pol = policy if policy is not None else load_policy()
    if not pol.get("toggles", {}).get("local_accounts", True):
        raise AuthError("Local account authentication is disabled", reason="local_disabled")
    pw_cfg = pol.get("password", {})
    lock_max = int(pw_cfg.get("lock_max", 5))
    lock_window = int(pw_cfg.get("lock_window_s", 600))

    clean_user = (username or "").strip().lower()
    pw_str = password if isinstance(password, str) else ""
    if not clean_user or not pw_str:
        _verify_password(pw_str, _get_dummy_hash())
        raise AuthError("Invalid username or password", reason="bad_input")

    users_path = _users_path()
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        now = time.time()
        fail_reason: str | None = None
        user_id = ""
        stored_hash = ""
        legacy_fails: list[float] = []
        with _locked_file(users_path, readonly=True):
            users = _parse_users_xml(_read_nofollow(users_path))
            target = next((u for u in users if u["username"].lower() == clean_user), None)
            if target is None:
                fail_reason = "not_found"
            elif not target["active"]:
                fail_reason = "inactive"
            elif target["source"] != "local":
                fail_reason = "non_local"
            elif not target["password_hash"]:
                fail_reason = "no_password"
            else:
                user_id = target["id"]
                stored_hash = target["password_hash"]
                legacy_fails = list(target.get("fails", []))

        if fail_reason is None:
            if record_lockout:
                with _locked_file(lockouts_path):
                    lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                    raw_fails = lockouts.get(user_id, [])
                    if not raw_fails and legacy_fails:
                        raw_fails = legacy_fails
                    fails = [t for t in raw_fails if t > now - lock_window]
                    if len(fails) >= lock_max:
                        if fails != lockouts.get(user_id, []):
                            lockouts[user_id] = fails
                            _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
                        fail_reason = "locked"
            else:
                try:
                    with _locked_file(lockouts_path, readonly=True):
                        lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                        raw_fails = lockouts.get(user_id, []) or legacy_fails
                except OSError:
                    raw_fails = legacy_fails
                fails = [t for t in raw_fails if t > now - lock_window]
                if len(fails) >= lock_max:
                    fail_reason = "locked"

        if fail_reason is not None:
            _verify_password(pw_str, _get_dummy_hash())
            raise AuthError("Invalid username or password", reason=fail_reason)

        ok = _verify_password(pw_str, stored_hash)

        if record_lockout:
            with _locked_file(lockouts_path):
                lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                raw_fails = lockouts.get(user_id, [])
                if not raw_fails and legacy_fails:
                    raw_fails = legacy_fails
                fails = [t for t in raw_fails if t > now - lock_window]
                if not ok:
                    fails.append(now)
                    lockouts[user_id] = fails
                    _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
                    raise AuthError("Invalid username or password", reason="bad_password")
                if len(fails) >= lock_max:
                    lockouts[user_id] = fails
                    _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
                    raise AuthError("Invalid username or password", reason="locked")
                if user_id in lockouts:
                    del lockouts[user_id]
                    _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
        else:
            if not ok:
                raise AuthError("Invalid username or password", reason="bad_password")
            try:
                with _locked_file(lockouts_path, readonly=True):
                    lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                    raw_fails = lockouts.get(user_id, []) or legacy_fails
            except OSError:
                raw_fails = legacy_fails
            fails = [t for t in raw_fails if t > now - lock_window]
            if len(fails) >= lock_max:
                raise AuthError("Invalid username or password", reason="locked")

        login_ts = _now_iso()
        target_user: dict | None = None
        try:
            with _locked_file(users_path):
                users = _parse_users_xml(_read_nofollow(users_path))
                target = next((u for u in users if u["id"] == user_id), None)
                if target is None:
                    raise AuthError("Invalid username or password", reason="not_found")
                if not target["active"]:
                    raise AuthError("Invalid username or password", reason="inactive")
                target["fails"] = []
                target["last_login_at"] = login_ts
                _write_atomic(users_path, _render_users_xml(users), 0o640)
                target_user = copy.deepcopy(target)
        except OSError:
            with _locked_file(users_path, readonly=True):
                users = _parse_users_xml(_read_nofollow(users_path))
                target = next((u for u in users if u["id"] == user_id), None)
                if target is None:
                    raise AuthError("Invalid username or password", reason="not_found")
                if not target["active"]:
                    raise AuthError("Invalid username or password", reason="inactive")
                target_user = copy.deepcopy(target)
                target_user["last_login_at"] = login_ts

        mfa_entry = _read_mfa_state_file(_mfa_state_path()).get(target_user["id"])
        if mfa_entry:
            for k in ("mfa_enabled", "mfa_secret_enc", "mfa_recovery_hashes", "mfa_last_step"):
                if k in mfa_entry:
                    target_user[k] = mfa_entry[k]
        return _public_user(target_user)


def check_lockout(username: str) -> None:
    """Raise `AuthError(..., reason='locked')` if `username` currently exceeds the lockout threshold."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        return
    pw_cfg = load_policy().get("password", {})
    lock_max = int(pw_cfg.get("lock_max", 5))
    lock_window = int(pw_cfg.get("lock_window_s", 600))
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        users = _load_merged_users()
        target = next((u for u in users if u["username"].lower() == clean_user), None)
        if target is None:
            return
        user_id = target["id"]
        legacy_fails = list(target.get("fails", []))
        now = time.time()
        try:
            with _locked_file(lockouts_path, readonly=True):
                lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                raw_fails = lockouts.get(user_id, []) or legacy_fails
        except OSError:
            raw_fails = legacy_fails
        fails = [t for t in raw_fails if t > now - lock_window]
        if len(fails) >= lock_max:
            raise AuthError("Invalid username or password", reason="locked")


def record_auth_failure(username: str) -> None:
    """Record a failed authentication attempt for `username` in `lockouts.xml`."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        return
    pw_cfg = load_policy().get("password", {})
    lock_window = int(pw_cfg.get("lock_window_s", 600))
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        users = _load_merged_users()
        target = next((u for u in users if u["username"].lower() == clean_user), None)
        if target is None:
            return
        user_id = target["id"]
        legacy_fails = list(target.get("fails", []))
        now = time.time()
        try:
            with _locked_file(lockouts_path):
                lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                raw_fails = lockouts.get(user_id, [])
                if not raw_fails and legacy_fails:
                    raw_fails = legacy_fails
                fails = [t for t in raw_fails if t > now - lock_window]
                fails.append(now)
                lockouts[user_id] = fails
                _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
        except OSError:
            pass


def clear_auth_failures(username: str) -> None:
    """Clear recorded failed authentication attempts for `username` in `lockouts.xml`."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        return
    lockouts_path = _lockouts_path()
    with _auth_lock_for(clean_user):
        users = _load_merged_users()
        target = next((u for u in users if u["username"].lower() == clean_user), None)
        if target is None:
            return
        user_id = target["id"]
        try:
            with _locked_file(lockouts_path):
                lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
                if lockouts.pop(user_id, None) is not None:
                    _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)
        except OSError:
            pass


def clear_user_fails(user_id: str | None = None) -> int:
    """Clear recorded failed login attempts for `user_id`, or for all users if `user_id` is None."""
    cleared_ids: set[str] = set()
    lockouts_path = _lockouts_path()
    with _locked_file(lockouts_path):
        lockouts = _parse_lockouts_xml(_read_nofollow(lockouts_path))
        if user_id is None:
            cleared_ids.update(uid for uid, fails in lockouts.items() if fails)
            if lockouts:
                _write_atomic(lockouts_path, _render_lockouts_xml({}), 0o640)
        else:
            if lockouts.pop(user_id, None):
                cleared_ids.add(user_id)
                _write_atomic(lockouts_path, _render_lockouts_xml(lockouts), 0o640)

    users_path = _users_path()
    try:
        with _locked_file(users_path):
            users = _parse_users_xml(_read_nofollow(users_path))
            legacy_cleared = 0
            for u in users:
                if user_id is not None and u["id"] != user_id:
                    continue
                if u.get("fails"):
                    u["fails"] = []
                    cleared_ids.add(u["id"])
                    legacy_cleared += 1
            if legacy_cleared:
                _write_atomic(users_path, _render_users_xml(users), 0o640)
    except OSError:
        pass
    return len(cleared_ids)


def federated_external_id(issuer: str, subject: str) -> str:
    """The stored external id of a SAML or OIDC account: `issuer|subject` (entityID|NameID, iss|sub)."""
    return f"{(issuer or '').strip()}|{(subject or '').strip()}"


_FEDERATED_SOURCES = ("saml", "oidc")


def configured_issuer(source: str, pol: dict | None = None) -> str:
    """The issuer the policy names for a federated source: SAML idp_entity_id, OIDC issuer_url ("" if none)."""
    pol = pol if pol is not None else load_policy()
    if source == "saml":
        return str((pol.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((pol.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    return ""


def _federated_ids_log_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "federated_ids.xml", "enterprise/federated_ids.xml")


def _has_bare_federated(u_list: list[dict], issuers: dict[str, str]) -> bool:
    return any(
        issuers.get(u.get("source", "")) and u.get("external_id") and "|" not in u["external_id"] for u in u_list
    )


def migrate_federated_ids() -> int:
    """Rewrite SAML/OIDC records that hold a bare subject to `issuer|subject` under the issuer configured now.

    Bare ids come from before accounts were keyed on the issuer, or from SCIM while no issuer was configured. Each
    rewrite is recorded in `state/enterprise/federated_ids.xml`. It runs before every policy change
    (validate_policy_change), on each scheduler pass and before an SSO sign-in, so a bare record is claimed by the
    issuer configured before any switch; afterwards only the exact `issuer|subject` matches. Returns the count.
    """
    pol = load_policy()
    issuers = {src: configured_issuer(src, pol) for src in _FEDERATED_SOURCES}
    if not any(issuers.values()):
        return 0
    done: list[tuple[str, str, str]] = []
    for path in (_ext_users_path(), _users_path()):
        try:
            if not _has_bare_federated(_read_users_file(path), issuers):
                continue
            with _locked_file(path):
                u_list = _parse_users_xml(_read_nofollow(path))
                changed = False
                for u in u_list:
                    iss = issuers.get(u.get("source", ""), "")
                    if iss and u.get("external_id") and "|" not in u["external_id"]:
                        u["external_id"] = federated_external_id(iss, u["external_id"])
                        done.append((u["id"], u["source"], iss))
                        changed = True
                if changed:
                    _write_atomic(path, _render_users_xml(u_list), 0o640)
        except OSError:
            # A store this process cannot write is rewritten by the other one (root helper or kit service).
            continue
    if done:
        log_path = _federated_ids_log_path()
        try:
            with _locked_file(log_path):
                raw = _read_nofollow(log_path)
                lines = raw.decode("utf-8").splitlines() if raw.strip() else []
                body = [ln for ln in lines if ln.strip().startswith("<migrated ")]
                now = _now_iso()
                body.extend(
                    f"  <migrated user_id={quoteattr(uid)} source={quoteattr(src)} "
                    f"issuer={quoteattr(_strip_ctrl(iss))} at={quoteattr(now)}/>"
                    for uid, src, iss in done
                )
                out = ['<?xml version="1.0" encoding="utf-8"?>', '<federated-id-migrations version="1">', *body,
                       "</federated-id-migrations>"]
                _write_atomic(log_path, ("\n".join(out) + "\n").encode("utf-8"), 0o640)
        except OSError:
            pass
    return len(done)


def _jit_role_kept_if_admin(found: dict, new_role: str) -> str:
    """The role an SSO login writes. An admin-class role given on the Hub is kept: the IdP mapping can never grant
    one, so it never takes one away either (only the Hub demotes an administrator). This keeps every active
    SSO administrator a real sign-in path, which is what `policy.admin_login_path_exists` counts."""
    if found.get("role") and _is_admin_role(found["role"]):
        return found["role"]
    return new_role


def upsert_external_user(
    source: str,
    external_id: str,
    username: str,
    role: str,
    display_name: str = "",
    email: str = "",
) -> dict:
    """Create or update a JIT-provisioned external (LDAP/SAML/OIDC) user.

    SAML and OIDC pass `external_id` as `issuer|subject` (`federated_external_id`) and match only that: records
    stored with a bare subject are rewritten under the issuer configured at the time by `migrate_federated_ids`.
    """
    if source not in ("ldap", "saml", "oidc"):
        raise UserError(f"Invalid external source: {source!r}")
    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    clean_ext_id = _strip_ctrl(external_id)
    clean_role = _strip_ctrl(role).strip()
    if clean_role and _is_admin_role(clean_role):
        raise UserError("SSO JIT cannot provision administrator accounts")
    clean_display = _strip_ctrl(display_name)
    clean_email = _strip_ctrl(email)
    if source in _FEDERATED_SOURCES:
        migrate_federated_ids()

    def _match_ext(u_list: list[dict]) -> dict | None:
        if clean_ext_id:
            return next(
                (u for u in u_list if u["source"] == source and u["external_id"] == clean_ext_id),
                None,
            )
        return next(
            (
                u
                for u in u_list
                if u["source"] == source and not u["external_id"] and u["username"].lower() == clean_user.lower()
            ),
            None,
        )

    now = _now_iso()
    etc_path = _users_path()
    ext_path = _ext_users_path()

    etc_users = _read_users_file(etc_path)
    etc_target = _match_ext(etc_users)
    if etc_target is not None:
        if not etc_target["active"]:
            raise AuthError("Account is disabled")
        try:
            with _locked_file(etc_path):
                etc_users = _parse_users_xml(_read_nofollow(etc_path))
                etc_target = _match_ext(etc_users)
                if etc_target is None:
                    raise UserError("External user disappeared during update")
                if not etc_target["active"]:
                    raise AuthError("Account is disabled")
                ext_users = _read_users_file(ext_path)
                if clean_user.lower() != etc_target["username"].lower() and (
                    any(u["id"] != etc_target["id"] and u["username"].lower() == clean_user.lower() for u in etc_users)
                    or any(u["username"].lower() == clean_user.lower() for u in ext_users)
                ):
                    raise UserError("Username already belongs to a different account")
                etc_target["username"] = clean_user
                etc_target["role"] = _jit_role_kept_if_admin(etc_target, clean_role or etc_target["role"])
                if clean_display:
                    etc_target["display_name"] = clean_display
                if clean_email:
                    etc_target["email"] = clean_email
                etc_target["updated_at"] = now
                etc_target["last_login_at"] = now
                _write_atomic(etc_path, _render_users_xml(etc_users), 0o640)
        except OSError as exc:
            if _is_rofs_error(exc):
                return _public_user(etc_target)
            raise
        return _public_user(etc_target)

    with _locked_file(ext_path):
        ext_users = _parse_users_xml(_read_nofollow(ext_path))
        etc_users = _read_users_file(etc_path)
        target = _match_ext(ext_users)
        if target is not None:
            if not target["active"]:
                raise AuthError("Account is disabled")
            new_role = _jit_role_kept_if_admin(target, clean_role or target["role"])
            if new_role != target["role"] and _is_admin_role(new_role):
                raise UserError("SSO JIT cannot provision administrator accounts")
            if clean_user.lower() != target["username"].lower() and (
                any(u["id"] != target["id"] and u["username"].lower() == clean_user.lower() for u in ext_users)
                or any(u["username"].lower() == clean_user.lower() for u in etc_users)
            ):
                raise UserError("Username already belongs to a different account")
            target["username"] = clean_user
            target["role"] = new_role
            if clean_display:
                target["display_name"] = clean_display
            if clean_email:
                target["email"] = clean_email
            target["updated_at"] = now
            target["last_login_at"] = now
        else:
            new_role = clean_role or "viewer"
            if _is_admin_role(new_role):
                raise UserError("SSO JIT cannot provision administrator accounts")
            if any(u["username"].lower() == clean_user.lower() for u in ext_users) or any(
                u["username"].lower() == clean_user.lower() for u in etc_users
            ):
                raise UserError("Username already belongs to a different account")
            target = {
                "id": f"usr_{secrets.token_hex(8)}",
                "username": clean_user,
                "role": new_role,
                "display_name": clean_display,
                "email": clean_email,
                "source": source,
                "external_id": clean_ext_id,
                "active": True,
                "must_change_password": False,
                "password_hash": "",
                "password_changed_at": "",
                "mfa_enabled": False,
                "mfa_secret_enc": "",
                "mfa_recovery_hashes": "",
                "mfa_last_step": 0,
                "created_at": now,
                "updated_at": now,
                "last_login_at": now,
                "fails": [],
                "password_history": [],
            }
            ext_users.append(target)

        _write_atomic(ext_path, _render_users_xml(ext_users), 0o640)
        return _public_user(target)


def get_user_internal(user_id: str) -> dict | None:
    """Return a user dict including MFA fields (for internal MFA module use only)."""
    for u in _load_merged_users():
        if u["id"] == user_id:
            out = copy.deepcopy(u)
            out.pop("password_hash", None)
            out.pop("fails", None)
            out.pop("password_history", None)
            return out
    return None


def set_user_mfa(
    user_id: str,
    enabled: bool,
    secret_enc: str,
    recovery_hashes: str | list[str] | tuple[str, ...],
    last_step: int = 0,
) -> dict:
    """Update a user's MFA enrollment state in `mfa_state.xml` and return the public user dict."""
    if isinstance(recovery_hashes, (list, tuple, set)):
        rec_str = ",".join(_strip_ctrl(str(h)) for h in recovery_hashes if str(h))
    else:
        rec_str = _strip_ctrl(str(recovery_hashes or ""))
    target = next((copy.deepcopy(u) for u in _load_merged_users() if u["id"] == user_id), None)
    if target is None:
        raise UserError(f"User {user_id!r} not found")

    mfa_path = _mfa_state_path()
    with _locked_file(mfa_path):
        state = _parse_mfa_state_xml(_read_nofollow(mfa_path))
        state[user_id] = {
            "mfa_enabled": bool(enabled),
            "mfa_secret_enc": _strip_ctrl(secret_enc),
            "mfa_recovery_hashes": rec_str,
            "mfa_last_step": int(last_step),
        }
        _write_atomic(mfa_path, _render_mfa_state_xml(state), 0o640)

    target["mfa_enabled"] = bool(enabled)
    target["mfa_secret_enc"] = _strip_ctrl(secret_enc)
    target["mfa_recovery_hashes"] = rec_str
    target["mfa_last_step"] = int(last_step)
    pub = _public_user(target)

    from . import sessions

    try:
        sessions.sync_user_sessions(user_id, mfa_enrolled=bool(enabled))
    except OSError:
        pass
    return pub


def update_user_mfa_atomic(
    user_id: str,
    fn: Callable[[dict], tuple[bool, dict | None]],
) -> bool:
    """Atomically read `user_id`, invoke `fn(user_dict)`, and persist MFA updates under lock."""
    user_view = get_user_internal(user_id)
    if user_view is None:
        return False
    mfa_path = _mfa_state_path()
    with _locked_file(mfa_path):
        state = _parse_mfa_state_xml(_read_nofollow(mfa_path))
        entry = dict(state.get(user_id, {}))
        for k in ("mfa_enabled", "mfa_secret_enc", "mfa_recovery_hashes", "mfa_last_step"):
            if k in entry:
                user_view[k] = entry[k]
        ok, updates = fn(user_view)
        if not ok:
            return False
        if updates:
            merged_entry = {
                "mfa_enabled": bool(user_view.get("mfa_enabled", False)),
                "mfa_secret_enc": _strip_ctrl(str(user_view.get("mfa_secret_enc") or "")),
                "mfa_recovery_hashes": _strip_ctrl(str(user_view.get("mfa_recovery_hashes") or "")),
                "mfa_last_step": int(user_view.get("mfa_last_step", 0) or 0),
            }
            if "mfa_last_step" in updates:
                merged_entry["mfa_last_step"] = int(updates["mfa_last_step"])
            if "mfa_recovery_hashes" in updates:
                rec = updates["mfa_recovery_hashes"]
                if isinstance(rec, (list, tuple, set)):
                    merged_entry["mfa_recovery_hashes"] = ",".join(_strip_ctrl(str(h)) for h in rec if str(h))
                else:
                    merged_entry["mfa_recovery_hashes"] = _strip_ctrl(str(rec or ""))
            state[user_id] = merged_entry
            _write_atomic(mfa_path, _render_mfa_state_xml(state), 0o640)
        return True


def verify_local_password(user_id: str, password: str) -> bool:
    """Verify `password` against `user_id`'s stored local scrypt hash without altering lockout state."""
    if not isinstance(password, str) or not password:
        return False
    path = _users_path()
    with _locked_file(path, readonly=True):
        users = _parse_users_xml(_read_nofollow(path))
    target = next((u for u in users if u["id"] == user_id), None)
    if target is None or not target["active"] or target["source"] != "local" or not target["password_hash"]:
        return False
    return _verify_password(password, target["password_hash"])


def is_password_expired(user: dict, max_age_days: int) -> bool:
    """Return True if a local user's password age meets or exceeds `max_age_days`."""
    if max_age_days <= 0 or user.get("source", "local") != "local":
        return False
    stamp = str(user.get("password_changed_at") or user.get("created_at") or "").strip()
    if not stamp:
        return False
    try:
        changed_dt = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if changed_dt.tzinfo is None:
        changed_dt = changed_dt.replace(tzinfo=dt.timezone.utc)
    age_s = (dt.datetime.now(dt.timezone.utc) - changed_dt).total_seconds()
    return age_s >= max_age_days * 86400


def _parse_secrets_xml(raw: bytes) -> dict[str, str]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise UserError(f"Malformed secrets XML: {exc}") from exc
    if root.tag != "enterprise-secrets":
        raise UserError("Invalid secrets root element")
    out: dict[str, str] = {}
    for el in root.findall("secret"):
        key = el.attrib.get("key", "")
        if key in SECRET_KEYS:
            out[key] = el.text or ""
    return out


def _render_secrets_xml(data: dict[str, str]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-secrets version="1">']
    for key in sorted(data):
        lines.append(f"  <secret key={quoteattr(key)}>{escape(data[key])}</secret>")
    lines.append("</enterprise-secrets>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def get_secret(key: str) -> str | None:
    """Return a decrypted enterprise secret by key, or None."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    path = _secrets_path()
    with _locked_file(path, readonly=True):
        data = _parse_secrets_xml(_read_nofollow(path))
    raw = data.get(key)
    if raw is None:
        return None
    return secrets_store.decrypt_secret(key, raw)


def set_secret(key: str, value: str) -> None:
    """Encrypt and store or overwrite an enterprise secret."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    encrypted = secrets_store.encrypt_secret(key, str(value))
    path = _secrets_path()
    with _locked_file(path):
        data = _parse_secrets_xml(_read_nofollow(path))
        data[key] = encrypted
        _write_atomic(path, _render_secrets_xml(data), 0o640)


def rotate_secrets_master_key() -> int:
    """Rotate the enterprise master KEK and re-encrypt all stored secrets and user MFA secrets."""
    users_path = _users_path()
    ext_path = _ext_users_path()
    mfa_path = _mfa_state_path()
    secrets_path = _secrets_path()
    with _locked_file(users_path):
        all_users = _parse_users_xml(_read_nofollow(users_path))
        mfa_plaintexts: dict[str, str] = {}
        for u in all_users:
            enc = u.get("mfa_secret_enc") or ""
            if enc:
                mfa_plaintexts[u["id"]] = secrets_store.decrypt_secret(f"mfa:{u['id']}", enc)

        with _locked_file(ext_path):
            ext_users = _parse_users_xml(_read_nofollow(ext_path))
            ext_mfa_plaintexts: dict[str, str] = {}
            for u in ext_users:
                enc = u.get("mfa_secret_enc") or ""
                if enc:
                    ext_mfa_plaintexts[u["id"]] = secrets_store.decrypt_secret(f"mfa:{u['id']}", enc)

            with _locked_file(mfa_path):
                mfa_state = _parse_mfa_state_xml(_read_nofollow(mfa_path))
                state_mfa_plaintexts: dict[str, str] = {}
                for uid, entry in mfa_state.items():
                    enc = entry.get("mfa_secret_enc") or ""
                    if enc:
                        state_mfa_plaintexts[uid] = secrets_store.decrypt_secret(f"mfa:{uid}", enc)

                with _locked_file(secrets_path):
                    data = _parse_secrets_xml(_read_nofollow(secrets_path))
                    secret_plaintexts = {k: secrets_store.decrypt_secret(k, v) for k, v in data.items()}

                    new_kek, new_path = secrets_store.prepare_new_kek()

                    rotated = {
                        k: secrets_store.encrypt_secret(k, pt, kek=new_kek)
                        for k, pt in secret_plaintexts.items()
                    }
                    if rotated:
                        _write_atomic(secrets_path, _render_secrets_xml(rotated), 0o640)

                    if mfa_plaintexts:
                        for u in all_users:
                            if u["id"] in mfa_plaintexts:
                                u["mfa_secret_enc"] = secrets_store.encrypt_secret(
                                    f"mfa:{u['id']}", mfa_plaintexts[u["id"]], kek=new_kek
                                )
                        _write_atomic(users_path, _render_users_xml(all_users), 0o640)

                    if ext_mfa_plaintexts:
                        for u in ext_users:
                            if u["id"] in ext_mfa_plaintexts:
                                u["mfa_secret_enc"] = secrets_store.encrypt_secret(
                                    f"mfa:{u['id']}", ext_mfa_plaintexts[u["id"]], kek=new_kek
                                )
                        _write_atomic(ext_path, _render_users_xml(ext_users), 0o640)

                    if state_mfa_plaintexts:
                        for uid, pt in state_mfa_plaintexts.items():
                            mfa_state[uid]["mfa_secret_enc"] = secrets_store.encrypt_secret(
                                f"mfa:{uid}", pt, kek=new_kek
                            )
                        _write_atomic(mfa_path, _render_mfa_state_xml(mfa_state), 0o640)

                    secrets_store.commit_new_kek(new_path)

                return len(rotated) + len(mfa_plaintexts) + len(ext_mfa_plaintexts) + len(state_mfa_plaintexts)


def delete_secret(key: str) -> None:
    """Delete an enterprise secret if present."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    path = _secrets_path()
    with _locked_file(path):
        data = _parse_secrets_xml(_read_nofollow(path))
        if key in data:
            del data[key]
            _write_atomic(path, _render_secrets_xml(data), 0o640)
