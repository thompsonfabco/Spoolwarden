"""Role-based access control (built-in, device, and custom roles backed by PostgreSQL `policy.role`)."""
from __future__ import annotations

import copy
import os
import re
from typing import Any

from ..plugins.print_management import permissions as production_permissions


class RoleError(ValueError):
    """Raised on invalid role definitions or operations."""


NA, RO, RW = 0, 1, 2
LEVEL_NAMES: dict[int, str] = {0: "NA", 1: "RO", 2: "RW"}
NAME_LEVELS: dict[str, int] = {"NA": 0, "RO": 1, "RW": 2}

# Canonical function groups presented to the role editor.
SECTIONS: dict[str, tuple[str, ...]] = {
    "production": tuple(production_permissions.BUILTIN_LEVELS),
    "spools": ("spools.inventory", "spools.storage", "spools.import_export", "spools.labels"),
    "printers": ("printers.manage", "printers.slots", "printers.control", "printers.camera"),
    "presets": ("presets.manage", "presets.sync"),
    "analytics": ("analytics.view", "analytics.undo"),
    "recent": ("recent.intake", "recent.corrections"),
    "devices": ("devices.paired", "devices.stations", "devices.readers", "devices.flash", "devices.alerts"),
    "system": ("system.features", "system.settings", "system.backups", "system.updates", "system.logs"),
    "enterprise": (
        "enterprise.toggles",
        "enterprise.users",
        "enterprise.roles",
        "enterprise.sso",
        "enterprise.certs",
        "enterprise.audit",
    ),
}

ALL_FUNCTIONS: frozenset[str] = frozenset(fn for fns in SECTIONS.values() for fn in fns)
_FN_TO_SECTION: dict[str, str] = {fn: sec for sec, fns in SECTIONS.items() for fn in fns}
_ROLE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

BUILTIN_ROLES: dict[str, dict] = {
    "administrator": {
        "id": "administrator",
        "name": "Administrator",
        "builtin": True,
        "sections": {sec: RW for sec in SECTIONS},
        "functions": {},
    },
    "operator": {
        "id": "operator",
        "name": "Operator",
        "builtin": True,
        "sections": {
            "spools": RW,
            "printers": RW,
            "presets": RW,
            "analytics": RW,
            "recent": RW,
            "devices": RO,
            "system": RO,
            "enterprise": NA,
        },
        "functions": {},
    },
    "viewer": {
        "id": "viewer",
        "name": "Viewer",
        "builtin": True,
        "sections": {
            "spools": RO,
            "printers": RO,
            "presets": RO,
            "analytics": RO,
            "recent": RO,
            "devices": RO,
            "system": NA,
            "enterprise": NA,
        },
        "functions": {"devices.alerts": NA},    # the alert settings were under system.settings, NA here
    },
    "sync": {
        "id": "sync",
        "name": "Sync",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {
            "spools.inventory": RO,
            "presets.sync": RW,
        },
    },
}

# The roles a paired device's token is checked with (`ctx.begin_device(kind)`), chosen per kind of device in the
# policy's `devices` section. None of these is ever administrator-class (enforced by DB trigger & policy check).
DEVICE_ROLES: dict[str, dict] = {
    "device": {
        "id": "device",
        "name": "Paired phone or PC",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {
            "spools.inventory": RW, "spools.storage": RO, "spools.import_export": RO, "spools.labels": RO,
            "printers.manage": RW, "printers.slots": RW, "printers.control": RW, "printers.camera": RO,
            "presets.manage": RW, "presets.sync": RW, "analytics.view": RO, "analytics.undo": RW,
            "recent.intake": RW, "recent.corrections": RW,
            "devices.stations": RW, "devices.alerts": RW,
        },
    },
    "device-web": {
        "id": "device-web",
        "name": "Web unit",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {
            "spools.inventory": RW, "spools.storage": RO, "spools.import_export": RO, "spools.labels": RO,
            "printers.manage": RW, "printers.slots": RW, "printers.control": RW, "printers.camera": RO,
            "presets.manage": RW, "analytics.view": RO, "analytics.undo": RW,
            "recent.intake": RW, "recent.corrections": RO,
            "devices.readers": RW, "devices.stations": RO, "devices.alerts": RW,
        },
    },
    "device-intake": {
        "id": "device-intake",
        "name": "Phone web app",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {
            "spools.inventory": RW, "spools.storage": RO, "spools.import_export": RO, "spools.labels": RO,
            "printers.manage": RW, "printers.slots": RW, "printers.control": RW, "printers.camera": RO,
            "presets.manage": RW, "analytics.view": RO, "analytics.undo": RW,
            "recent.intake": RW, "recent.corrections": RO,
            "devices.readers": RW, "devices.stations": RW, "devices.alerts": RW,
        },
    },
    "device-reader": {
        "id": "device-reader",
        "name": "Printer Station reader",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {"printers.manage": RO, "printers.slots": RW},
    },
    "device-station": {
        "id": "device-station",
        "name": "Weigh Station",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {"devices.stations": RW},
    },
    "device-cli": {
        "id": "device-cli",
        "name": "Command line",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {
            "printers.manage": RW, "printers.slots": RW, "spools.inventory": RW,
            "analytics.view": RO, "devices.stations": RW,
        },
    },
    "device-ha": {
        "id": "device-ha",
        "name": "Home Assistant",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {
            "spools.inventory": RO, "spools.storage": RO, "printers.manage": RO, "printers.camera": RO,
            "printers.slots": RW, "printers.control": RW, "analytics.view": RO, "devices.stations": RO,
            "devices.alerts": RO,
        },
    },
}


