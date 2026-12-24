"""Pure apply planner: config.json -> ordered install actions."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from .. import config, datastore_mode, hostlayout, modules, pg_release, remote
from ..backup.policy import native_db
from ..core.hooks import get_providers
from ..inventory_backends import NATIVE_UNIT, NATIVE_URL
from .. import moonraker_takeover as takeover
from ..modules import MODULES
from ..station import voice
from .station_sync import _resolve_all, default_resolve, station_dropin
from .systemd_units import (
    DROPIN,
    OLD_UDEV_RULE,
    SETUP_TMPFILES,
    SETUP_TMPFILES_TEXT,
    STATION_UNIT,
    UDEV_RULE,
    UDEV_TEXT,
    WEB_UNIT,
    _uniq,
    _unit_files,
)

@dataclass(frozen=True)
class Action:
    kind: str
    arg: str | tuple = ""


NATIVE_INFO = NATIVE_URL + "/api/v1/info"  # Only this readiness probe reads the native inventory.
# Apply operations that depend on retired local stores once PostgreSQL is authoritative and have no PostgreSQL path.
# The listener (I06), the library (C09-C11) and web_state (C17) run from PostgreSQL there (T04-3).
ENTERPRISE_PG_SKIPS = {
    "native_init": "I01",
    "native_meta_init": "I02",
    "ensure_fields": "I01",     # the service's start adds them, after an update's maintenance window
    "import_from_files": "O01",
}
LISTENER_SOURCE = Action("listener_source", "postgresql")   # marks a plan whose listener actions were made from PostgreSQL (I06)


def log_retired_store(kind: str) -> None:
    logging.getLogger(__name__).info("Skipping %s because ENTERPRISE_PG retired local store %s",
                                     kind, ENTERPRISE_PG_SKIPS[kind])


def _listener_action(a: Action) -> bool:
    if a.kind in ("install_unit", "enable", "disable"):
        return a.arg == takeover.UNIT
    if a.kind in ("install_file", "remove_file"):
        return (a.arg[0] if a.kind == "install_file" else a.arg) in (takeover.DROPIN, str(takeover.POLICY))
    return a.kind == "wait_http" and a.arg == takeover.URL + takeover.READY


BOUND_MODULES = frozenset({"backup", "enterprise"})    # planned as on in ENTERPRISE_PG, whatever the settings say


def bound_actions(actions: list[Action]) -> list[Action]:
    """Keep unit management but leave retired stores untouched. Listener actions are kept only when the plan made them
    from PostgreSQL (LISTENER_SOURCE): a plan made from the local client file before the cutover would install a
    drop-in that hands the listener a retired file, so its listener actions are left out and the listener stays as it is."""
    from_database = LISTENER_SOURCE in actions
    kept = []
    for action in actions:
        if _listener_action(action) and not from_database:
            logging.getLogger(__name__).info("Skipping the listener actions planned from the local client list (I06); "
                                             "the next apply plans them from PostgreSQL")
        elif action.kind in ("native_init", "native_meta_init", "ensure_fields"):
            log_retired_store(action.kind)
        else:
            kept.append(action)
    return kept


def _library_missing() -> bool:
    from .. import library
    try:
        return library.load().source == "none"
    except datastore_mode.DatastoreRefused as exc:
        if exc.reason == "record_missing":
            try:
                datastore_mode.record_path().lstat()
            except FileNotFoundError:
                return False  # First install writes the record later. Leave the optional fetch to the timer.
            except OSError:
                pass  # An unreadable record is not a fresh install.
        raise
    except Exception:  # noqa: BLE001 - an unreadable state must not stop apply; the timer tries again
        return False


def _library_missing_database() -> bool:
    """ENTERPRISE_PG: whether no library version is downloaded (C09/C10 rows, read by root's helper role). A database
    that does not answer raises (moved_store.Unreachable): it never reads as "missing" or "present"."""
    from .. import library

    return library.load().source == "none"


def _api_clients():
    """Plan the listener even on first install, before the Hub has written its mode record."""
    from .. import inventory_api_clients

    return inventory_api_clients.read_for_install()


def _api_clients_database():
    """ENTERPRISE_PG: the client list (I06) from ops.api_client_list, read by root's helper role (helper_r). A list
    that cannot be read raises (OSError, ClientsError): an empty one would switch the listener off."""
    from .. import inventory_api_clients

    return inventory_api_clients.load()


def plan(cfg: dict, *, resolve: Callable[[str], list[str]] = default_resolve,
         subnets: Callable[[], list[str] | None] | None = None) -> list[Action]:
    modules.validate(cfg)
    on = modules.enabled(cfg)
    # Resolve first: a failure must stop everything before any action is returned.
    addrs = _resolve_all(cfg, resolve) if "station" in on else []

    A = Action
    # The database mode record first: written by the root rules when absent, before native_init starts
    # the inventory service as its own user, which reads it. An Action, never work in plan(): previews call plan().
    acts: list[Action] = [A("datastore_record")]
    native_inventory = cfg.get("inventory_backend") == "native"
    native_store = native_db()  # the store; the meta file sits beside it
    # The printer listener is on when either list has entries: Klipper printers (the policy) or D12 API clients (3.3).
    recorded = datastore_mode.read_mode()   # the record as this plan finds it
    bound = recorded.mode == datastore_mode.ENTERPRISE_PG
    if bound:   # D184 Q4 A: the database's units and the backup timer stay; only the user features follow the flag
        on = on | BOUND_MODULES
    listener_install, listener_start = [], []
    if "server" in on:
        clients = _api_clients_database() if bound else _api_clients()
        listener_install, listener_start = takeover.listener_actions(cfg, clients)
    if native_inventory:
        # Both files are made before the unit exists; an existing file is never touched, and no lease is taken.
        acts += [A("user", "spoolwarden-inventory"), A("native_init", str(native_store)),
                 A("native_meta_init", str(native_store.with_name("inventory-meta.db"))),
                 A("install_unit", NATIVE_UNIT)]
    if bound:
        acts.append(LISTENER_SOURCE)
    if listener_install:
        acts.extend(listener_install)
    else:
        acts.append(A("disable", takeover.UNIT))
        if bound:   # no drop-in may name a policy generation nobody serves: /api/ready would wait for it
            acts.append(A("remove_file", takeover.DROPIN))
    if not native_inventory:
        acts.append(A("disable", NATIVE_UNIT))
    if "enterprise" in on:
        acts.append(A("enterprise_db_prep"))
    versioned: tuple[str, ...] = ()  # Enterprise's packages whose names carry the PostgreSQL version
    if "enterprise" in on:   # none when it is unknown: enterprise_db_prep refuses before anything is installed
        versioned = pg_release.packages(pg_release.package_major())
    full = _uniq(p for n in MODULES if n in on
                 for p in (*(versioned if n == "enterprise" else ()), *MODULES[n].apt))
    acts += [A("apt", pkg) for pkg in full]
    # --no-install-recommends packages; one another module installs in full is left to that install
    acts += [A("apt_lean", pkg) for pkg in _uniq(p for n in MODULES if n in on for p in MODULES[n].apt_lean)
             if pkg not in full]

    # Phase 1: users, files and unit files; nothing is enabled until daemon_reload.
    if "server" in on:
        acts += [A("install_unit", u) for unit in MODULES["server"].units for u in _unit_files(unit)]
        acts.append(A("server_setup", "key" if "ai_intake" in on else ""))
        acts.append(A("reader_fw"))
        acts += [A("install_file", (SETUP_TMPFILES, SETUP_TMPFILES_TEXT, "0644", "root:root")),
                 A("tmpfiles", SETUP_TMPFILES)]
    for name in ("presets", "library", "backup", "updates", "enterprise"):
        if name in on:
            for unit in MODULES[name].units:
                acts += [A("install_unit", u) for u in _unit_files(unit)]
    for unit in get_providers().network_policy.extra_units():
        acts += [A("install_unit", u) for u in _unit_files(unit)]
    if "web" in on:
        # its own user (never in the filament-kit group) and exactly the files it needs (web_access.py)
        acts += [A("user", config.WEB_USER), A("install_unit", WEB_UNIT), A("web_state")]
    rs = remote.settings(cfg) if "remote" in on else None
    if rs:
        acts.append(A("remote_install", rs["hostname"]))
        if rs["window"]:
            acts.append(A("install_file", (remote.TIMER_DROPIN, remote.timer_dropin(rs["window"]),
                                           "0644", "root:root")))
        else:
            acts.append(A("remote_unpin"))  # a window set earlier is removed with the setting
    if "station" in on:
        acts += [
            A("user", ("filament-kit-station", "dialout,audio,video")),
            A("station_pairing_owner"),
            A("remove_file", OLD_UDEV_RULE),
            A("install_file", (UDEV_RULE, UDEV_TEXT, "0644", "root:root")),
            A("udev_reload"),
            A("remove_pkg", "brltty"),
            A("disable_ext", "ModemManager"),
            A("mask_sleep"),
            A("alsa_unmute"),
            A("install_file", (DROPIN, station_dropin(cfg, addrs, subnets=subnets), "0644", "root:root")),
            A("install_unit", STATION_UNIT),
            *[A("install_unit", u) for u in _unit_files("filament-kit-station-pair.path")],
            *[A("install_unit", u) for u in _unit_files(hostlayout.STATION_OTA_PATH)],
        ]
        st = config._merge(config.DEFAULTS["station"], cfg.get("station") or {})
        if st.get("speech") and st.get("tts") != "espeak":  # Piper and its voice (station.voice, else the default)
            acts.append(A("station_voice", st.get("voice") or voice.DEFAULT))
    # An opt-in module nobody ever configured is not mentioned (the legacy plan stays as it was).
    configured = cfg.get("modules") or {}
    for name, mod in MODULES.items():
        if name not in on and (name not in modules.OPT_IN or name in configured):
            for unit in mod.units:
                acts += [A("disable", u) for u in _unit_files(unit)]
    # Remote off: remove the router route this kit made; nginx, certbot and other routes stay.
    if "remote" not in on and "remote" in configured:
        acts.append(A("remote_off", remote.route_name(cfg)))
        acts.append(A("remote_unpin"))  # the certbot timer window it set goes too: certbot is back on its own schedule
    if "enterprise" in on:
        acts.append(A("enterprise_deps"))
        acts.append(A("enterprise_key_mode"))
        acts.append(A("enterprise_db", "on"))
    elif "enterprise" in configured:
        acts.append(A("enterprise_db", "off"))
    # After enterprise_db (which writes or keeps database.xml) and before any writer unit is enabled or restarted:
    # HOME <-> LEGACY_SPLIT follows database.xml; MIGRATING, ENTERPRISE_PG and RECOVERY_REQUIRED are never changed.
    # The boot check's unit: every writer unit wants it, so it is installed whatever the modules are.
    acts.append(A("install_unit", hostlayout.DATASTORE_CHECK_UNIT))
    acts += [A("install_unit", u) for u in _unit_files(hostlayout.ARCHIVE_EXPIRE_TIMER)]
    acts.append(A("datastore_recompute"))
    # LDAP egress reads the remote database address published after the guarded helper check.
    acts.append(A("enterprise_egress_dropin", "on" if "enterprise" in on else "off"))
    acts.append(A("daemon_reload"))
    acts.append(A("datastore_check_enable"))     # enabled before any writer unit is (re)started
    if "enterprise" in on and (recorded.mode == datastore_mode.HOME or recorded.reason == "record_missing"):
        # T07-8, plan 5.2: an Enterprise enable on a HOME Hub or a first install activates in this apply when no store
        # holds user data; the executor checks the rest under the lock. Never with Enterprise off, never for a split Hub.
        acts.append(A("datastore_activate_fresh"))
    acts.append(A("enable", hostlayout.ARCHIVE_EXPIRE_TIMER))     # the 90 days of a conversion's archive (T07-2)

    # Phase 2: start things, the inventory first.
    if native_inventory:
        acts += [A("enable", NATIVE_UNIT), A("wait_http", NATIVE_INFO),
                 A("retire_spoolman", "spoolman.service")]  # the installer's own program and unit, marker-verified
    acts += listener_start
    if "server" in on:
        acts.append(A("ensure_fields"))
        acts.append(A("enable", "filament-kit.service"))
        acts.append(A("enable", "filament-kit-setup.socket"))
    for name in ("presets", "library", "backup", "updates", "enterprise"):
        if name in on:
            acts += [A("enable", u) for u in MODULES[name].units]
    if "web" in on:
        acts.append(A("enable", WEB_UNIT))
    if rs:
        acts.append(A("enable", "nginx.service"))
        if rs["window"]:
            acts.append(A("enable", "certbot.timer"))
        acts.append(A("remote_route", (rs["route"], rs["port"])))
    if "station" in on:
        acts.append(A("enable", STATION_UNIT))
        acts.append(A("enable", "filament-kit-station-pair.path"))
        acts.append(A("enable", hostlayout.STATION_OTA_PATH))
    if rs:  # last, so the rules are the final thing on screen before the closing line
        acts.append(A("remote_print", (rs["hostname"], rs["route"], rs["window"] or "", tuple(rs["lan"]))))
    if "library" in on and (_library_missing_database() if bound else _library_missing()):
        acts.append(A("library_fetch"))      # switching the library on downloads it (never fatal)
    if "presets" in on:
        acts.append(A("first_build"))
    return bound_actions(acts) if bound else acts

