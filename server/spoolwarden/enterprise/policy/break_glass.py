"""Legacy file cleanup and setup-code bootstrap policy."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ... import config
from .schema_table import DEFAULTS

# Policy saves still guard against persisting a legacy overlay.
BREAK_GLASS_OVERLAY_KEYS = ("multiuser_login", "rbac")

# The setup code is for bootstrap only. A legacy root switch cannot replace administrator sign-in.
SETUP_CODE_FALLBACK_AFTER_ADMIN = False


def _apply_break_glass_toggles(toggles: dict[str, bool]) -> dict[str, bool]:
    from ..store import break_glass

    return break_glass.overlay_toggles(dict(toggles))


def _outage_toggles() -> dict[str, bool]:
    """Use the last known network policy for mTLS. Legacy files cannot override sign-in."""
    from ..store import network_lkg

    base = dict(DEFAULTS["toggles"])
    base["mtls_enabled"] = bool(network_lkg.fallback()["mtls_enabled"])
    return _apply_break_glass_toggles(base)


def _setup_code_fallback_path() -> Path:
    """The location of the legacy switch, retained for local inspection and cleanup."""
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
    """Allow the setup code only for bootstrap when policy permits it and no active built-in admin exists."""
    from . import store as _store

    tg = _store.get_toggles() if toggles is None else toggles
    if not bool(tg.get("setup_code_fallback", DEFAULTS["toggles"]["setup_code_fallback"])):
        return False
    if not _active_admin_exists(user_list, admins_local_only=bool(tg.get("admins_local_only", False))):
        return True
    return SETUP_CODE_FALLBACK_AFTER_ADMIN