def _install_production_defaults():
    for role in (*BUILTIN_ROLES.values(), *DEVICE_ROLES.values()):
        role["sections"]["production"] = NA
        for action, (operator, viewer) in production_permissions.BUILTIN_LEVELS.items():
            role["functions"][action] = {"administrator": RW, "operator": operator, "viewer": viewer}.get(role["id"], NA)


_install_production_defaults()


# Presentation only. Shared rights appear as soon as one supported use is configured.
_PROFILE_ACTIONS = {
    "core": ("fleet.view", "jobs.view", "jobs.manage_all", "artifacts.download", "events.view",
             "gateway.status", "gateway.manage"),
    "manual_execution": ("fleet.ready", "circuits.manage", "jobs.submit", "jobs.approve", "jobs.manage",
                         "submissions.reconcile", "assignment.manage", "execution.stage", "execution.start",
                         "execution.pause_cancel", "execution.reconcile", "reservations.view", "reservations.resolve",
                         "maintenance.manage", "quality.record"),
    "assignment": ("rules.view", "rules.publish", "rules.simulate"),
    "analytics": ("analytics.view", "analytics.export"),
    "companion_submission": ("gateway.submit",),
    "native_slicer": ("gateway.submit", "gateway.control", "gateway.camera"),
    "auto_start": ("automation.arm", "automation.disarm", "fleet.configure"),
    "metering": ("meters.view", "meters.manage"),
}


def visible_production_actions() -> set[str]:
    """Use local profile approval, independent of live store health or temporary drain."""
    from .. import config, moved_store
    from ..plugins.print_management import service

    try:
        cfg = config.load()
        if not service.capability_configured("core", cfg):
            return set()
        capabilities = service._effective_capabilities(cfg)
    except moved_store.Unreachable:    # an OSError, but a database outage is never "no rights"
        raise
    except (OSError, ValueError, TypeError, AttributeError):
        return set()
    return {"production." + action for cap in capabilities for action in _PROFILE_ACTIONS.get(cap, ())}


def advertised_permissions(keys) -> list[str]:
    """Filter display names only. Authorization always uses the original grants."""
    visible = visible_production_actions()
    return [key for key in keys if not key.startswith("production.") or key in visible]


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _coerce_level(val: object) -> int:
    if isinstance(val, int) and not isinstance(val, bool) and val in LEVEL_NAMES:
        return val
    if isinstance(val, str):
        up = val.strip().upper()
        if up in NAME_LEVELS:
            return NAME_LEVELS[up]
        if up.isdigit() and int(up) in LEVEL_NAMES:
            return int(up)
    raise RoleError(f"Invalid permission level: {val!r}")


def _normalize_sections(sections: dict | None) -> dict[str, int]:
    out = {sec: NA for sec in SECTIONS}
    if not sections:
        return out
    for sec, lvl in sections.items():
        if sec not in SECTIONS:
            raise RoleError(f"Unknown section: {sec!r}")
        out[sec] = _coerce_level(lvl)
    return out


def _normalize_functions(functions: dict | None) -> dict[str, int]:
    out = dict.fromkeys(production_permissions.BUILTIN_LEVELS, NA)
    if not functions:
        return out
    for fn, lvl in functions.items():
        if fn not in ALL_FUNCTIONS:
            raise RoleError(f"Unknown function key: {fn!r}")
        out[fn] = _coerce_level(lvl)
    return out


def _record_to_dict(rec: Any) -> dict:
    sections = {sec: int(rec.sections.get(sec, NA)) for sec in SECTIONS}
    functions = {fn: int(lvl) for fn, lvl in (rec.functions or {}).items() if fn in ALL_FUNCTIONS}
    return {
        "id": rec.id,
        "name": rec.name,
        "builtin": bool(rec.builtin),
        "device": bool(rec.device),
        "admin_class": bool(rec.admin_class),
        "sections": sections,
        "functions": functions,
    }


def _open_read_tx():
    from . import store

    if _is_root():
        return store.get("helper").read.helper()
    return store.get("service").read.task("status")


