"""Runtime admission and read-only status for the installed print management profile."""
from __future__ import annotations

import contextlib
import json

from ... import config, demo


# Compiled profile revision 8. Configuration may narrow the installed rollout.
_PROFILES = {
    "observe_only": frozenset({"core"}),
    "manual_core": frozenset({"core", "manual_execution"}),
    "manual_assignment_analytics": frozenset({
        "core", "manual_execution", "assignment", "work_orders", "analytics", "maintenance_schedule",
    }),
    "native_manual": frozenset({
        "core", "manual_execution", "companion_submission", "native_slicer",
        "assignment", "work_orders", "analytics", "maintenance_schedule",
    }),
    "full_production": frozenset({
        "core", "manual_execution", "companion_submission", "native_slicer",
        "assignment", "work_orders", "auto_start", "analytics", "metering",
        "maintenance_schedule", "environment",
    }),
}

_OPTIONAL_EXTENSIONS = frozenset({"webhooks"})  # Opt-in extension capabilities disabled by default in all profiles.
END_DRAIN_COMMAND = "sudo spoolwarden print-management end-drain"  # What every DRAINING message names as the way out.

_BUSY = None       # the ModuleBusy class, made when first needed (modules and the store import late)


def _options(cfg):
    from ...modules import ModuleError

    options = cfg.get("print_management", {})
    if not isinstance(options, dict) or set(options) - {"profile", "draining", "extensions"}:
        raise ModuleError("print_management accepts only profile, draining and extensions")
    profile = options.get("profile", "manual_core")
    if not isinstance(profile, str) or profile not in _PROFILES:
        raise ModuleError("unsupported print management profile")
    draining = options.get("draining", False)
    if type(draining) is not bool:
        raise ModuleError("print_management.draining must be true or false")
    if "extensions" in options:
        exts = options["extensions"]
        if not isinstance(exts, list) or any(not isinstance(item, str) or item not in _OPTIONAL_EXTENSIONS for item in exts):
            raise ModuleError("unsupported print management extensions")
        if len(set(exts)) != len(exts):
            raise ModuleError("print_management.extensions must not contain duplicates")
    return profile, draining


def _extensions(cfg) -> frozenset[str]:
    _options(cfg)
    options = cfg.get("print_management", {})
    return frozenset(options.get("extensions", ()))


def _effective_capabilities(cfg) -> frozenset[str]:
    profile, _ = _options(cfg)
    return _PROFILES[profile] | _extensions(cfg)


def _enabled(cfg):
    flags = cfg.get("modules")
    return isinstance(flags, dict) and all(flags.get(key) is True for key in ("server", "enterprise", "print_management"))


def validate_config(cfg):
    from ...modules import ModuleError

    if not _enabled(cfg):
        raise ModuleError("print management requires true server, enterprise and print_management flags")
    _options(cfg)


def policy_record(cfg):
    """Bind only PM authority. Unrelated configuration edits leave the approval intact."""
    validate_config(cfg)
    profile, draining = _options(cfg)
    exts = _extensions(cfg)
    flags = {name: True for name in ("server", "enterprise", "print_management")}
    for family in ("printers", "klipper"):
        if cfg["modules"].get(family) is True:
            flags[family] = True
    pm_policy = {"profile": profile, "draining": draining}
    if exts:
        pm_policy["extensions"] = sorted(exts)
    policy = {"modules": flags, "print_management": pm_policy}
    return json.dumps(policy, sort_keys=True, separators=(",", ":")).encode("ascii")


def saved_policy(record):
    from ...modules import ModuleError

    try:
        policy = json.loads(record)
        if not isinstance(policy, dict) or policy_record(policy) != record:
            raise ValueError
    except (UnicodeError, ValueError, TypeError, ModuleError):
        raise ModuleError("unreadable local print management activation record") from None
    return policy


