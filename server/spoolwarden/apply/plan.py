"""Pure apply planner: config.json -> ordered install actions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .. import config, hostlayout, modules, remote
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


def _library_missing() -> bool:
    from .. import datastore_mode, library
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


def _api_clients():
    """Plan the listener even on first install, before the Hub has written its mode record."""
    from .. import inventory_api_clients

    return inventory_api_clients.read_for_install()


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
    listener_install, listener_start = (takeover.listener_actions(cfg, _api_clients()) if "server" in on else ([], []))
    if native_inventory:
        # Both files are made before the unit exists; an existing file is never touched, and no lease is taken.
        acts += [A("user", "spoolwarden-inventory"), A("native_init", str(native_store)),
                 A("native_meta_init", str(native_store.with_name("inventory-meta.db"))),
                 A("install_unit", NATIVE_UNIT)]
    if listener_install:
        acts.extend(listener_install)
    else:
        acts.append(A("disable", takeover.UNIT))
    if not native_inventory:
        acts.append(A("disable", NATIVE_UNIT))
    if "enterprise" in on:
        acts.append(A("enterprise_db_prep"))
    full = _uniq(p for n in MODULES if n in on for p in MODULES[n].apt)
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
    acts.append(A("datastore_recompute"))
    # LDAP egress reads the remote database address published after the guarded helper check.
    acts.append(A("enterprise_egress_dropin", "on" if "enterprise" in on else "off"))
    acts.append(A("daemon_reload"))
    acts.append(A("datastore_check_enable"))     # enabled before any writer unit is (re)started

    # Phase 2: start things, the inventory first.
    if native_inventory:
        acts += [A("enable", NATIVE_UNIT), A("wait_http", NATIVE_URL + "/api/v1/info"),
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
    if "library" in on and _library_missing():
        acts.append(A("library_fetch"))      # switching the library on downloads it (never fatal)
    if "presets" in on:
        acts.append(A("first_build"))
    return acts