def list_roles(*, include_device: bool = False, tx: Any = None) -> list[dict]:
    """Return all built-in roles followed by custom roles from PostgreSQL (`policy.role`)."""
    from .store.repos import roles as roles_repo

    if tx is not None:
        rows = roles_repo.list_roles(tx)
    else:
        with _open_read_tx() as rtx:
            rows = roles_repo.list_roles(rtx)

    by_id = {r.id: _record_to_dict(r) for r in rows}
    out = [copy.deepcopy(by_id.get(rid, BUILTIN_ROLES[rid])) for rid in BUILTIN_ROLES]
    if include_device:
        out.extend(copy.deepcopy(by_id.get(rid, DEVICE_ROLES[rid])) for rid in DEVICE_ROLES)
    for rid in sorted(by_id):
        if rid in BUILTIN_ROLES or rid in DEVICE_ROLES or by_id[rid].get("device"):
            continue
        out.append(copy.deepcopy(by_id[rid]))
    return out


def get_role(role_id: str, *, tx: Any = None) -> dict | None:
    """Return a role dict by id, or None if not found."""
    if role_id in BUILTIN_ROLES:
        return copy.deepcopy(BUILTIN_ROLES[role_id])
    if role_id in DEVICE_ROLES:
        return copy.deepcopy(DEVICE_ROLES[role_id])
    if not role_id:
        return None
    from .store.repos import roles as roles_repo

    if tx is not None:
        rec = roles_repo.get_role(tx, role_id)
    else:
        with _open_read_tx() as rtx:
            rec = roles_repo.get_role(rtx, role_id)
    return _record_to_dict(rec) if rec is not None else None


def _role_perms(role: dict) -> dict[str, int]:
    return permission_levels(role.get("sections", {}), role.get("functions", {}))


def permission_levels(sections, functions):
    """Production actions always need an explicit level. Legacy sections retain their defaults."""
    return {fn: int(functions.get(fn, NA if sec == "production" else sections.get(sec, NA)))
            for sec, actions in SECTIONS.items() for fn in actions}


def _refuse_admin_device_role(role_id: str, role: dict, *, tx: Any = None) -> None:
    """D-03 / F-109: a role assigned to any device kind (`policy.NO_ADMIN_DEVICE_ROLE_KEYS`, all 7 kinds) cannot be
    administrator-class. An unreadable policy fails closed."""
    if not is_admin_permissions(_role_perms(role)):
        return
    from . import policy

    try:
        devices = policy.load_policy(tx=tx).get("devices") or {}
    except Exception as exc:  # noqa: BLE001 - fail closed
        raise RoleError(f"the enterprise policy could not be read to check device roles: {exc}") from exc
    for key in policy.NO_ADMIN_DEVICE_ROLE_KEYS:
        if str(devices.get(key) or "").strip().lower() == role_id:
            raise RoleError(f"Role {role_id!r} is devices.{key}: it cannot be administrator-class")