def next_approval(before, after, record, *, reconcile, from_helper: bool = False):
    """Resolve a config save against local policy before writing either configuration representation."""
    from ...modules import ModuleError

    old_on = bool((before.get("modules") or {}).get("print_management"))
    new_on = bool((after.get("modules") or {}).get("print_management"))
    desired = policy_record(after) if new_on else None
    if record == b"release-approved\n":
        if old_on and new_on:
            raise ModuleError("finish disabling print management before enabling it again")
        return desired
    if record is None:
        # Restored settings cannot enroll a host through an unrelated later save.
        return desired if not old_on else None

    approved = saved_policy(record)
    previous = policy_record(before) if old_on else None
    if previous == record:
        validate_transition(before, after, from_helper=from_helper)
        return desired
    if desired == previous and not reconcile:
        return record  # Keep the restored settings quarantined during an unrelated edit.
    if not reconcile or not new_on:
        raise ModuleError("local print management policy differs; reconcile with sudo spoolwarden print-management drain")
    # A root-requested drain can rebuild a damaged/interrupted pair only with the
    # narrower profile and an active drain. Preserve observation dependencies.
    if not old_on:
        old_flags = before.get("modules") or {}
        if any(old_flags.get(name) is not True for name in ("server", "enterprise")):
            raise ModuleError("restore the server and enterprise features before recovering print management")
        unaffected = dict(after["modules"])
        unaffected.pop("print_management", None)
        if unaffected != {key: value for key, value in old_flags.items() if key != "print_management"}:
            raise ModuleError("restore dependency and family settings separately before recovering print management")
    draining = bool((after.get("print_management") or {}).get("draining"))
    if not draining or not _effective_capabilities(after) <= (_effective_capabilities(approved) & _effective_capabilities(before)):
        raise ModuleError("reconciliation must retain the narrower profile and drain")
    if json.loads(desired)["modules"] != approved["modules"]:
        raise ModuleError("restore the locally approved print management family settings before reconciling")
    return desired


def approve_restored() -> str | None:
    """The local approval of the restored settings on a new machine, after root's restore of the whole Hub: a backup
    carries no approval, and without one Print Management stays unavailable until it is switched off and on. A machine
    that has one keeps it. The line for the owner when the restored settings cannot be approved, else None."""
    try:
        etc = config.paths().etc    # the settings folder the approval lives in
        with config._save_lock(etc):
            cfg = config.load_raw()
            if (cfg.get("modules") or {}).get("print_management") and config.print_management_activation() is None:
                record = policy_record(cfg)    # the approval, the same bytes a save of these settings writes
                config._write(etc / config.PRINT_MANAGEMENT_MARKER, lambda fh: fh.write(record))
    except Exception as e:  # noqa: BLE001 - the data is restored by now: this is said, it never fails the restore
        return (f"Print Management may stay unavailable: its approval could not be written ({type(e).__name__}: {e}). "
                "If it was on, switch it off and on: sudo spoolwarden features off print_management, then sudo "
                "spoolwarden features on print_management")
    return None


def _store_reader():
    """The database reader of the calling process: root (the command line, the helper) has the helper's role only, the
    Hub the service's (pg_ident)."""
    from ...enterprise import store
    from ...enterprise.auth import helper_client

    return (store.get("helper") if helper_client.root_process() else store.get()).read


def busy_reply(exc):
    """A busy database is a 503 to try again, as every other route of the Hub says it: never "not available"."""
    from ...api.middleware import _db_busy_response

    return _db_busy_response(exc.reason)


def _module_busy():
    """The busy refusal of a capability check: a ModuleError to the callers that skip what they cannot do, and still
    the store's StoreBusy to a route, which tells the caller to try again."""
    global _BUSY
    if _BUSY is None:
        from ...enterprise.store.errors import StoreBusy
        from ...modules import ModuleError

        _BUSY = type("ModuleBusy", (StoreBusy, ModuleError), {})
    return _BUSY()


def require_capability(capability, *, during_drain=False):
    """Re-read live configuration at entry. This check never authorizes a device action."""
    from ... import modules

    cfg = config.load()
    if not _enabled(cfg) or demo.is_on() or config.print_management_activation() != policy_record(cfg):
        raise modules.ModuleError("print management is unavailable")
    profile, draining = _options(cfg)
    if capability not in _effective_capabilities(cfg):
        raise modules.ModuleError("print management capability is disabled")
    if draining and not during_drain:
        raise modules.ModuleError("print management is draining")
    from ...enterprise import store

    try:
        _store_reader().public_policy()
    except store.StoreBusy as exc:
        raise _module_busy() from exc
    except store.StoreError as exc:
        raise modules.ModuleError("print management requires an available Enterprise PostgreSQL store") from exc
    return cfg


def capability_configured(capability: str, cfg=None) -> bool:
    """Return True when the requested capability is configured and locally approved, even during drain or DB outage."""
    from ... import modules

    target = config.load() if cfg is None else cfg
    try:
        if not _enabled(target) or demo.is_on() or config.print_management_activation() != policy_record(target):
            return False
        return capability in _effective_capabilities(target)
    except modules.ModuleError:
        return False


