"""Role-based access control (built-in and custom roles in `etc/enterprise/roles.xml`)."""
from __future__ import annotations

import copy
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo
from .policy import _locked_file, _read_nofollow, _write_atomic


class RoleError(ValueError):
    """Raised on invalid role definitions or operations."""


NA, RO, RW = 0, 1, 2
LEVEL_NAMES: dict[int, str] = {0: "NA", 1: "RO", 2: "RW"}
NAME_LEVELS: dict[str, int] = {"NA": 0, "RO": 1, "RW": 2}

SECTIONS: dict[str, tuple[str, ...]] = {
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

# The roles a paired device's token is checked with (api._rbac_denied), chosen per kind of device in the policy's
# `devices` section. Each is what that device's own routes need and nothing more; its scope list in api.py still
# narrows it to those routes. Not offered for user accounts (list_roles leaves them out), never overridden by roles.xml.
# The calls each one must allow are replayed by test_enterprise_fix_g3_kitapi.py (read from each client's code).
DEVICE_ROLES: dict[str, dict] = {
    "device": {          # a paired phone (the Android app) or PC sync: what those two clients call, no administration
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
    "device-web": {      # the web unit (api.WEB_ROUTES): its pages, the connector's tools and its preset writes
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
    "device-intake": {   # the kit's own phone web app: the web unit's routes and its voice and alert settings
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
    "device-reader": {   # a Printer Station reader, through the web unit's reader API (web/reader.py, E14): the
                         # printer list and a printer's slots (read), loading and unloading a slot; nothing else
        "id": "device-reader",
        "name": "Printer Station reader",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {"printers.manage": RO, "printers.slots": RW},
    },
    "device-station": {  # a Weigh Station: /api/station/* only
        "id": "device-station",
        "name": "Weigh Station",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {"devices.stations": RW},
    },
    "device-cli": {      # the command line's own pairing: printer map/report/slots, spools, catalog, history, voice
        "id": "device-cli",
        "name": "Command line",
        "builtin": True,
        "sections": {sec: NA for sec in SECTIONS},
        "functions": {"printers.manage": RW, "printers.slots": RW, "spools.inventory": RW, "analytics.view": RO,
                      "devices.stations": RW},
    },
    "device-ha": {       # Home Assistant (viewer and control pairings; the viewer's scope list keeps it to reads)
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


def _roles_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "roles.xml", "enterprise/roles.xml")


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
    out: dict[str, int] = {}
    if not functions:
        return out
    for fn, lvl in functions.items():
        if fn not in ALL_FUNCTIONS:
            raise RoleError(f"Unknown function key: {fn!r}")
        out[fn] = _coerce_level(lvl)
    return out


def _parse_roles_xml(raw: bytes) -> dict[str, dict]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise RoleError(f"Malformed roles XML: {exc}") from exc
    if root.tag != "enterprise-roles":
        raise RoleError("Invalid roles root element")

    roles: dict[str, dict] = {}
    for role_el in root.findall("role"):
        rid = role_el.attrib.get("id", "").strip()
        if not rid or rid in BUILTIN_ROLES or rid in DEVICE_ROLES:
            continue
        name = role_el.attrib.get("name", rid)
        sections = {sec: NA for sec in SECTIONS}
        for sec_el in role_el.findall("section"):
            sname = sec_el.attrib.get("name", "")
            if sname in SECTIONS:
                sections[sname] = _coerce_level(sec_el.attrib.get("level", "NA"))
        functions: dict[str, int] = {}
        for fn_el in role_el.findall("function"):
            fname = fn_el.attrib.get("name", "")
            if fname in ALL_FUNCTIONS:
                functions[fname] = _coerce_level(fn_el.attrib.get("level", "NA"))
        roles[rid] = {
            "id": rid,
            "name": name,
            "builtin": False,
            "sections": sections,
            "functions": functions,
        }
    return roles


def _render_roles_xml(roles: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-roles version="1">']
    for rid in sorted(roles):
        role = roles[rid]
        lines.append(f"  <role id={quoteattr(role['id'])} name={quoteattr(role['name'])}>")
        for sec in SECTIONS:
            lvl = LEVEL_NAMES[role["sections"].get(sec, NA)]
            lines.append(f"    <section name={quoteattr(sec)} level={quoteattr(lvl)}/>")
        for fn in sorted(role.get("functions", {})):
            lvl = LEVEL_NAMES[role["functions"][fn]]
            lines.append(f"    <function name={quoteattr(fn)} level={quoteattr(lvl)}/>")
        lines.append("  </role>")
    lines.append("</enterprise-roles>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def list_roles() -> list[dict]:
    """Return all built-in roles followed by custom roles."""
    path = _roles_path()
    with _locked_file(path, readonly=True):
        custom = _parse_roles_xml(_read_nofollow(path))
    out = [copy.deepcopy(BUILTIN_ROLES[rid]) for rid in BUILTIN_ROLES]
    out.extend(copy.deepcopy(custom[rid]) for rid in sorted(custom))
    return out


def get_role(role_id: str) -> dict | None:
    """Return a role dict by id, or None if not found."""
    if role_id in BUILTIN_ROLES:
        return copy.deepcopy(BUILTIN_ROLES[role_id])
    if role_id in DEVICE_ROLES:
        return copy.deepcopy(DEVICE_ROLES[role_id])
    path = _roles_path()
    with _locked_file(path, readonly=True):
        custom = _parse_roles_xml(_read_nofollow(path))
    role = custom.get(role_id)
    return copy.deepcopy(role) if role is not None else None


def create_role(
    role_id: str,
    name: str,
    sections: dict | None = None,
    functions: dict | None = None,
) -> dict:
    """Create and persist a new custom role."""
    rid = (role_id or "").strip().lower()
    if not _ROLE_ID_RE.match(rid):
        raise RoleError("Invalid role_id: must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    if rid in BUILTIN_ROLES or rid in DEVICE_ROLES:
        raise RoleError(f"Cannot create role with built-in id {rid!r}")
    clean_name = "".join(ch for ch in str(name or "") if ord(ch) >= 0x20).strip() or rid
    norm_sec = _normalize_sections(sections)
    norm_fn = _normalize_functions(functions)

    path = _roles_path()
    with _locked_file(path):
        custom = _parse_roles_xml(_read_nofollow(path))
        if rid in custom:
            raise RoleError(f"Role {rid!r} already exists")
        role = {
            "id": rid,
            "name": clean_name,
            "builtin": False,
            "sections": norm_sec,
            "functions": norm_fn,
        }
        _refuse_admin_device_role(rid, role)
        custom[rid] = role
        _write_atomic(path, _render_roles_xml(custom), 0o640)
        return copy.deepcopy(role)


def update_role(
    role_id: str,
    name: str | None = None,
    sections: dict | None = None,
    functions: dict | None = None,
) -> dict:
    """Update an existing custom role."""
    if role_id in BUILTIN_ROLES:
        raise RoleError(f"Cannot modify built-in role {role_id!r}")
    path = _roles_path()
    with _locked_file(path):
        custom = _parse_roles_xml(_read_nofollow(path))
        if role_id not in custom:
            raise RoleError(f"Role {role_id!r} not found")
        role = custom[role_id]
        if name is not None:
            clean_name = "".join(ch for ch in str(name) if ord(ch) >= 0x20).strip()
            if not clean_name:
                raise RoleError("Role name cannot be empty")
            role["name"] = clean_name
        if sections is not None:
            merged_sec = dict(role["sections"])
            for sec, lvl in sections.items():
                if sec not in SECTIONS:
                    raise RoleError(f"Unknown section: {sec!r}")
                merged_sec[sec] = _coerce_level(lvl)
            role["sections"] = merged_sec
        if functions is not None:
            role["functions"] = _normalize_functions(functions)
        _refuse_admin_device_role(role_id, role)
        _write_atomic(path, _render_roles_xml(custom), 0o640)
        return copy.deepcopy(role)


def _refuse_admin_device_role(role_id: str, role: dict) -> None:
    """F-109: a role the policy gives a device kind that may not be administrator-class
    (policy.NO_ADMIN_DEVICE_ROLE_KEYS) cannot be made administrator-class, nor created so under an id such a kind
    names. An unreadable policy refuses an administrator-class role (fail closed)."""
    sec_levels, fn_overrides = role.get("sections", {}), role.get("functions", {})
    perms = {fn: fn_overrides.get(fn, sec_levels.get(sec, NA)) for sec, fns in SECTIONS.items() for fn in fns}
    if not is_admin_permissions(perms):
        return
    from . import policy
    try:
        devices = policy.load_policy().get("devices") or {}
    except policy.PolicyError as exc:
        raise RoleError(f"the enterprise policy could not be read to check device roles: {exc}") from exc
    for key in policy.NO_ADMIN_DEVICE_ROLE_KEYS:
        if str(devices.get(key) or "").strip().lower() == role_id:
            raise RoleError(f"Role {role_id!r} is devices.{key}: it cannot be administrator-class")


def delete_role(role_id: str, in_use_roles: set[str] | list[str] | tuple[str, ...] = ()) -> None:
    """Delete a custom role, rejecting built-in or in-use roles."""
    if role_id in BUILTIN_ROLES:
        raise RoleError(f"Cannot delete built-in role {role_id!r}")
    if role_id in set(in_use_roles):
        raise RoleError(f"Cannot delete role {role_id!r}: still assigned to one or more users")
    path = _roles_path()
    with _locked_file(path):
        custom = _parse_roles_xml(_read_nofollow(path))
        if role_id not in custom:
            raise RoleError(f"Role {role_id!r} not found")
        del custom[role_id]
        _write_atomic(path, _render_roles_xml(custom), 0o640)


def effective_permissions(role_id: str) -> dict[str, int]:
    """Compute effective per-function permission levels for `role_id`."""
    role = get_role(role_id)
    if role is None:
        return {fn: NA for fn in ALL_FUNCTIONS}
    sec_levels = role.get("sections", {})
    fn_overrides = role.get("functions", {})
    out: dict[str, int] = {}
    for sec, fns in SECTIONS.items():
        sec_default = sec_levels.get(sec, NA)
        for fn in fns:
            out[fn] = fn_overrides.get(fn, sec_default)
    return out


def allows(role_id: str, fn_key: str, need_level: int) -> bool:
    """Return True if `role_id` grants at least `need_level` for `fn_key`."""
    if fn_key not in ALL_FUNCTIONS:
        return False
    return effective_permissions(role_id).get(fn_key, NA) >= need_level


def is_subset_of(candidate_role_or_perms: str | dict[str, int], caller_role_id: str) -> bool:
    """Return True if every permission in `candidate_role_or_perms` is <= `caller_role_id`'s effective level."""
    if get_role(caller_role_id) is None:
        return False
    caller_perms = effective_permissions(caller_role_id)
    if isinstance(candidate_role_or_perms, str):
        if get_role(candidate_role_or_perms) is None:
            return False
        candidate_perms = effective_permissions(candidate_role_or_perms)
    elif isinstance(candidate_role_or_perms, dict):
        candidate_perms = candidate_role_or_perms
    else:
        return False
    return all(int(candidate_perms.get(fn, NA)) <= caller_perms.get(fn, NA) for fn in ALL_FUNCTIONS)


def is_admin_role(role_id: str) -> bool:
    """Return True if `role_id` is `administrator` or grants RW on enterprise.*, system.*, or devices.paired."""
    if (role_id or "").strip().lower() == "administrator":
        return True
    return is_admin_permissions(effective_permissions(role_id))


def is_admin_permissions(perms: dict) -> bool:
    """Return True if a `{fn_key: level}` map is admin-class (the rule of `is_admin_role`)."""
    return any(
        (fn.startswith("enterprise.") or fn.startswith("system.") or fn == "devices.paired") and int(lvl) >= RW
        for fn, lvl in perms.items()
    )


_EXACT_OR_PREFIX_ROUTES: tuple[tuple[str, str], ...] = (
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
    ("/setup/api/report", "system.logs"),
    ("/setup/api/storage", "spools.storage"),
    ("/api/storage", "spools.storage"),
    ("/api/locations", "spools.storage"),
    ("/api/library", "spools.inventory"),
    ("/api/catalog", "spools.inventory"),
    ("/api/tags", "spools.inventory"),
    ("/api/filaments", "spools.inventory"),
    ("/api/vendors", "spools.inventory"),
    ("/api/import", "spools.import_export"),
    ("/api/export", "spools.import_export"),
    ("/api/labels", "spools.labels"),
    ("/api/sync", "presets.sync"),
    ("/api/profiles", "presets.manage"),     # line, update and restore writes; the PC sync calls /api/sync only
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
    ("/intake/api/read", "devices.readers"),
    ("/intake/api/add", "recent.intake"),
    ("/intake/api/tag", "spools.inventory"),
    ("/intake/api/find", "spools.inventory"),
    ("/intake/api/filaments", "spools.inventory"),
    ("/intake/api/vendors", "spools.inventory"),
    ("/intake/api/parents", "spools.inventory"),
    ("/intake/api/updates", "system.updates"),
    ("/intake/api/share-corrections", "recent.intake"),
    ("/intake/api/history", "recent.intake"),
    ("/intake/api/label-reader/corrections", "recent.corrections"),
    ("/intake/api/line_add", "presets.manage"),
    ("/intake/api/line_new", "presets.manage"),
    ("/intake/api/generate", "presets.manage"),
    ("/intake/api/updates_accept", "presets.manage"),
    ("/intake/api/restore_deleted", "presets.manage"),
)


def _match_subpath(rest: str, rules: tuple[tuple[str, str], ...], default: str) -> str:
    for token, fn_key in rules:
        if token in rest:
            return fn_key
    return default


# The printer routes' keys by the fixed segment after the printer id (`/api/printers/<id>/<segment>/...`).
_PRINTER_SEGMENTS: dict[str, str] = {
    "camera": "printers.camera",
    "camera.mjpeg": "printers.camera",
    "slots": "printers.slots",
    "auto": "printers.slots",            # auto/choose, auto/cancel
    "control": "printers.control",
    "command": "printers.control",
    "pause": "printers.control",
    "resume": "printers.control",
    "stop": "printers.control",
}


def _printer_permission(rest: str) -> str:
    """The key of a printer route from what follows its base path: `/<id>/<segment>/...`. Only the segment after the
    id counts, never text inside the id (ids are slugs of the owner's names: "camera-lab", "stopwatch")."""
    parts = rest.strip("/").split("/")
    return _PRINTER_SEGMENTS.get(parts[1] if len(parts) > 1 else "", "printers.manage")


def route_permission(method: str, path: str) -> tuple[str, int] | None:
    """Map an HTTP method and path under `/setup/api/*`, `/api/*`, or `/intake/api/*` to `(fn_key, RO|RW)`."""
    clean_path = (path or "").split("?", 1)[0]
    if not clean_path.startswith(("/setup/api/", "/api/", "/intake/api/")):
        return None
    upper_method = (method or "GET").upper()
    need = RO if upper_method in ("GET", "HEAD", "OPTIONS") else RW

    if clean_path == "/setup/api/enterprise/overview":
        return ("enterprise.toggles", RO)
    if clean_path == "/setup/api/enterprise/activity":
        return ("enterprise.audit", RO)
    if clean_path == "/setup/api/export/enterprise_activity.csv":
        return ("enterprise.audit", RO)
    if clean_path == "/setup/api/job/log":       # the whole job log: not for every reader of the logs
        return ("system.logs", RW)
    if clean_path == "/setup/api/flash/provision":   # it issues a reader token, as /setup/api/readers does
        return ("devices.readers", RW)
    if clean_path == "/setup/api/languages" or clean_path.startswith("/setup/api/languages/"):
        return ("spools.inventory", RO) if need == RO else ("system.settings", RW)   # install / remove a pack
    if clean_path == "/setup/api/restore" or clean_path.startswith("/setup/api/restore/"):
        return ("system.backups", RW)
    if clean_path in ("/api/info", "/api/health", "/api/hub", "/api/status", "/intake/api/hub", "/intake/api/health", "/setup/api/overview"):
        return ("spools.inventory", RO)
    if clean_path == "/setup/api/webapp":
        return ("spools.inventory", RO) if need == RO else ("system.settings", RW)
    if clean_path in ("/api/storage-use", "/setup/api/storage-use", "/intake/api/storage-use"):
        return ("spools.storage", RO)
    if clean_path in ("/api/languages", "/intake/api/languages") or clean_path.startswith(("/api/strings/", "/intake/api/strings/")):
        return ("spools.inventory", RO)
    if clean_path == "/api/intake/add":
        return ("recent.intake", RW)
    if clean_path in ("/api/pair", "/setup/api/pair"):
        return ("devices.paired", RW)
    if clean_path == "/setup/api/mode":
        return ("system.features", RW)
    if clean_path in ("/setup/api/apply", "/setup/api/job"):
        return ("system.features", need)
    if clean_path in ("/api/events/batch", "/api/events/web"):
        return ("recent.intake", RW)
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
    if clean_path in ("/api/events", "/setup/api/events", "/intake/api/events") or clean_path.startswith(("/api/events/", "/setup/api/events/", "/intake/api/events/")):
        return ("analytics.view", need)

    for prefix, fn_key in _EXACT_OR_PREFIX_ROUTES:
        if clean_path == prefix or clean_path.startswith(prefix + "/"):
            return (fn_key, need)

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
        ("/intake/api/intake", "/intake/api/recent", "/intake/api/scan", "/intake/api/corrections", "/api/intake", "/api/recent")
    ):
        return (_match_subpath(clean_path, (("/corrections", "recent.corrections"),), "recent.intake"), need)

    if upper_method in ("POST", "PUT", "PATCH", "DELETE") and clean_path.startswith(("/setup/api/", "/api/")) and not clean_path.startswith("/api/auth/"):
        return ("system.settings", RW)

    return None