def create_role(
    role_id: str,
    name: str,
    sections: dict | None = None,
    functions: dict | None = None,
    *,
    tx: Any = None,
) -> dict:
    """Create and persist a new custom role in PostgreSQL (`policy.role`)."""
    from . import store
    from .store.errors import ConstraintViolation
    from .store.repos import roles as roles_repo

    rid = (role_id or "").strip().lower()
    if not _ROLE_ID_RE.match(rid):
        raise RoleError("Invalid role_id: must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    if rid in BUILTIN_ROLES or rid in DEVICE_ROLES:
        raise RoleError(f"Cannot create role with built-in id {rid!r}")
    clean_name = "".join(ch for ch in str(name or "") if ord(ch) >= 0x20).strip() or rid
    norm_sec = _normalize_sections(sections)
    norm_fn = _normalize_functions(functions)
    candidate = {"id": rid, "name": clean_name, "builtin": False, "sections": norm_sec, "functions": norm_fn}

    def _run(wtx: Any) -> dict:
        if roles_repo.get_role(wtx, rid) is not None:
            raise RoleError(f"Role {rid!r} already exists")
        _refuse_admin_device_role(rid, candidate, tx=wtx)
        try:
            rec = roles_repo.create_role(wtx, role_id=rid, name=clean_name, sections=norm_sec, functions=norm_fn)
        except ConstraintViolation as exc:
            raise RoleError(str(exc)) from exc
        return _record_to_dict(rec)

    if tx is not None:
        return _run(tx)
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def update_role(
    role_id: str,
    name: str | None = None,
    sections: dict | None = None,
    functions: dict | None = None,
    *,
    tx: Any = None,
) -> dict:
    """Update an existing custom role in PostgreSQL (`policy.role`)."""
    from . import policy, store
    from .store.errors import ConstraintViolation
    from .store.repos import roles as roles_repo

    if role_id in BUILTIN_ROLES or role_id in DEVICE_ROLES:
        raise RoleError(f"Cannot modify built-in role {role_id!r}")

    def _run(wtx: Any) -> dict:
        existing = roles_repo.get_role(wtx, role_id)
        if existing is None:
            raise RoleError(f"Role {role_id!r} not found")
        if existing.builtin or existing.device:
            raise RoleError(f"Cannot modify built-in role {role_id!r}")
        clean_name = existing.name
        if name is not None:
            clean_name = "".join(ch for ch in str(name) if ord(ch) >= 0x20).strip()
            if not clean_name:
                raise RoleError("Role name cannot be empty")
        merged_sec = {sec: int(existing.sections.get(sec, NA)) for sec in SECTIONS}
        if sections is not None:
            for sec, lvl in sections.items():
                if sec not in SECTIONS:
                    raise RoleError(f"Unknown section: {sec!r}")
                merged_sec[sec] = _coerce_level(lvl)
        norm_fn = dict(existing.functions or {}) if functions is None else _normalize_functions(functions)
        candidate = {
            "id": role_id,
            "name": clean_name,
            "builtin": False,
            "sections": merged_sec,
            "functions": norm_fn,
        }
        _refuse_admin_device_role(role_id, candidate, tx=wtx)
        # §5.6(b) #5: refuse turning a role held by any active non-local account into admin-class under admins_local_only.
        policy.check_admins_local_only_role(role_id, _role_perms(candidate), tx=wtx)
        try:
            rec = roles_repo.update_role(
                wtx,
                role_id,
                name=clean_name if name is not None else None,
                sections=merged_sec if sections is not None else None,
                functions=norm_fn if functions is not None else None,
            )
        except ConstraintViolation as exc:
            raise RoleError(str(exc)) from exc
        return _record_to_dict(rec)

    if tx is not None:
        return _run(tx)
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def delete_role(role_id: str, in_use_roles: set[str] | list[str] | tuple[str, ...] = (), *, tx: Any = None) -> None:
    """Delete a custom role from PostgreSQL, rejecting built-in or in-use roles."""
    from . import store
    from .store.errors import ConstraintViolation
    from .store.repos import roles as roles_repo

    if role_id in BUILTIN_ROLES or role_id in DEVICE_ROLES:
        raise RoleError(f"Cannot delete built-in role {role_id!r}")
    if role_id in set(in_use_roles):
        raise RoleError(f"Cannot delete role {role_id!r}: still assigned to one or more users")

    def _run(wtx: Any) -> None:
        try:
            deleted = roles_repo.delete_role(wtx, role_id)
        except ConstraintViolation as exc:
            # a role still referenced (an account, a service account) is refused by its foreign key
            raise RoleError(f"Cannot delete role {role_id!r}: {exc}") from exc
        if not deleted:
            raise RoleError(f"Role {role_id!r} not found")

    if tx is not None:
        _run(tx)
        return
    with store.get("helper").write.helper() as wtx:
        _run(wtx)


def effective_permissions(role_id: str, *, tx: Any = None) -> dict[str, int]:
    """Compute effective per-function permission levels for `role_id`."""
    role = get_role(role_id, tx=tx)
    if role is None:
        return {fn: NA for fn in ALL_FUNCTIONS}
    return _role_perms(role)


def allows(role_id: str, fn_key: str, need_level: int, *, tx: Any = None) -> bool:
    """Return True if `role_id` grants at least `need_level` for `fn_key`."""
    if fn_key not in ALL_FUNCTIONS:
        return False
    return effective_permissions(role_id, tx=tx).get(fn_key, NA) >= need_level


def is_subset_of(candidate_role_or_perms: str | dict[str, int], caller_role_id: str, *, tx: Any = None) -> bool:
    """Return True if every permission in `candidate_role_or_perms` is <= `caller_role_id`'s effective level."""
    if get_role(caller_role_id, tx=tx) is None:
        return False
    caller_perms = effective_permissions(caller_role_id, tx=tx)
    if isinstance(candidate_role_or_perms, str):
        if get_role(candidate_role_or_perms, tx=tx) is None:
            return False
        candidate_perms = effective_permissions(candidate_role_or_perms, tx=tx)
    elif isinstance(candidate_role_or_perms, dict):
        candidate_perms = candidate_role_or_perms
    else:
        return False
    return all(int(candidate_perms.get(fn, NA)) <= caller_perms.get(fn, NA) for fn in ALL_FUNCTIONS)


def is_admin_role(role_id: str, *, tx: Any = None) -> bool:
    """Return True if `role_id` is `administrator` or grants RW on enterprise.*, system.*, or devices.paired."""
    if (role_id or "").strip().lower() == "administrator":
        return True
    return is_admin_permissions(effective_permissions(role_id, tx=tx))


def is_admin_permissions(perms: dict) -> bool:
    """Return True if a `{fn_key: level}` map is admin-class (the rule of `is_admin_role`)."""
    return any(
        (fn.startswith("enterprise.") or fn.startswith("system.") or fn == "devices.paired") and int(lvl) >= RW
        for fn, lvl in perms.items()
    )


_EXACT_OR_PREFIX_ROUTES: tuple[tuple[str, str], ...] = (    # path prefix -> the function key its calls need
    ("/setup/api/enterprise/toggles", "enterprise.toggles"),
    ("/setup/api/enterprise/policy", "enterprise.toggles"),
    ("/setup/api/enterprise/network", "enterprise.toggles"),
    ("/setup/api/enterprise/users", "enterprise.users"),
    ("/setup/api/enterprise/service-accounts", "enterprise.users"),
    ("/setup/api/enterprise/sessions", "enterprise.users"),
    ("/setup/api/enterprise/roles", "enterprise.roles"),
    ("/setup/api/enterprise/sso", "enterprise.sso"),
    ("/setup/api/enterprise/ldap", "enterprise.sso"),
    ("/setup/api/enterprise/saml", "enterprise.sso"),
    ("/setup/api/enterprise/oidc", "enterprise.sso"),
    ("/setup/api/enterprise/scim", "enterprise.sso"),
    ("/setup/api/enterprise/certs", "enterprise.certs"),
    ("/setup/api/enterprise/cert", "enterprise.certs"),
    ("/setup/api/enterprise/acme", "enterprise.certs"),
    ("/setup/api/enterprise/audit", "enterprise.audit"),
    ("/setup/api/enterprise/siem", "enterprise.audit"),
    ("/setup/api/modules", "system.features"),
    ("/setup/api/features", "system.features"),
    ("/setup/api/print-management", "system.features"),
    ("/setup/api/start", "spools.inventory"),
    ("/setup/api/languages", "spools.inventory"),
    ("/setup/api/orders", "spools.inventory"),
    ("/setup/api/library", "spools.inventory"),
    ("/setup/api/labels", "spools.labels"),
    ("/setup/api/label-reader/corrections", "recent.corrections"),
    ("/setup/api/settings", "system.settings"),
    ("/setup/api/config", "system.settings"),
    ("/setup/api/alerts", "system.settings"),
    ("/setup/api/setup-code", "system.settings"),
    ("/setup/api/passphrase", "system.settings"),
    ("/setup/api/backups", "system.backups"),
    ("/setup/api/backup", "system.backups"),
    ("/setup/api/updates", "system.updates"),
    ("/setup/api/update", "system.updates"),
    ("/setup/api/logs", "system.logs"),
    ("/setup/api/log", "system.logs"),
    ("/setup/api/paired", "devices.paired"),
    ("/setup/api/pairing", "devices.paired"),
    ("/setup/api/trust", "devices.paired"),
    ("/setup/api/devices", "devices.paired"),
    ("/setup/api/device", "devices.paired"),
    ("/setup/api/stations", "devices.stations"),
    ("/setup/api/station", "devices.stations"),
    ("/setup/api/readers", "devices.readers"),
    ("/setup/api/reader", "devices.readers"),
    ("/setup/api/flash", "devices.flash"),
    ("/setup/api/firmware", "devices.flash"),
    ("/setup/api/activity", "analytics.view"),
    ("/setup/api/health", "analytics.view"),
    ("/setup/api/analytics", "analytics.view"),
    ("/setup/api/import", "spools.import_export"),
    ("/setup/api/export", "spools.import_export"),
    ("/setup/api/intake/history", "recent.intake"),
    ("/setup/api/saves", "recent.intake"),   # giving an unfinished save up is the end of an add
    ("/setup/api/report", "system.logs"),
    ("/setup/api/storage", "spools.storage"),
    ("/api/storage", "spools.storage"),
    ("/api/locations", "spools.storage"),
    ("/api/library", "spools.inventory"),
    ("/api/catalog", "spools.inventory"),
    ("/api/tags", "spools.inventory"),
    ("/api/filaments", "spools.inventory"),
    ("/api/vendors", "spools.inventory"),
    ("/api/inventory", "spools.inventory"),
    ("/api/import", "spools.import_export"),
    ("/api/export", "spools.import_export"),
    ("/api/labels", "spools.labels"),
    ("/api/sync", "presets.sync"),
    ("/api/profiles", "presets.manage"),
    ("/api/undo", "analytics.undo"),
    ("/api/alerts", "devices.alerts"),
    ("/api/label-reader/corrections", "recent.corrections"),
    ("/api/readers", "devices.readers"),
    ("/api/reader", "devices.readers"),
    ("/api/stations", "devices.stations"),
    ("/api/station", "devices.stations"),
    ("/api/voice", "devices.stations"),
    ("/intake/api/alerts", "devices.alerts"),
    ("/intake/api/voice", "devices.stations"),
    ("/intake/api/read", "recent.intake"),   # a label photo read is intake, as at /api/intake/read
    ("/intake/api/add", "recent.intake"),
    ("/api/web/add", "recent.intake"),       # the web unit's two, on a Hub without a sign-in (middleware._web_save_may)
    ("/api/web/open", "spools.inventory"),
    ("/intake/api/tag", "spools.inventory"),
    ("/intake/api/find", "spools.inventory"),
    ("/intake/api/filaments", "spools.inventory"),
    ("/intake/api/vendors", "spools.inventory"),
    ("/intake/api/inventory", "spools.inventory"),
    ("/intake/api/parents", "spools.inventory"),
    ("/intake/api/updates", "presets.manage"),   # the preset updates list, as its Hub API twin /api/profiles/updates
    ("/intake/api/share-corrections", "recent.intake"),
    ("/intake/api/history", "recent.intake"),
    ("/intake/api/label-reader/corrections", "recent.corrections"),
    ("/intake/api/line_add", "presets.manage"),
    ("/intake/api/line_new", "presets.manage"),
    ("/intake/api/generate", "presets.manage"),
    ("/intake/api/updates_accept", "presets.manage"),
    ("/intake/api/restore_deleted", "presets.manage"),
)


_PAGE_VENDOR_RENAME = re.compile(r"/setup/api/inventory/vendors/[0-9]+")  # the Hub page's vendor rename route


def _match_subpath(rest: str, rules: tuple[tuple[str, str], ...], default: str) -> str:
    for token, fn_key in rules:
        if token in rest:
            return fn_key
    return default


_PRINTER_SEGMENTS: dict[str, str] = {
    "camera": "printers.camera",
    "camera.mjpeg": "printers.camera",
    "slots": "printers.slots",
    "auto": "printers.slots",
    "control": "printers.control",
    "command": "printers.control",
    "pause": "printers.control",
    "resume": "printers.control",
    "stop": "printers.control",
}


def _printer_permission(rest: str) -> str:
    """The key of a printer route from what follows its base path: `/<id>/<segment>/...`."""
    parts = rest.strip("/").split("/")
    return _PRINTER_SEGMENTS.get(parts[1] if len(parts) > 1 else "", "printers.manage")


def route_permission(method: str, path: str) -> tuple[str, int] | None:
    """Map an HTTP method and path under `/setup/api/*`, `/api/*`, or `/intake/api/*` to `(fn_key, RO|RW)`."""
    clean_path = (path or "").split("?", 1)[0]
    if not clean_path.startswith(("/setup/api/", "/api/", "/intake/api/")):
        return None
    upper_method = (method or "GET").upper()
    need = RO if upper_method in ("GET", "HEAD", "OPTIONS") else RW

    if clean_path.startswith("/setup/api/production/"):
        suffix = clean_path.removeprefix("/setup/api/production")
        if upper_method in ("GET", "HEAD") and suffix == "/status":
            return ("production.jobs.view", RO)
        return production_permissions.route_permission(upper_method, suffix)
    if clean_path.startswith("/api/production/v1/"):
        return production_permissions.route_permission(upper_method, clean_path.removeprefix("/api/production/v1"))
    if clean_path in ("/setup/api/enterprise/overview", "/setup/api/operations/enterprise-capacity"):
        return ("enterprise.toggles", RO)
    if clean_path == "/setup/api/enterprise/activity":
        return ("enterprise.audit", RO)
    if clean_path == "/setup/api/export/enterprise_activity.csv":
        return ("enterprise.audit", RO)
    if clean_path == "/setup/api/job/log":
        return ("system.logs", RW)
    if clean_path == "/setup/api/flash/provision":
        return ("devices.readers", RW)
    if clean_path == "/setup/api/languages" or clean_path.startswith("/setup/api/languages/"):
        return ("spools.inventory", RO) if need == RO else ("system.settings", RW)
    if clean_path == "/setup/api/restore" or clean_path.startswith("/setup/api/restore/"):
        return ("system.backups", RW)
    if clean_path == "/setup/api/plugins/manifest" and upper_method in ("GET", "HEAD", "OPTIONS"):
        return ("spools.inventory", RO)
    if clean_path in (
        "/api/info", "/api/ready", "/api/health", "/api/hub", "/api/status", "/api/datastore-status",
        "/intake/api/hub", "/intake/api/health", "/intake/api/datastore-status", "/setup/api/overview",
        "/setup/api/datastore-status",
    ):
        return ("spools.inventory", RO)
    if clean_path == "/setup/api/inventory/restore-preview":
        return ("system.backups", need)       # the import report of a pending backup belongs to the restore
    if clean_path.startswith("/setup/api/inventory/") and need == RO:
        return ("spools.inventory", RO)       # the inventory screens' reads; their writes keep the settings fallback
    if upper_method == "POST" and _PAGE_VENDOR_RENAME.fullmatch(clean_path):
        return ("spools.inventory", RW)       # a vendor rename, as its Hub API twin PATCH /api/vendors/{id}
    if upper_method == "POST" and clean_path == "/setup/api/renames/location/discard":
        return ("spools.storage", RW)         # who may rename a location may give the rename up
    if upper_method == "POST" and clean_path == "/setup/api/renames/printer/discard":
        return ("printers.manage", RW)
    if clean_path == "/setup/api/operations/devices":
        return ("devices.paired", RO)
    if clean_path in ("/setup/api/operations/assurance", "/setup/api/environment/sensors",
                      "/setup/api/environment/sensors/transfer", "/setup/api/environment/review"):
        return ("system.settings", need)
    if clean_path in ("/setup/api/overview/layout", "/setup/api/environment/drying", "/setup/api/environment/policies"):
        return ("spools.inventory", need)
    if clean_path in ("/api/security", "/intake/api/security"):
        return ("system.settings", RO)
    if clean_path == "/setup/api/webapp":
        return ("spools.inventory", RO) if need == RO else ("system.settings", RW)
    if clean_path in ("/api/storage-use", "/setup/api/storage-use", "/intake/api/storage-use"):
        return ("spools.storage", RO)
    if clean_path in ("/api/languages", "/intake/api/languages") or clean_path.startswith(
        ("/api/strings/", "/intake/api/strings/")
    ):
        return ("spools.inventory", RO)
    if clean_path == "/api/intake/add":
        return ("recent.intake", RW)
    if clean_path in ("/api/pair", "/setup/api/pair"):
        return ("devices.paired", RW)
    if clean_path == "/setup/api/webhooks":
        return ("system.settings", RW)
    if clean_path in ("/setup/api/kiosk/issue", "/setup/api/kiosk/revoke"):
        return ("system.settings", RW)
    if clean_path == "/setup/api/workbench/search":
        return ("spools.inventory", RO)
    if clean_path == "/setup/api/mode":
        return ("system.features", RW)
    if clean_path in ("/setup/api/apply", "/setup/api/job", "/setup/api/job/units", "/setup/api/job/unit"):
        return ("system.features", need)
    if clean_path in ("/setup/api/spools/advice/rank", "/setup/api/spools/advice/coverage",
                       "/setup/api/spools/advice/palette", "/setup/api/spools/advice/history",
                       "/setup/api/spools/advice/placement", "/setup/api/spools/advice/recalls",
                       "/setup/api/spools/advice/samples", "/setup/api/spools/advice/tare", "/setup/api/spools/advice/ratings") and upper_method == "POST":
        return ("spools.inventory", RO)
    if clean_path == "/setup/api/spools/rotate-generation":
        return ("system.features", RW)
    if clean_path == "/setup/api/spools/export/report" and upper_method == "POST":
        # POST carries long selections; exporting reads the existing inventory.
        return ("spools.import_export", RO)
    if clean_path in ("/setup/api/alerts/delivery", "/setup/api/analytics/digest", "/setup/api/analytics/operations") and upper_method == "POST":
        # The verified feed reader can change only their own notification schedule.
        return ("analytics.view", RO)
    if clean_path in ("/api/events/batch", "/api/events/web"):
        return ("recent.intake", RW)
    if clean_path.startswith(("/api/push/web/", "/api/oauth/web/")) and upper_method == "POST":
        return ("devices.alerts", RW)       # the web unit's push subscriptions (routes_push; device-web holds it)
    if clean_path.startswith("/api/web/station/") and upper_method == "POST":
        return ("devices.alerts", RW)       # the web unit's station pairing and pins (routes_web_station)
    if clean_path == "/api/events/cli":
        return ("printers.manage", RW)      # a right the command line's device role has already; the route checks the device
    parts = clean_path.strip("/").split("/")
    if (
        (clean_path.startswith("/api/events/") and clean_path.endswith("/undo") and len(clean_path) > len("/api/events//undo"))
        or (clean_path.startswith("/setup/api/events/") and clean_path.endswith("/undo") and len(clean_path) > len("/setup/api/events//undo"))
        or (clean_path.startswith("/intake/api/events/") and clean_path.endswith("/undo") and len(clean_path) > len("/intake/api/events//undo"))
        or (clean_path.startswith("/api/usage/") and clean_path.endswith("/undo") and len(clean_path) > len("/api/usage//undo"))
        or (clean_path.startswith("/setup/api/usage/") and clean_path.endswith("/undo") and len(clean_path) > len("/setup/api/usage//undo"))
        or (clean_path.startswith("/intake/api/usage/") and clean_path.endswith("/undo") and len(clean_path) > len("/intake/api/usage//undo"))
        or (len(parts) == 6 and parts[0] == "api" and parts[1] == "printers" and bool(parts[2]) and parts[3] == "usage" and bool(parts[4]) and parts[5] == "undo")
        or (len(parts) == 7 and parts[0] == "intake" and parts[1] == "api" and parts[2] == "printers" and bool(parts[3]) and parts[4] == "usage" and bool(parts[5]) and parts[6] == "undo")
    ):
        return ("analytics.undo", RW)
    # Settling an uncertain deduction changes the same spools as an undo, in the same five places.
    if len(parts) > 3 and parts[-1] == "settle" and parts[-3] == "usage" and parts[-2] and (
        parts[:-3] in (["api"], ["setup", "api"], ["intake", "api"])
        or (len(parts) == 6 and parts[:2] == ["api", "printers"] and bool(parts[2]))
        or (len(parts) == 7 and parts[:3] == ["intake", "api", "printers"] and bool(parts[3]))
    ):
        return ("analytics.undo", RW)
    if clean_path in ("/api/events", "/setup/api/events", "/intake/api/events") or clean_path.startswith(
        ("/api/events/", "/setup/api/events/", "/intake/api/events/")
    ):
        return ("analytics.view", need)

    # No 0.7.7 equivalent: the inventory's field definitions, its currency and the vendor and filament deletes were
    # only in the inventory service's own page. They take the right of the other settings writes (the write fallback
    # below, 0.7.7 rbac.py:788-793), so a device role without system.settings is refused.
    if need == RW and (
        clean_path.startswith(("/api/inventory/fields", "/api/inventory/currency",
                               "/intake/api/inventory/fields", "/intake/api/inventory/currency"))
        or (upper_method == "DELETE" and clean_path.startswith(("/api/vendors/", "/api/filaments/",
                                                                "/intake/api/vendors/", "/intake/api/filaments/")))
    ):
        return ("system.settings", RW)

    for prefix, fn_key in _EXACT_OR_PREFIX_ROUTES:
        if clean_path == prefix or clean_path.startswith(prefix + "/"):
            return (fn_key, need)

    if clean_path == "/setup/api/state":
        return None
    if clean_path == "/setup/api/printers/states":
        return ("printers.manage", RO)

    for base in ("/intake/api/printers", "/api/printers", "/setup/api/printers"):
        if clean_path.startswith(base):
            return (_printer_permission(clean_path[len(base):]), need)

    if clean_path.startswith(("/api/spools", "/setup/api/spools")):
        return (
            _match_subpath(
                clean_path,
                (
                    ("/storage", "spools.storage"),
                    ("/locations", "spools.storage"),
                    ("/import", "spools.import_export"),
                    ("/export", "spools.import_export"),
                    ("/labels", "spools.labels"),
                    ("/label", "spools.labels"),
                ),
                "spools.inventory",
            ),
            need,
        )

    if clean_path.startswith(("/api/presets", "/setup/api/presets")):
        return (_match_subpath(clean_path, (("/sync", "presets.sync"),), "presets.manage"), need)

    if clean_path.startswith("/api/analytics"):
        return (_match_subpath(clean_path, (("/undo", "analytics.undo"),), "analytics.view"), need)

    if clean_path.startswith("/intake/api/spools"):
        return (
            _match_subpath(
                clean_path,
                (
                    ("/storage", "spools.storage"),
                    ("/locations", "spools.storage"),
                    ("/import", "spools.import_export"),
                    ("/export", "spools.import_export"),
                    ("/labels", "spools.labels"),
                    ("/label", "spools.labels"),
                    ("/label.svg", "spools.labels"),
                ),
                "spools.inventory",
            ),
            need,
        )

    if clean_path == "/intake/api/open" or clean_path.startswith("/intake/api/library"):
        return ("spools.inventory", need)

    if clean_path.startswith(("/intake/api/storage", "/intake/api/locations")):
        return ("spools.storage", need)

    if clean_path.startswith(("/intake/api/export", "/intake/api/import")):
        return ("spools.import_export", need)

    if clean_path.startswith(("/intake/api/analytics", "/intake/api/activity")):
        return ("analytics.view", need)

    if clean_path.startswith("/intake/api/presets"):
        return ("presets.manage", need)

    if clean_path.startswith("/intake/api/demo"):
        return ("system.settings", need)

    if clean_path.startswith(
        (
            "/intake/api/intake",
            "/intake/api/recent",
            "/intake/api/scan",
            "/intake/api/corrections",
            "/api/intake",
            "/api/recent",
        )
    ):
        return (_match_subpath(clean_path, (("/corrections", "recent.corrections"),), "recent.intake"), need)

    if (
        upper_method in ("POST", "PUT", "PATCH", "DELETE")
        and clean_path.startswith(("/setup/api/", "/api/"))
        and not clean_path.startswith("/api/auth/")
    ):
        return ("system.settings", RW)

    return None
