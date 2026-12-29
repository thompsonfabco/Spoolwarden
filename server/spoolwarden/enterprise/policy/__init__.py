"""Enterprise policy storage and validation backed by PostgreSQL (`policy.document`, `policy.source_setting`,
`policy.group_rule`, `policy.device_role`)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import break_glass as _break_glass
from . import evaluator as _evaluator
from . import schema_table as _schema_table
from . import store as _store
from .break_glass import (
    BREAK_GLASS_OVERLAY_KEYS,
    SETUP_CODE_FALLBACK_AFTER_ADMIN,
)
from .schema_table import (
    AUDIT_KEEP_CAP_DAYS,
    AUDIT_KEEP_FLOOR_DAYS,
    AUDIT_KEEP_RAISED_NOTICE,
    DEFAULT_LDAP_SYNC_INTERVAL_S,
    DEFAULTS,
    DEVICE_ROLE_KEYS,
    LAST_ADMIN_POLICY_REFUSAL,
    MAX_STEP_UP_FUNCTIONS,
    NO_ADMIN_DEVICE_ROLE_KEYS,
    PHISHING_RESISTANT_TOGGLES,
    POLICY_KEYS,
    ROOT_OP_MAX_AGE_LIMIT_S,
    SIEM_RETENTION_DEFAULT_DAYS,
    TOGGLE_KEYS,
    PolicyError,
    PolicyFieldSpec,
    effective_audit_keep_days,
)


def _is_root() -> bool:
    return _store._is_root()


def _read_nofollow(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    return _store._read_nofollow(path, max_bytes=max_bytes)


def _write_atomic(dest: Path, data: bytes, mode: int = 0o600) -> None:
    _store._write_atomic(dest, data, mode=mode)


def _normalize_policy(data: dict | None) -> dict:
    return _schema_table._normalize_policy(data)


def _parse_xml(raw: bytes | str) -> dict:
    return _schema_table._parse_xml(raw)


def _render_xml(pol: dict) -> bytes:
    return _schema_table._render_xml(pol)


def _extract_pg_rows(pol: dict) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    return _schema_table._extract_pg_rows(pol)


def _parse_bool(val: object, default: bool) -> bool:
    return _schema_table._parse_bool(val, default)


def _parse_int(val: object, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    return _schema_table._parse_int(val, default, minimum=minimum, maximum=maximum)


def network_policy(*, tx: Any = None) -> dict:
    return _store.network_policy(tx=tx)


def network_generation() -> int:
    return _store.network_generation()


def remember_network_policy(pol: dict) -> None:
    _store.remember_network_policy(pol)


def public_policy(*, read: Any = None, apply_break_glass: bool = True) -> Any:
    return _store.public_policy(read=read, apply_break_glass=apply_break_glass)


def load_policy(*, tx: Any = None, apply_break_glass: bool = True, allow_empty: bool = False) -> dict:
    return _store.load_policy(tx=tx, apply_break_glass=apply_break_glass, allow_empty=allow_empty)


def policy_history(*, limit: int = 50, tx: Any = None) -> list[Any]:
    return _store.policy_history(limit=limit, tx=tx)


def save_policy(
    data: dict,
    *,
    actor_type: str = "cli",
    actor_id: str = "",
    actor_name: str = "",
    reason: str = "policy_update",
    tx: Any = None,
) -> dict:
    return _store.save_policy(
        data,
        actor_type=actor_type,
        actor_id=actor_id,
        actor_name=actor_name,
        reason=reason,
        tx=tx,
    )


def get_toggles(*, tx: Any = None, read: Any = None, apply_break_glass: bool = True) -> dict[str, bool]:
    return _store.get_toggles(tx=tx, read=read, apply_break_glass=apply_break_glass)


def root_op_window_problem(new_policy: Any) -> str | None:
    return _evaluator.root_op_window_problem(new_policy)


def phishing_resistant_toggle_problem(new_policy: Any) -> str | None:
    return _evaluator.phishing_resistant_toggle_problem(new_policy)


def device_role_problem(devices: dict, *, tx: Any = None) -> str | None:
    return _evaluator.device_role_problem(devices, tx=tx)


def builtin_admin_exists(users: list[dict], *, admins_local_only: bool) -> bool:
    return _evaluator.builtin_admin_exists(users, admins_local_only=admins_local_only)


def admin_login_path_exists(toggles: dict, users: list[dict], *, tx: Any = None) -> bool:
    return _evaluator.admin_login_path_exists(toggles, users, tx=tx)


def takes_admin_sign_in_to_zero(
    toggles_before: dict, users_before: list[dict], toggles_after: dict, users_after: list[dict]
) -> bool:
    return _evaluator.takes_admin_sign_in_to_zero(toggles_before, users_before, toggles_after, users_after)


def leaves_no_admin_who_signs_in(toggles: dict, users: list[dict], user_id: str) -> bool:
    return _evaluator.leaves_no_admin_who_signs_in(toggles, users, user_id)


def policy_takes_admin_sign_in_to_zero(current_toggles: dict, new_policy: dict, users: list[dict]) -> bool:
    return _evaluator.policy_takes_admin_sign_in_to_zero(current_toggles, new_policy, users)


def admin_login_lost(toggles: dict, users: list[dict], *, tx: Any = None) -> bool:
    return _evaluator.admin_login_lost(toggles, users, tx=tx)


def admin_sign_in_lost(toggles: dict, users: list[dict]) -> bool:
    return _evaluator.admin_sign_in_lost(toggles, users)


def check_admins_local_only_user(
    source: str,
    role_id: str,
    username: str = "",
    *,
    pol: dict | None = None,
    tx: Any = None,
) -> None:
    _evaluator.check_admins_local_only_user(source, role_id, username, pol=pol, tx=tx)


def check_admins_local_only_role(
    role_id: str,
    new_perms: dict[str, int],
    *,
    pol: dict | None = None,
    active_users: list[dict] | None = None,
    tx: Any = None,
) -> None:
    _evaluator.check_admins_local_only_role(role_id, new_perms, pol=pol, active_users=active_users, tx=tx)


def validate_policy_change(
    new_policy: dict, active_users: list[dict], *, tx: Any = None, current_toggles: dict | None = None
) -> None:
    _evaluator.validate_policy_change(new_policy, active_users, tx=tx, current_toggles=current_toggles)


def setup_code_fallback_break_glass() -> bool | None:
    return _break_glass.setup_code_fallback_break_glass()


def set_setup_code_fallback_break_glass(on: bool) -> None:
    _break_glass.set_setup_code_fallback_break_glass(on)


def setup_code_fallback_effective(toggles: dict | None = None, user_list: list[dict] | None = None) -> bool:
    return _break_glass.setup_code_fallback_effective(toggles=toggles, user_list=user_list)