def capability_enabled(capability, cfg=None, *, during_drain=False) -> bool:
    """Return True when the requested capability is enabled in the active profile."""
    from ... import modules

    if cfg is not None:
        if not _enabled(cfg) or demo.is_on() or config.print_management_activation() != policy_record(cfg):
            return False
        try:
            profile, draining = _options(cfg)
            caps = _effective_capabilities(cfg)
        except modules.ModuleError:
            return False
        if capability not in caps:
            return False
        if draining and not during_drain:
            return False
        return True
    from ...enterprise.store.errors import StoreBusy

    try:
        require_capability(capability, during_drain=during_drain)
        return True
    except StoreBusy:       # not "disabled": the caller says to try again
        raise
    except modules.ModuleError:
        return False


@contextlib.contextmanager
def _end_refusals():
    """Say why a drain stays, with the way on, at either check: the one before the change and the one inside the save."""
    from ... import modules

    try:
        yield
    except modules.DrainError as exc:
        if exc.stage == "unknown":
            raise modules.DrainError("the drain cannot be ended: the database could not be asked about open work",
                                     "unknown") from exc
        raise modules.DrainError(
            "the drain cannot be ended yet: a run, command or material reservation is open, a recovery hold is set, "
            "or closing job intake is not confirmed. Finish or reconcile the open work under Production; clear a "
            "recovery hold with: sudo spoolwarden print-management admission-anchor --clear-recovery-hold "
            "--evidence TEXT; otherwise run sudo spoolwarden print-management drain again", "pending") from exc


def check_drain_may_end(cfg, *, from_helper: bool = False) -> None:
    """The one rule for ending a drain, for every writer of `print_management.draining`; raises with the reason. Print
    management is on and approved on this host, and, as for a switch-off, intake is closed, no recovery hold is set and
    no run, command or reservation is open. `cfg` is the saved settings, the drain still set or not."""
    from ... import modules

    if demo.is_on():
        raise modules.ModuleError("print management is unavailable")
    if not _enabled(cfg):
        raise modules.ModuleError("print management is switched off; switch it on first: "
                                  "sudo spoolwarden features on print_management")
    if config.print_management_activation() in (None, b"release-approved\n"):
        raise modules.ModuleError("print management has no active local policy")
    ended = {**cfg, "print_management": {**cfg.get("print_management", {}), "draining": False}}
    with _end_refusals():
        validate_transition(cfg, ended, from_helper=from_helper)


def end_drain(*, from_helper: bool = False) -> bool:
    """Clear the saved drain; False when none is set. Intake stays closed."""
    with config._save_lock(config.paths().etc):
        cfg = config.load_raw()
        check_drain_may_end(cfg, from_helper=from_helper)
        if not _options(cfg)[1]:
            return False
        cfg["print_management"]["draining"] = False
        with _end_refusals():
            config.save(cfg, from_helper=from_helper)
    return True


def status():
    """Return public-safe availability without exposing printer or job details."""
    cfg = require_capability("core", during_drain=True)
    profile, draining = _options(cfg)
    return {"state": "DRAINING" if draining else "ENABLED/DISARMED", "profile": profile,
            "capabilities": sorted(_effective_capabilities(cfg)), "family_modules": sorted(n for n in ("printers", "klipper") if cfg["modules"].get(n) is True)}


def validate_transition(before, after, *, from_helper: bool = False):
    """Keep observation resources until durable work is fenced and resolved."""
    from ... import modules
    from ...enterprise import store

    old = modules.enabled(before)
    new = modules.enabled(after)
    if "print_management" in new:
        validate_config(after)
    if "print_management" not in old:
        return
    old_caps = _effective_capabilities(before)
    _, draining = _options(before)
    new_caps = _effective_capabilities(after) if "print_management" in new else None
    _, next_drain = _options(after) if "print_management" in new else (None, False)
    removed = (old - new) & {"print_management", "enterprise", "server", "printers", "klipper"}
    if not removed and not (draining and not next_drain) and (
        new_caps is not None and old_caps <= new_caps
    ):
        return
    if not draining:
        raise modules.DrainError("print management needs draining first: sudo spoolwarden print-management drain", "needed")
    try:
        if from_helper:
            from ...enterprise.auth import helper_client

            helper_client.require_root("Print Management helper drain check")
        cleared = _store_reader().production_drain_clear()
    except store.StoreError as exc:
        raise modules.DrainError("cannot verify the print management drain", "unknown") from exc
    if not cleared:
        raise modules.DrainError(
            "print management has unresolved work or an unconfirmed drain: finish or reconcile the open print runs under "
            "Production, or run sudo spoolwarden print-management drain again, then retry", "pending")
