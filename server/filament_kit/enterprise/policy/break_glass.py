"""Break-glass toggle overlay and setup-code fallback state (I4 / F-006)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ... import config
from .schema_table import DEFAULTS

# The toggles break-glass overlays off (store/break_glass.overlay_toggles): a policy save never stores them off from
# on while it is active.
BREAK_GLASS_OVERLAY_KEYS = ("multiuser_login", "rbac")

# I4 (F-006): once an active administrator account exists, the setup code stops being an administrator
# credential under multi-user login; only `sudo spoolwarden enterprise setup-code-fallback on` at the Hub turns it
# back on (break-glass). This switch file stays a root-owned file outside PG (§13.2) so a compromised kit service
# cannot re-enable setup-code fallback on its own.
SETUP_CODE_FALLBACK_AFTER_ADMIN = False


def _apply_break_glass_toggles(toggles: dict[str, bool]) -> dict[str, bool]:
    from ..store import break_glass

    return break_glass.overlay_toggles(dict(toggles))


def _outage_toggles() -> dict[str, bool]:
    """The toggles while the store is unavailable under break-glass: the defaults with login and RBAC overlaid off,
    and `mtls_enabled` from the last known network policy (store/network_lkg.py), never the default's off."""
    from ..store import network_lkg

    base = dict(DEFAULTS["toggles"])
    base["mtls_enabled"] = bool(network_lkg.fallback()["mtls_enabled"])
    return _apply_break_glass_toggles(base)


def _setup_code_fallback_path() -> Path:
    """The break-glass switch: written by root only (the command line), read by the kit server and the helper."""
    return config.paths().etc / "enterprise" / "setup_code_fallback"


def setup_code_fallback_break_glass() -> bool | None:
    """True / False as the root command line last set it, None when it never did (the default applies)."""
    from . import store as _store

    try:
        raw = _store._read_nofollow(_setup_code_fallback_path(), max_bytes=64)
    except OSError:
        return None
    text = raw.decode("ascii", "replace").strip().lower()
    return True if text == "on" else False if text == "off" else None


def set_setup_code_fallback_break_glass(on: bool) -> None:
    """Root command line only: the directory is root's, so the kit server cannot write this file."""
    from . import store as _store

    _store._write_atomic(_setup_code_fallback_path(), b"on\n" if on else b"off\n", 0o640)


def _active_admin_exists(user_list: list[dict] | None = None, *, admins_local_only: bool = False) -> bool:
    from .evaluator import builtin_admin_exists
    from . import store as _store

    if user_list is None:
        try:
            return bool(_store.public_policy().active_admin_exists)
        except Exception:  # noqa: BLE001 - fail closed: as if an administrator existed
            return True
    return builtin_admin_exists(user_list, admins_local_only=admins_local_only)


def setup_code_fallback_effective(toggles: dict | None = None, user_list: list[dict] | None = None) -> bool:
    """May the setup code stand in for an enterprise login (multi-user login)? The policy toggle can only turn it off;
    while an active built-in administrator exists (via `ctx.public_policy()` pre-sign-in or `user_list`) it is on only when the
    root command line switched it on (I4)."""
    from . import store as _store

    tg = _store.get_toggles() if toggles is None else toggles
    if not bool(tg.get("setup_code_fallback", DEFAULTS["toggles"]["setup_code_fallback"])):
        return False
    if not _active_admin_exists(user_list, admins_local_only=bool(tg.get("admins_local_only", False))):
        return True
    glass = setup_code_fallback_break_glass()
    return SETUP_CODE_FALLBACK_AFTER_ADMIN if glass is None else glass
