"""Apply planner and executor (spec section 4): config.json -> ordered install actions -> a system.

Pure: `plan()` touches no system (name resolution goes through an injectable
callable), so tests check every mode change without root. `execute()` runs the
actions: commands go through an injectable `run`, files are written under
`root`, so tests run it against a fake and a temporary directory. Nothing here
ever deletes data.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config, demo, firstrun, hubport, modules, pairing, remote, secret_input
from .station import voice
from .modules import MODULES, ModuleError

SPOOLMAN_INFO = "http://127.0.0.1:7912/api/v1/info"
STATION_UNIT = "filament-kit-station.service"
WEB_UNIT = "filament-kit-web.service"
# the setup page's run folder exists from boot (the helper socket and the apply log live there), 750 root:filament-kit
SETUP_TMPFILES = "/etc/tmpfiles.d/filament-kit-setup.conf"
SETUP_TMPFILES_TEXT = "d /run/filament-kit-setup 0750 root filament-kit -\n"
DROPIN = "/etc/systemd/system/filament-kit-station.service.d/kit.conf"
SPOOLMAN_DROPIN = "/etc/systemd/system/spoolman.service.d/kit.conf"
ENTERPRISE_EGRESS_DROPIN = "/etc/systemd/system/filament-kit.service.d/20-enterprise-egress.conf"
# the root LDAP sync unit (filament-kit-ldap-sync.service): the directory's addresses only (I8)
LDAP_SYNC_EGRESS_DROPIN = "/etc/systemd/system/filament-kit-ldap-sync.service.d/20-enterprise-egress.conf"
# I13 (F-052): every unit that reads or writes enterprise secrets loads the master key as the encrypted credential
# (enterprise/secrets_store.py) through this drop-in; the backup unit no longer reads the master key (design §11.1),
# and the root command line decrypts it itself (systemd-creds)
ENTERPRISE_KEY_UNITS = ("filament-kit.service", "filament-kit-setup@.service", "filament-kit-setup-job@.service")
_RETIRED_ENTERPRISE_KEY_UNITS = ("filament-kit-backup.service",)
ENTERPRISE_KEY_DROPIN = "/etc/systemd/system/{unit}.d/30-enterprise-master-key.conf"
ENTERPRISE_DB_UNITS = ("filament-kit.service", "filament-kit-web.service", "filament-kit-setup@.service")
ENTERPRISE_DB_DROPIN = "/etc/systemd/system/{unit}.d/40-enterprise-db.conf"
ENTERPRISE_DB_REMOTE_DROPIN = "/etc/systemd/system/{unit}.d/41-enterprise-db-remote.conf"
POSTGRES_CORE_DROPIN = "/etc/systemd/system/postgresql@{major}-spoolwarden.service.d/40-spoolwarden.conf"
_ENTERPRISE_EGRESS_TOGGLES = ("oidc_sso", "acme_enabled", "ldap_sso", "siem_forwarding")
# station.page_from: which addresses the station's unit admits for its page, besides station.allow
PAGE_FROM = ("home", "subnets", "allowed")
LOOPBACK_RANGES = ("127.0.0.0/8", "::1/128")
HOME_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10",
               *LOOPBACK_RANGES)
PAGE_MARK = "# page_from="      # the drop-in says which value wrote it: an older drop-in has no such line
PAGE_UNREAD = "(the subnets could not be read)"
TEXT_PAGE_NOW_HOME = ("Weigh Station: its page now opens from computers on your home network; its data still answers "
                      "only the Hub and a browser the Hub has let in. To keep it to the allow-list: "
                      "sudo spoolwarden config set station.page_from allowed")
TEXT_PAGE_UNREAD = ("Weigh Station: the subnets of this machine could not be read, so its page opens from the home "
                    "network ranges, as for station.page_from home.")
# udev applies rules in file-name order and the last GROUP= wins: the name sorts after the ops station's
# 99-intake-station.rules (C-I1). OLD_UDEV_RULE is the kit's name before that; apply removes it.
UDEV_RULE = "/etc/udev/rules.d/99-zz-filament-kit-station.rules"
OLD_UDEV_RULE = "/etc/udev/rules.d/99-filament-kit-station.rules"
UDEV_TEXT = (
    "# DYMO scale: let the station user read it without being root\n"
    'SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0922", GROUP="filament-kit-station", MODE="0640"\n'
)
# A timer/path unit starts its companion service; both files must be installed.
_COMPANION = {
    "filament-kit-build.path": "filament-kit-build.service",
    "filament-kit-library.timer": "filament-kit-library.service",
    "filament-kit-backup.timer": "filament-kit-backup.service",
    "filament-kit-update.timer": "filament-kit-update.service",
    # Enterprise: the egress drop-in rewritten hourly from the endpoints' current addresses (refresh_enterprise_egress)
    "filament-kit-egress.timer": "filament-kit-egress.service",
    # Enterprise: database maintenance every 15 minutes (spool drain, partitions, retention, cleanup, drill)
    "filament-kit-db-maint.timer": "filament-kit-db-maint.service",
    # Enterprise: the hourly LDAP sync pass, as root (account changes are the helper role's, not the kit service's)
    "filament-kit-ldap-sync.timer": "filament-kit-ldap-sync.service",
    # reverse pairing: the root side that saves a pairing the station received
    "filament-kit-station-pair.path": "filament-kit-station-pair.service",
    # the setup page's root helper: one instance per request, and the page's background jobs
    "filament-kit-setup.socket": ("filament-kit-setup@.service", "filament-kit-setup-job@.service"),
}


@dataclass(frozen=True)
class Action:
    kind: str
    arg: str | tuple = ""


def default_resolve(host: str) -> list[str]:
    """Addresses for `host`; literal IPs are kept as they are."""
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    out: list[str] = []
    for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        addr = info[4][0].split("%")[0]
        if addr not in out:
            out.append(addr)
    return out


def _uniq(items) -> list[str]:
    out: list[str] = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def _env_assign(a: str) -> str:
    """systemd splits Environment= on spaces; quote a whole assignment that has any."""
    if "\n" in a or "\r" in a:
        raise ModuleError(f"a line break in a station setting ({a.split('=')[0]}); fix: put the value on one line")
    a = a.replace("%", "%%")  # systemd expands %-specifiers in Environment=
    if any(c in a for c in ' 	"'):
        return '"' + a.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return a


def _voice_path(name: str | None) -> str:
    """The Piper model the station loads: station.voice from the voice table (station/voice.py), else its DEFAULT."""
    try:
        return voice.model_path(config.paths().opt.as_posix() + "/resources/voice", name)
    except ValueError as e:
        raise ModuleError(f"station.voice: {e}; fix: pick one of those, or unset it for the default") from None


def paired_server_ips() -> list[str]:
    """The kit server's addresses from the station's pairing file (`spoolwarden station pair`), or [] (not paired,
    unreadable). Only literal IP addresses: they go into the unit's IPAddressAllow."""
    from .station import server_api
    try:
        ips = server_api.read_server().get("ips") or []
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for ip in ips if isinstance(ips, list) else []:
        try:
            out.append(str(ipaddress.ip_address(str(ip))))
        except ValueError:
            continue
    return out


def spoolman_allow(cfg: dict) -> list[str]:
    """The networks that may reach the spoolman module's listener: `spoolman.allow` (a list of networks, for a Docker,
    Tailscale or other range), else `web.lan`. Refuses a bad entry, and "every address": the listener has no sign-in."""
    own = (cfg.get("spoolman") or {}).get("allow")
    nets = own if own is not None else config._merge(config.DEFAULTS["web"], cfg.get("web") or {}).get("lan")
    key = "spoolman.allow" if own is not None else "web.lan"
    if not isinstance(nets, list):
        raise modules.ModuleError(f"{key} must be a list of networks")
    out = []
    for n in nets:
        try:
            net = ipaddress.ip_network(str(n).strip(), strict=False)
        except ValueError:
            raise modules.ModuleError(f"{key}: {n!r} is not a network") from None
        if net.prefixlen == 0:
            raise modules.ModuleError(f"{key}: {n!r} is every address; the listener has no sign-in")
        out.append(str(net))
    return _uniq(out)


# spoolman.host: the address Spoolman listens on. The default (every address) is the one place to change if it ever
# changes: printers and other machines reach port 7912 today. 127.0.0.1 keeps it to this machine.
SPOOLMAN_HOST_DEFAULT = "0.0.0.0"
# the one value that keeps Spoolman to this machine: apply accepts only it besides the default, and the status warning
# (spoolman_open) treats only it as closed, read back from the unit apply wrote (spoolman_bind)
SPOOLMAN_LOCAL_HOST = "127.0.0.1"
SPOOLMAN_HOSTS = (SPOOLMAN_HOST_DEFAULT, SPOOLMAN_LOCAL_HOST)
SPOOLMAN_EXEC = "/opt/spoolman/venv/bin/python -m uvicorn spoolman.main:app --host {host} --port 7912"
UNIT_ROOT = Path("/")       # where spoolman_bind reads the unit files (tests point it at a folder)


def spoolman_host(cfg: dict) -> str:
    """`spoolman.host`, else SPOOLMAN_HOST_DEFAULT; refuses any other value (the Hub calls Spoolman on 127.0.0.1)."""
    host = (cfg.get("spoolman") or {}).get("host")
    if host is None:
        return SPOOLMAN_HOST_DEFAULT
    if host not in SPOOLMAN_HOSTS:
        raise modules.ModuleError(f"spoolman.host: {host!r} is not one of {', '.join(SPOOLMAN_HOSTS)} "
                                  "(0.0.0.0: every address; 127.0.0.1: this machine only)")
    return host


def _spoolman_local(cfg: dict) -> bool:
    """spoolman.host keeps Spoolman to this machine."""
    return (cfg.get("spoolman") or {}).get("host") == SPOOLMAN_LOCAL_HOST


def spoolman_bind() -> str:
    """The address Spoolman listens on as its unit stands now: the --host of the last ExecStart in the kit's drop-in
    (what apply wrote), else the unit's own 0.0.0.0. Not the setting: a value apply refused, or one not applied yet,
    does not count."""
    text = _read_text(_under(UNIT_ROOT, SPOOLMAN_DROPIN)) or ""
    starts = [ln[len("ExecStart="):] for ln in text.splitlines() if ln.startswith("ExecStart=")]
    found = re.search(r"--host (\S+)", starts[-1]) if starts and starts[-1] else None
    return found[1] if found else SPOOLMAN_HOST_DEFAULT


def spoolman_open() -> bool:
    """Spoolman answers beyond this machine: the status warning's one rule."""
    return spoolman_bind() != SPOOLMAN_LOCAL_HOST


def spoolman_dropin(cfg: dict) -> str:
    """Spoolman's listener has no sign-in, so the unit answers only these. The same rule covers what Spoolman sends, so
    its external filament database (not used by the kit) needs its address in `spoolman.allow`. A spoolman.host other
    than the unit's own 0.0.0.0 replaces the unit's listen address."""
    text = f"[Service]\nIPAddressDeny=any\nIPAddressAllow={' '.join(['localhost', *spoolman_allow(cfg)])}\n"
    host = spoolman_host(cfg)
    if host != SPOOLMAN_HOST_DEFAULT:
        text += f"Environment=SPOOLMAN_HOST={host}\nExecStart=\nExecStart={SPOOLMAN_EXEC.format(host=host)}\n"
    _check_unit_text(text)
    return text


def _volume(v) -> int:
    """The speaker volume as an int clamped to 0-100: an int, or a float with an integer value; 50 for anything else
    (a bool included)."""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int):
        return 50
    return max(0, min(100, v))


def _panel_link(st: dict) -> str:
    """station.panel_link: `usb` or `wifi`; anything else stops the apply, as a bad page_from does."""
    v = st.get("panel_link", "usb")
    if v not in config.PANEL_LINKS:
        raise ModuleError(f"station.panel_link is {v!r}; fix: use one of {', '.join(config.PANEL_LINKS)}")
    return v


def _panel_port(st: dict) -> int:
    """station.panel_port: the Wi-Fi listener's port, 1 to 65535."""
    v = st.get("panel_port", 5004)
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 65535:
        raise ModuleError(f"station.panel_port is {v!r}; fix: use a port from 1 to 65535")
    return v


def own_subnets(*, run=subprocess.run) -> list[str] | None:
    """The subnets this machine's own interfaces are on (global scope, loopback left out), read with `ip -j addr`, or
    None when they cannot be read (no `ip`, no output, nothing found)."""
    try:
        data = json.loads(run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=10, check=True,
                              stdin=subprocess.DEVNULL).stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    nets: list[str] = []
    for ifc in data if isinstance(data, list) else []:
        if not isinstance(ifc, dict) or "LOOPBACK" in (ifc.get("flags") or []):
            continue
        for ai in ifc.get("addr_info") or []:
            if not isinstance(ai, dict) or ai.get("scope") != "global":
                continue
            try:
                nets.append(str(ipaddress.ip_interface(f"{ai['local']}/{ai['prefixlen']}").network))
            except (KeyError, ValueError):
                continue
    return _uniq(nets) or None


def page_ranges(cfg: dict, subnets: Callable[[], list[str] | None] | None = None) -> tuple[str, list[str]]:
    """(the value as the drop-in records it, the ranges besides station.allow) for station.page_from: `home`, the
    private and link-local ranges; `subnets`, this machine's own (home's when they cannot be read); `allowed`, none."""
    mode = config._merge(config.DEFAULTS["station"], cfg.get("station") or {}).get("page_from")
    if mode not in PAGE_FROM:
        raise ModuleError(f"station.page_from is {mode!r}; fix: use one of {', '.join(PAGE_FROM)}")
    if mode == "allowed":
        return mode, []
    if mode == "subnets":
        found = (subnets or own_subnets)()
        if found:
            return mode, _uniq([*found, *LOOPBACK_RANGES])
        return f"home {PAGE_UNREAD}", list(HOME_RANGES)
    return mode, list(HOME_RANGES)


def station_dropin(cfg: dict, addresses: list[str], *, subnets: Callable[[], list[str] | None] | None = None) -> str:
    """Text of the station drop-in (spec section 5); `addresses` are already resolved. The unit denies every
    address but these, so the paired server's addresses (its LAN IPs in an all-in-one) are let through too: the
    flow calls the server there. Besides them it admits what station.page_from says (`page_ranges`): the page opens
    from the home network unless the owner narrows it."""
    st = config._merge(config.DEFAULTS["station"], cfg.get("station") or {})
    if _panel_link(st) == "wifi" and _panel_port(st) == int(st["port"]):
        raise ModuleError("station.panel_port is the station's own port; fix: use another port for the panel")
    mark, ranges = page_ranges(cfg, subnets)
    allow = _uniq(["127.0.0.1", *addresses])
    env = [f"STATION_ALLOW={' '.join(allow)}",
           f"STATION_PAGE_FROM={st['page_from']}",
           f"STATION_PAGE_RANGES={' '.join(ranges)}",
           f"STATION_PORT={int(st['port'])}",
           f"NFC_DEVICE={st['nfc_device']}",
           f"STATION_BEEP={1 if st['beep'] else 0}",
           f"STATION_SPEECH={1 if st['speech'] else 0}",
           f"STATION_TTS={st['tts']}",
           f"STATION_PIPER_VOICE={_voice_path(st.get('voice'))}",
           f"STATION_CAMERA={st['camera']}",
           f"STATION_PANEL_FW={config.paths().opt.as_posix()}/resources/panel/intake-panel.bin",
           f"STATION_PANEL_FLASH={1 if st['panel_flash'] else 0}",
           f"STATION_PANEL_SWAP={1 if st.get('panel_swap') else 0}",
           f"STATION_SPEAKER_VOLUME={_volume(st.get('speaker_volume', 50))}",
           f"STATION_PANEL_LINK={_panel_link(st)}",
           f"STATION_PANEL_PORT={_panel_port(st)}"]
    if st.get("beep_device"):
        env.append(f"STATION_BEEP_DEVICE={st['beep_device']}")
    server = next((h for h in st.get("allow") or [] if h), None)
    if server:          # the station asks this server to pair it (station/pair_request.py), as typed
        env += [f"STATION_SERVER={server}", f"STATION_SERVER_PORT={int(cfg.get('port', 8710))}"]
    env_line = "Environment=" + " ".join(_env_assign(e) for e in env)
    # a Wi-Fi panel dials in from a DHCP address on the home network: no single address is pinned, the token and the pinned
    # certificate are the gate. Written here, by root at set-up, from the config; `panel-wifi --off` turns it off again.
    wifi = [*HOME_RANGES] if _panel_link(st) == "wifi" else []
    ip_allow = " ".join(["localhost", *_uniq([*ranges, *wifi, *addresses, *paired_server_ips()])])
    # a port below 1024 (a new station on 443): the unit's empty capability sets get exactly CAP_NET_BIND_SERVICE
    return (f"[Service]\n{env_line}\n{PAGE_MARK}{mark}\nIPAddressAllow={ip_allow}\n"
            f"{hubport.capability_lines(min(int(st['port']), _panel_port(st)) if _panel_link(st) == 'wifi' else st['port'])}")


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None


def _dropin_says(old: str | None, new: str) -> None:
    """What the apply tells about a station drop-in it has just changed (never said twice: the drop-in carries its
    page_from line). `old` is None for a new install: nothing was open before, so nothing changed for anyone."""
    if old == new:
        return
    if PAGE_UNREAD in new:
        print(TEXT_PAGE_UNREAD)
    if old is not None and PAGE_MARK not in old and f"{PAGE_MARK}allowed\n" not in new:
        print(TEXT_PAGE_NOW_HOME)


def _resolve_all(cfg: dict, resolve: Callable[[str], list[str]]) -> list[str]:
    st = config._merge(config.DEFAULTS["station"], cfg.get("station") or {})
    addrs: list[str] = []
    for host in st.get("allow") or []:
        try:
            found = resolve(host)
        except (OSError, UnicodeError) as e:  # a malformed name ('a..b') fails in the idna codec
            raise ModuleError(
                f"cannot resolve station.allow host {host!r} ({e}); "
                "fix: check the name, or use the server's IP address") from e
        if not found:
            raise ModuleError(
                f"station.allow host {host!r} resolved to no address; "
                "fix: check the name, or use the server's IP address")
        addrs += found
    return _uniq(addrs)


def _unit_files(unit: str) -> list[str]:
    extra = _COMPANION.get(unit, ())
    return [unit, *((extra,) if isinstance(extra, str) else extra)]


def _library_missing() -> bool:
    from . import library
    try:
        return library.load().source == "none"
    except Exception:  # noqa: BLE001 - an unreadable state must not stop apply; the timer tries again
        return False


def plan(cfg: dict, *, resolve: Callable[[str], list[str]] = default_resolve,
         subnets: Callable[[], list[str] | None] | None = None) -> list[Action]:
    modules.validate(cfg)
    on = modules.enabled(cfg)
    # Resolve first: a failure must stop everything before any action is returned.
    addrs = _resolve_all(cfg, resolve) if "station" in on else []

    A = Action
    acts: list[Action] = []
    if "enterprise" in on:
        acts.append(A("enterprise_db_prep"))
    full = _uniq(p for n in MODULES if n in on for p in MODULES[n].apt)
    acts += [A("apt", pkg) for pkg in full]
    # --no-install-recommends packages; one another module installs in full is left to that install
    acts += [A("apt_lean", pkg) for pkg in _uniq(p for n in MODULES if n in on for p in MODULES[n].apt_lean)
             if pkg not in full]

    # Phase 1: users, files and unit files; nothing is enabled until daemon_reload.
    if "spoolman" in on:
        acts += [A("user", "spoolman"), A("spoolman_fetch"), A("spoolman_allow", spoolman_dropin(cfg))]
    if "server" in on:
        acts += [A("install_unit", u) for unit in MODULES["server"].units for u in _unit_files(unit)]
        acts.append(A("server_setup", "key" if "ai_intake" in on else ""))
        acts += [A("install_file", (SETUP_TMPFILES, SETUP_TMPFILES_TEXT, "0644", "root:root")),
                 A("tmpfiles", SETUP_TMPFILES)]
    for name in ("presets", "library", "backup", "updates", "enterprise"):
        if name in on:
            for unit in MODULES[name].units:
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
    if "enterprise" in on:
        acts.append(A("enterprise_deps"))
        acts.append(A("enterprise_key_mode"))
        acts.append(A("enterprise_db", "on"))
    elif "enterprise" in configured:
        acts.append(A("enterprise_db", "off"))
    acts.append(A("enterprise_egress_dropin", "on" if "enterprise" in on else "off"))
    acts.append(A("daemon_reload"))

    # Phase 2: start things, Spoolman first.
    if "spoolman" in on:
        acts += [A("enable", "spoolman.service"), A("wait_http", SPOOLMAN_INFO)]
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
    if rs:  # last, so the rules are the final thing on screen before the closing line
        acts.append(A("remote_print", (rs["hostname"], rs["route"], rs["window"] or "", tuple(rs["lan"]))))
    if "library" in on and _library_missing():
        acts.append(A("library_fetch"))      # switching the library on downloads it (never fatal)
    if "presets" in on:
        acts.append(A("first_build"))
    return acts


# ---------- executor ----------

WRAPPER = "/usr/local/bin/spoolwarden"
AVAHI_FILE = "/etc/avahi/services/filament-kit.service"
SLEEP_TARGETS = ["sleep.target", "suspend.target", "hibernate.target", "hybrid-sleep.target"]
ALSA_CONTROLS = ("Master", "Headphone", "Speaker", "PCM")
_AGAIN = "run `sudo spoolwarden modules apply` again"
# Wait for the dpkg lock instead of failing at once: on a fresh Ubuntu, unattended-upgrades often holds it.
APT = ["apt-get", "-o", "DPkg::Lock::Timeout=300"]

# What to try when a step fails; printed after `FAIL <step>`. <arg> is the action's argument.
_HINTS = {
    "apt": f"check the network and run `sudo apt-get update`, then {_AGAIN}",
    "apt_lean": f"check the network and run `sudo apt-get update`, then {_AGAIN}",
    "user": f"see the useradd message above, then {_AGAIN}",
    "spoolman_fetch": f"see the Spoolman messages above, then {_AGAIN}",
    "spoolman_allow": f"check the disk is writable, then {_AGAIN}",
    "install_unit": f"run the install command again: {config.GET_COMMAND} (the unit files live in /opt/filament-kit/resources)",
    "install_file": f"check the disk is writable, then {_AGAIN}",
    "station_pairing_owner": f"check the station's user exists (id filament-kit-station), then {_AGAIN}",
    "remove_file": "remove it by hand: sudo rm <arg>",
    "enable": "see: journalctl -u <arg>",
    "daemon_reload": "see: journalctl -b",
    "udev_reload": "see: journalctl -b -u systemd-udevd",
    "remove_pkg": "remove it by hand: sudo apt-get remove <arg>",
    "disable_ext": "disable it by hand: sudo systemctl disable --now <arg>",
    "mask_sleep": "mask them by hand: sudo systemctl mask " + " ".join(SLEEP_TARGETS),
    "wait_http": "Spoolman did not answer on port 7912; see: journalctl -u spoolman",
    "remote_install": f"see the messages above (nginx -t shows config errors), then {_AGAIN}",
    "remote_route": "see: nginx -t and journalctl -u nginx; list routes with: sudo /usr/local/sbin/mcp-route ls",
    "remote_unpin": "remove it by hand: sudo rm /etc/systemd/system/certbot.timer.d/acme-window.conf",
    "remote_off": ("remove the kit's files by hand: sudo /usr/local/sbin/mcp-route rm <arg>; sudo rm "
                   "/etc/nginx/conf.d/filament-kit-router.conf /etc/letsencrypt/renewal-hooks/deploy/filament-kit"),
    "ensure_fields": "check Spoolman answers, then: sudo spoolwarden ensure-fields",
    "enterprise_db_prep": f"check /etc/postgresql-common/createcluster.d is writable, then {_AGAIN}",
    "enterprise_db": f"check the database service with `sudo spoolwarden enterprise db status`, then {_AGAIN}",
}


SERVER_WAIT_TERMINAL = 30          # seconds
SERVER_WAIT_NO_TERMINAL = 120      # a small machine just after a package install; running out fails the apply


class ApplyError(Exception):
    """A step failed; the `FAIL` and `fix:` lines are already printed."""


def run_checked(cmd: list[str]) -> None:
    # apt never reads the terminal: a question would wait for nobody, and a background job reading it stops
    stdin = subprocess.DEVNULL if cmd and cmd[0] == "apt-get" else None
    subprocess.run(cmd, check=True, stdin=stdin, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


def _no_systemd() -> bool:
    return os.environ.get("FK_NO_SYSTEMD") == "1"


def _tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _guided() -> bool:
    """Guided Setup was chosen at the installer's first question: nothing else is asked, and the
    install ends with the address and the setup code. install.sh sets FK_GUIDED=1 for this one run."""
    return os.environ.get("FK_GUIDED") == "1"


def _can_ask() -> bool:
    """Can a question be asked: a terminal, and not `--json`, which never asks."""
    from . import output  # output does not import apply; imported here as cli's imports of apply are
    return _tty() and not output.json_mode()


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return 200 <= r.status < 300
    except (OSError, ValueError):
        return False


def _https_local_ok(url: str) -> bool:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the kit's own self-signed certificate, on localhost (curl -k today)
    client_cert = config.paths().etc / "enterprise" / "mtls_client.pem"
    if client_cert.is_file():
        client_key = config.paths().etc / "enterprise" / "mtls_client.key"
        try:
            ctx.load_cert_chain(
                certfile=str(client_cert),
                keyfile=str(client_key) if client_key.is_file() else None,
            )
        except (OSError, ssl.SSLError):
            pass
    try:
        with urllib.request.urlopen(url, timeout=3, context=ctx) as r:
            return 200 <= r.status < 300
    except (OSError, ValueError):
        return False


def _under(root: Path, path: str | Path) -> Path:
    return root / Path(path).as_posix().lstrip("/\\")


class _Exec:
    """Runs commands (or, with FK_NO_SYSTEMD=1, prints them) and writes files under `root`."""

    def __init__(self, run, resources: Path, root: Path):
        self.dry = _no_systemd()
        self._run = run
        self.resources = resources
        self.root = root
        self.pg_prep: dict = {}

    def cmd(self, cmd: list[str]) -> None:
        if self.dry:
            print("would run: " + " ".join(cmd))
            return
        # stdout is block-buffered when piped to a log: our "==>" lines must come before the command's output
        sys.stdout.flush()
        self._run(cmd)

    def ok(self, cmd: list[str]) -> bool:
        """Run a command whose failure is harmless (or is the answer, for a probe)."""
        try:
            self.cmd(cmd)
            return True
        except (subprocess.CalledProcessError, OSError):
            return False

    def probe(self, cmd: list[str]) -> bool:
        """A command whose exit status is the answer; its output (a uid, a package status, `no such user`) would
        only look like an error in the install log, so it goes nowhere."""
        if self.dry:
            return True
        try:
            if self._run is run_checked:
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                self._run(cmd)
            return True
        except (subprocess.CalledProcessError, OSError):
            return False

    def write(self, dest: str, data: bytes, mode: int, owner: str = "") -> Path:
        path = _under(self.root, dest)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        os.chmod(path, mode)
        if owner:
            self.cmd(["chown", owner, str(path)])
        return path


def _enable(ex: _Exec, unit: str) -> None:
    ex.cmd(["systemctl", "enable", unit])
    # restart, not start: an upgrade must run the new code, and a path unit must re-read its file
    ex.cmd(["systemctl", "start" if unit.endswith(".timer") else "restart", unit])


def _user(ex: _Exec, arg) -> None:
    name, groups = (arg, "") if isinstance(arg, str) else arg
    if not ex.dry and ex.probe(["id", "-u", name]):
        return
    cmd = ["useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent",
           "--shell", "/usr/sbin/nologin"]
    if groups:
        cmd += ["--groups", groups]
    ex.cmd(cmd + [name])


def _alsa_unmute(ex: _Exec) -> None:
    # From filament-ops station_setup.sh: analog outputs start muted on a fresh install; unmute them at
    # 80% and keep that across reboots (the scan beep). Failures are ignored.
    try:
        cards = _under(ex.root, "/proc/asound/cards").read_text(encoding="utf-8")
    except OSError:
        cards = ""
    for card in re.findall(r"^ *([0-9]+) \[", cards, re.M):
        for ctl in ALSA_CONTROLS:
            ex.ok(["amixer", "-q", "-c", card, "sset", ctl, "80%", "unmute"])
    ex.ok(["alsactl", "store"])


def _wait_http(ex: _Exec, url: str) -> None:
    if ex.dry:
        print(f"would wait for {url}")
        return
    print(f"\n==> Waiting for {url}")
    for _ in range(90):
        if _http_ok(url):
            return
        time.sleep(2)
    raise ApplyError(f"{url} did not answer")


def _raw_config() -> dict:
    f = config.paths().etc / "config.json"
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _ask(prompt: str) -> str:
    from . import output
    with output.shown():            # a question is seen even where --quiet drops the results
        print(prompt, end="", flush=True)
    return (sys.stdin.readline() or "").rstrip("\r\n")


def _server_setup(ex: _Exec, arg: str) -> None:
    """install.sh steps 5-6: first-run questions, key, certificate, avahi file."""
    from . import cli  # cli imports apply; import here, not at module load
    etc = config.paths().etc
    if "server_name" not in _raw_config() and (not _can_ask() or _guided()):
        # nobody to ask (or Guided Setup: the page asks): keep the default, so a later apply at a keyboard asks no first-run questions
        cfg = config.load()
        cfg["server_name"] = socket.gethostname()
        config.save(cfg)
    elif "server_name" not in _raw_config():
        from . import output
        with output.shown():        # the context of the questions below
            print("\n==> First-time setup")
        default_name = socket.gethostname()
        name = _ask(f"Display name shown in the phone app (any text) [{default_name}]: ").strip()
        cfg = config.load()
        cfg["server_name"] = name or default_name
        firstrun.mark("name")           # the Getting started list: asked here, so it is done
        storage_answer = _ask("Use the default storage locations? [Y/n]: ").strip()[:1]
        firstrun.mark("storage")
        if storage_answer in ("n", "N"):
            with output.shown():        # the context of the screen below
                print("Make your changes, then q to go back.")
            cli._storage_menu(cfg)
        config.save(cfg)

    key_file = etc / cli.KEY_FILE
    # Asked whenever it is missing and someone is at the keyboard (also on upgrade).
    if arg == "key" and (not key_file.exists() or key_file.stat().st_size == 0)             and _can_ask() and not _guided():
        key = secret_input.ask("Anthropic API key (shown as *, Enter to skip): ").strip()
        if key:
            cli.write_key(key)
            print("Key saved.")
        else:
            print("No key entered. Add it later with: sudo spoolwarden config  (Label Reader)")
        del key
    for f in (etc / "config.json", etc / "config.xml", key_file):
        if f.exists():
            _own_by_table(ex, f)
    enterprise_dir = etc / "enterprise"
    if enterprise_dir.exists():
        _own_by_table(ex, enterprise_dir)
        for p in sorted(enterprise_dir.rglob("*")):
            if p.is_dir() or p.is_file():
                _own_by_table(ex, p)

    _make_demo_lock(ex, etc)

    # the setup page's code (setup_code.py): made once, shown at the end (finish) and by `setup-code`
    from . import setup_code
    setup_code.ensure()

    # certificate: created once, never replaced
    print("\n==> Server certificate")
    if cli.cmd_cert() != 0:
        raise ApplyError("certificate not created")
    cert, key_pem = etc / "cert.pem", etc / "key.pem"
    if cert.exists():
        _own_by_table(ex, cert)
        _own_by_table(ex, key_pem)

    port = int(config.load()["port"])
    write_hub_dropin(ex, port)
    write_avahi(ex, port)


def _make_demo_lock(ex: _Exec, etc: Path) -> None:
    """The demo's lock in the settings folder (root:filament-kit 0640: the Hub flocks it read-only; X-a-06)."""
    from . import demo, safe_fs
    path = etc / demo.LOCK_FILE
    if ex.dry:
        print(f"would make {path}")
        return
    if not safe_fs.is_file(path):
        demo._open_demo_lock(path).close()
    _own_by_table(ex, path)


def _own_by_table(ex: _Exec, path: Path) -> None:
    """Give a settings file or folder the owner, group and mode perms.TABLE has for it (root-only files stay root's:
    F-114), through descriptors from the settings folder (perms.fix: never a link or a hard link). A name the table does
    not have is left as it is, and said."""
    from . import perms
    perm = perms.lookup(perms.key_of(path))
    if perm is None:
        print(f"note: {path} is not in the owner and mode table; left as it is")
        return
    if ex.dry:
        print(f"would set {perm.owner}:{perm.group} {perm.mode:o} {path}")
        return
    if os.name != "posix":
        return  # owners, groups and POSIX modes do not exist here (a dev or test run on Windows); the kit installs on Linux
    try:
        perms.fix(path)
    except OSError as e:
        raise ApplyError(f"cannot set the owner and mode of {path} ({e.strerror or e})") from None


def write_hub_dropin(ex: _Exec, port: int) -> None:
    """The Hub unit's capability drop-in (hubport.dropin_text): written for a port below 1024, removed for any other,
    so a Hub on 8710 runs with the empty capability sets of its unit file. Takes effect at the next daemon-reload."""
    text = hubport.dropin_text(port)
    if text is None:
        f = _under(ex.root, hubport.HUB_DROPIN)
        if f.exists():
            f.unlink()
            try:
                f.parent.rmdir()
            except OSError:
                pass
        return
    ex.write(hubport.HUB_DROPIN, text.encode("utf-8"), 0o644, "")


def write_avahi(ex: _Exec, port: int) -> None:
    """The network advert with the Hub's real port, then avahi reloaded (restarted when it will not reload)."""
    text = (ex.resources / "avahi" / "filament-kit.service").read_text(encoding="utf-8")
    ex.write(AVAHI_FILE, text.replace("<port>8710</port>", f"<port>{port}</port>").encode("utf-8"), 0o644)
    ex.cmd(["systemctl", "enable", "--now", "avahi-daemon"])
    if not ex.ok(["systemctl", "reload", "avahi-daemon"]):
        ex.cmd(["systemctl", "restart", "avahi-daemon"])


def _web_state(ex: _Exec) -> None:
    """The web unit as its own user: stop it, copy its files to its folder (once), the shared files, its kit
    token, its ACLs (web_access.py). Before the unit is (re)started with the new user."""
    from . import web_access
    print("\n==> The web unit's own user and files")
    if ex.dry:
        print(f"would copy the web unit's files to {config.paths().web} and grant {config.WEB_USER} its files")
        return
    try:
        import pwd
        web = pwd.getpwnam(config.WEB_USER)
    except (ImportError, KeyError):
        raise ApplyError(f"the user {config.WEB_USER} does not exist (the user step makes it)") from None
    state = config.paths().state
    state.mkdir(parents=True, exist_ok=True)
    kit = os.stat(state)
    ex.ok(["systemctl", "stop", WEB_UNIT])          # it must not write the old place while its files are copied
    copied = web_access.migrate(web.pw_uid, web.pw_gid)
    if copied:
        print(f"copied to {config.paths().web} (the originals stay for a rollback): {', '.join(copied)}")
    web_access.shared_files(kit.st_uid, kit.st_gid)
    try:
        web_access.mark_web_device()              # a pairing from before roles: the web-only routes serve it
        web_access.pair(web.pw_uid, web.pw_gid)
    except Exception as e:  # noqa: BLE001 - the web unit says how to pair later; the rest of the apply goes on
        print(f"the web unit could not be paired with the kit server now ({type(e).__name__}); "
              "the next `sudo spoolwarden modules apply` tries again")
    web_access.grant(web.pw_uid, kit.st_uid)


def _put_back(path: Path, old: bytes | None, mode: int = 0o600) -> None:
    """Restore a file's old bytes with one atomic replace (or remove it when it did not exist)."""
    if old is None:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(old)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _remote_install(ex: _Exec, host: str) -> None:
    """Router files, certbot hooks and a placeholder certificate so nginx starts before certbot has run. When
    `nginx -t` fails, the router conf and proxy conf go back to what they were (or away), so a bad conf never
    stops every later nginx start (C-I4); the step then fails."""
    before = {}
    for dest in (remote.ROUTER_CONF, remote.PROXY_CONF):
        f = _under(ex.root, dest)
        before[dest] = f.read_bytes() if f.exists() else None
    conf = remote.read_resource(ex.resources, "mcp-router.conf").replace("@HOST@", host)
    ex.write(remote.ROUTER_CONF, conf.encode("utf-8"), 0o644)
    for name, dest, mode in (("mcp-proxy.conf", remote.PROXY_CONF, 0o644),
                             ("route.template", f"{remote.ROUTER_DIR}/route.template", 0o644),
                             ("mcp-route", remote.MCP_ROUTE, 0o755),
                             ("acme-hooks.sh", remote.HOOK, 0o755)):
        ex.write(dest, remote.read_resource(ex.resources, name).encode("utf-8"), mode)
    ex.write(f"{remote.ROUTER_DIR}/host", f"{host}\n".encode("utf-8"), 0o644)
    # The deploy hook deliberately runs from two places: the lineage's renewal conf (set by `remote issue`) and
    # this renewal-hooks/deploy file. A later `certbot --expand` rewrites the renewal conf and drops its hook
    # (known from the ops install); this file keeps the cert reaching nginx. The hook acts only on our lineage.
    ex.write(remote.DEPLOY_HOOK_FILE, f"#!/bin/sh\nexec {remote.HOOK} deploy\n".encode("utf-8"), 0o755)
    # nginx loads the certificate and key at start: this drop-in has the hook check they match first (it never blocks)
    ex.write(remote.NGINX_DROPIN, remote.NGINX_DROPIN_TEXT.encode("utf-8"), 0o644)
    ex.ok(["systemctl", "daemon-reload"])     # systemd reads the drop-in only after this
    for d, mode in ((remote.ROUTE_DIR, 0o755), (remote.TLS_DIR, 0o750)):
        _under(ex.root, d).mkdir(parents=True, exist_ok=True)
        os.chmod(_under(ex.root, d), mode)
    cert = _under(ex.root, f"{remote.TLS_DIR}/fullchain.pem")
    key = _under(ex.root, f"{remote.TLS_DIR}/privkey.pem")
    mark = _under(ex.root, remote.PLACEHOLDER_MARK)
    cert_was = cert.exists()
    old_cert = cert.read_bytes() if cert_was else None
    why = remote.placeholder_due(old_cert, mark.read_bytes().decode("utf-8", "replace") if mark.exists() else None, host)
    if why:         # never a real certificate: see placeholder_due
        print(f"\n==> Placeholder certificate for {host}, because {why} (replaced when certbot succeeds)")
        if cert.exists():
            print("A phone that accepted the old one asks you to accept this one too.")
        cert_pem, key_pem = remote.make_placeholder(host)
        new = hashlib.sha256(cert_pem).hexdigest()
        # the mark names both while the certificate changes, so a crash at any point leaves it provably the kit's
        both = [new] + ([hashlib.sha256(old_cert).hexdigest()] if old_cert is not None else [])
        ex.write(remote.PLACEHOLDER_MARK, ("\n".join(both) + "\n").encode("ascii"), 0o644)
        old_key = key.read_bytes() if key.exists() else None
        if old_cert is not None and old_key is not None:    # the check at nginx start falls back to this pair
            prev = key.parent / "previous"
            prev.mkdir(mode=0o700, exist_ok=True)
            _put_back(prev / "fullchain.pem", old_cert, 0o644)
            _put_back(prev / "privkey.pem", old_key, 0o600)
        ex.write(f"{remote.TLS_DIR}/privkey.pem", key_pem, 0o600)
        try:
            ex.write(f"{remote.TLS_DIR}/fullchain.pem", cert_pem, 0o644)
        except BaseException:       # a stop between the two replaces: put the old key back so the pair still matches
            # (not when the new certificate is already in place: an error after its replace, in the chmod, would
            # leave the old key beside it)
            if not (cert.exists() and cert.read_bytes() == cert_pem):
                _put_back(key, old_key)
            raise
        ex.write(remote.PLACEHOLDER_MARK, (new + "\n").encode("ascii"), 0o644)
    try:
        ex.cmd(["nginx", "-t"])
    except (subprocess.CalledProcessError, OSError):
        back, gone = [], []
        for dest, old in before.items():
            f = _under(ex.root, dest)
            if old is None:
                f.unlink(missing_ok=True)
                gone.append(dest)
            else:
                f.write_bytes(old)
                back.append(dest)
        print("nginx -t failed: " + "; ".join(([f"put back the previous {', '.join(back)}"] if back else [])
                                               + ([f"removed {', '.join(gone)} again"] if gone else [])))
        raise
    if why and cert_was:
        ex.ok(["systemctl", "reload", "nginx"])  # nginx holds the old one until told; a stopped nginx needs nothing


def _remote_route(ex: _Exec, name: str, port: int) -> None:
    """Route the web unit; drop routes this kit added earlier under another name (public_url changed)."""
    book = _under(ex.root, remote.KIT_ROUTES)
    old = book.read_text(encoding="utf-8").split() if book.exists() else []
    for n in old:
        if n != name and re.fullmatch(r"[a-z][a-z0-9-]{1,30}", n):
            ex.cmd([remote.MCP_ROUTE, "rm", n])  # mcp-route rm leaves files it did not write
    ex.cmd([remote.MCP_ROUTE, "add", name, str(port)])
    ex.write(remote.KIT_ROUTES, (name + "\n").encode("utf-8"), 0o644)


def _other_routes(ex: _Exec, name: str) -> list[str]:
    """Route files in mcp.d this kit did not add (not `name`, not in kit-routes): e.g. the owner's amazon and h2d
    routes, which only the kit's router conf serves once the ops router is gone (C-I2)."""
    book = _under(ex.root, remote.KIT_ROUTES)
    ours = {name, *(book.read_text(encoding="utf-8").split() if book.exists() else [])}
    d = _under(ex.root, remote.ROUTE_DIR)
    return sorted(f.stem for f in d.glob("*.conf") if f.stem not in ours) if d.is_dir() else []


def _remote_off(ex: _Exec, name: str) -> None:
    """Remove the kit's own remote files: the route file mcp-route made for this kit, the kit's router conf (a
    default_server on 443 that would keep any other router from loading) and its certbot deploy hook. nginx, certbot, the certificate, mcp-route and other routes stay. While mcp.d holds routes the kit did
    not add, the router conf stays too: it is what serves them (C-I2)."""
    gone = []
    f = _under(ex.root, f"{remote.ROUTE_DIR}/{name}.conf")
    book = _under(ex.root, remote.KIT_ROUTES)
    listed = book.read_text(encoding="utf-8").split() if book.exists() else []
    if f.exists():
        if not remote.is_kit_route(f.read_text(encoding="utf-8", errors="replace"), name, listed):
            print(f"Remote is off; {f} was not written by the kit, so it was left in place.")
        else:
            f.unlink()
            gone.append(f"the {name} route")
    if name in listed:
        # the kit no longer has this route: a stale entry would make a route put back later (the ops one) the kit's
        ex.write(remote.KIT_ROUTES, "".join(f"{n}\n" for n in listed if n != name).encode("utf-8"), 0o644)
    others = _other_routes(ex, name)
    files = [(remote.DEPLOY_HOOK_FILE, "the kit's certbot deploy hook"),
             (remote.NGINX_DROPIN, "the kit's nginx start check")]
    if not others:
        files.insert(0, (remote.ROUTER_CONF, "the kit's router conf"))
    elif _under(ex.root, remote.ROUTER_CONF).exists():
        print(f"Remote is off; kept the kit's router conf {remote.ROUTER_CONF}: it serves the other routes in "
              f"{remote.ROUTE_DIR} ({', '.join(others)}). Remove it by hand once nothing needs them.")
    for path, what in files:
        p = _under(ex.root, path)
        if p.exists():
            p.unlink()
            gone.append(what)
    if not gone:
        return
    if "the kit's nginx start check" in gone:
        ex.ok(["systemctl", "daemon-reload"])    # systemd keeps reading the drop-in until told it is gone
    print(f"Remote is off: removed {', '.join(gone)} (nginx, certbot, the certificate and other routes were left).")
    if ex.ok(["nginx", "-t"]):
        ex.ok(["systemctl", "reload", "nginx"])  # a stopped nginx needs nothing


def _remote_print(ex: _Exec, arg: tuple) -> None:
    host, route, window, lan = arg
    s = {"hostname": host, "route": route, "window": window or None, "lan": list(lan)}
    print(remote.firewall_text(s, ex.resources))


def _tts_requirements() -> list[str]:
    """The [station-tts] extra's requirements, from the installed package's metadata (pyproject is the one pin)."""
    try:
        reqs = importlib.metadata.requires("filament-kit") or []
    except importlib.metadata.PackageNotFoundError:
        return []
    return [r.split(";")[0].strip() for r in reqs if "station-tts" in r.split(";", 1)[-1]]


def _station_voice(ex: _Exec, name: str) -> None:
    """Piper for the button panel's speech: the [station-tts] extra into this venv, then the voice into
    resources/voice (pinned hashes). No network: a note; a mismatch: a warning. espeak-ng speaks either way, and
    the install goes on (_step turns any failure here into a warning: final review I3)."""
    if os.environ.get("FK_STATION_TTS") == "espeak":
        print("FK_STATION_TTS=espeak: the panel speaks with espeak-ng (no Piper voice)")
        return
    print(f"\n==> The button panel's voice (Piper, {name})")
    reqs = _tts_requirements()
    if not reqs:
        print("note: this kit's package has no [station-tts] extra (reinstall it); the panel speaks with espeak-ng")
        return
    # what the kit already runs on stays as it is: piper-tts may add packages, never move the kit's own
    pins = sorted({f"{d.metadata['Name']}=={d.version}" for d in importlib.metadata.distributions()
                   if d.metadata["Name"]})
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write("".join(p + "\n" for p in pins))
    try:
        if not ex.ok([sys.executable, "-m", "pip", "install", "-q", "-c", f.name, *reqs]):
            print("note: could not install piper-tts (offline, or it conflicts with the kit's packages); "
                  "the panel speaks with espeak-ng")
            return
    finally:
        os.unlink(f.name)
    vdir = f"{config.paths().opt.as_posix()}/resources/voice"
    if not ex.ok([sys.executable, "-I", "-m", "filament_kit.station.voice", vdir, name]):
        print(f"warning: the Piper voice {name} was not installed (see above: it did not match its pinned hash); "
              "the panel speaks with espeak-ng. Try again later: sudo spoolwarden modules apply")
    ex.ok(["chmod", "-R", "a+rX,go-w", vdir])   # the station's user reads it whatever root's umask was


# The [enterprise] extra and all it needs, == pinned with sha256 hashes: package data, so it is inside the signed
# release (the wheel in the tarball). Nothing else is installed for the module, and nothing is built from source.
ENTERPRISE_REQUIREMENTS = Path(__file__).with_name("enterprise-requirements.txt")


def enterprise_pip_command(requirements: Path = ENTERPRISE_REQUIREMENTS) -> list[str]:
    """The one pip command that installs the Enterprise dependencies: hashes required, wheels only, from the file."""
    return [sys.executable, "-m", "pip", "install", "-q", "--require-hashes", "--only-binary", ":all:",
            "-r", str(requirements)]


_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


def _version_key(text: str) -> tuple:
    """A release number as a comparable tuple (50.0.2 -> (50, 0, 2)); packaging's ordering when it is there."""
    try:
        from packaging.version import Version
        return (Version(text),)
    except Exception:  # noqa: BLE001 - no packaging, or a number it cannot read: compare the leading numbers
        return tuple(int(p) for p in re.findall(r"\d+", text.split("+")[0])[:4])


def enterprise_downgrades(requirements: Path = ENTERPRISE_REQUIREMENTS,
                          installed: Callable[[str], str] = importlib.metadata.version) -> list[tuple[str, str, str]]:
    """(name, installed version, pinned version) for each package the enterprise lock pins older than the copy this
    venv already has (F-118): cryptography, cffi and certifi are shared with the base install, which takes the newest
    its own ranges allow, so `pip install -r` would downgrade them. A package not installed yet is no conflict."""
    out = []
    for line in requirements.read_text(encoding="utf-8").splitlines():
        m = _PIN.match(line.strip())
        if not m:
            continue
        name, pin = m[1], m[2]
        try:
            have = installed(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        try:
            if _version_key(have) > _version_key(pin):
                out.append((name, have, pin))
        except TypeError:
            continue
    return out


def _enterprise_deps(ex: _Exec) -> None:
    """Install the [enterprise] dependencies into this venv from the hashed requirements file of the installed release
    (pip leaves a package that already has the pinned version as it is)."""
    print("\n==> Enterprise dependencies")
    if not ENTERPRISE_REQUIREMENTS.is_file():
        print(f"warning: {ENTERPRISE_REQUIREMENTS} is missing (reinstall the kit); LDAP and SAML need ldap3, signxml, "
              "lxml, and nothing was installed")
        return
    downgrades = enterprise_downgrades()
    if downgrades:
        print("error: the Enterprise dependencies were not installed: their pinned versions are older than what the "
              "base install already has, and installing them would downgrade it: "
              + ", ".join(f"{name} {have} (pinned {pin})" for name, have, pin in downgrades)
              + ". Nothing was changed; install a release whose enterprise-requirements.txt pins these versions or "
              "newer, then: sudo spoolwarden modules apply")
        return
    if not ex.ok(enterprise_pip_command()):
        print("warning: could not install [enterprise] dependencies (offline, or a file did not match its pinned "
              "hash); LDAP and SAML will be unavailable until installed")


def _oidc_discover(pol: dict) -> Callable[[str], dict]:
    """The OIDC discovery fetch for egress: apply runs as root, outside the service's firewall, and trusts what the
    service trusts (the enterprise CA bundle, as the OIDC sign-in does)."""
    def discover(issuer: str) -> dict:
        from .enterprise import oidc_auth, users
        return oidc_auth.discover(issuer, users.get_secret("ca_bundle") or "",
                                  allow_private_ip=bool((pol.get("oidc") or {}).get("allow_private_ip")))
    return discover


def enterprise_egress_text(pol: dict, *, resolve: Callable[[str], list[str]] = default_resolve,
                           discover: Callable[[str], dict] | None = None, keep: list[str] | None = None,
                           failed: list[str] | None = None) -> tuple[str | None, list[str]]:
    """The egress drop-in for `pol` and the notes about it: (None, notes) when no drop-in is needed. It allows the
    resolved addresses of the configured endpoints (enterprise/egress.py), or with network.egress_proxy set only the
    proxy's (and LDAP's: ldap3 cannot use the proxy); never every address. A name that does not resolve gets no
    address and a note, and is added to `failed`; then the addresses of `keep` (the drop-in as it is) stay allowed
    beside the new ones, so a DNS failure never takes away egress that worked (F-096). The list is sorted: the order
    a resolver answers in is no change."""
    from .enterprise import egress
    toggles = pol.get("toggles") or {}
    if not any(bool(toggles.get(k)) for k in _ENTERPRISE_EGRESS_TOGGLES):
        return None, []
    proxy = egress.proxy_from_policy(pol)
    notes: list[str] = []
    targets = egress.endpoints(pol, discover=None if proxy else discover, notes=notes, failed=failed)
    if proxy:
        targets = [("network.egress_proxy", proxy[0]), *[t for t in targets if t[0] == "ldap.url"]]
    addrs: list[str] = []
    for what, host in targets:
        try:
            found = resolve(host)
        except (OSError, UnicodeError) as e:
            found, why = [], str(e)
        else:
            why = "no address"
        good, dropped = [], []
        for a in found:
            try:
                ip = ipaddress.ip_address(str(a).split("%")[0])
            except ValueError:
                continue
            # the one egress filter (egress.refused_address): never every address, loopback, link-local, metadata
            refused = egress.refused_address(ip)
            if refused is None:
                good.append(str(ip))
            else:
                dropped.append(f"{ip} ({refused})")
        if dropped:
            notes.append(f"{what} {host}: left out {', '.join(dropped)[:200]}, an address class enterprise egress "
                         "may not reach")
        if not good:
            notes.append(f"{what} {host} could not be resolved ({why}): the kit service cannot reach it; fix the "
                         "name, then: sudo spoolwarden enterprise egress")
            if failed is not None:
                failed.append(f"{what} {host}")
        addrs += good
    if failed and keep:
        notes.append("a name did not resolve: the addresses allowed before stay allowed until it does")
        addrs += [a for a in keep if _egress_ip(a) is not None and egress.refused_address(_egress_ip(a)) is None]
    addrs = sorted(_uniq(addrs), key=lambda a: (_egress_ip(a).version, int(_egress_ip(a))))
    if not addrs:
        return None, notes
    # only parsed addresses and fixed words reach the unit file: no host name from a policy or a discovery document
    said = ", ".join(_uniq(w.split()[0] for w, _ in targets))
    text = ("[Service]\n"
            f"# Written from the enterprise policy ({said}). An address that changes needs: "
            "sudo spoolwarden enterprise egress\n"
            f"IPAddressAllow={' '.join(addrs)}\n")
    _check_unit_text(text)
    return text, notes


_UNIT_LINE = re.compile(r"[\x20-\x7e]*")


def _egress_ip(text: str):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _check_unit_text(text: str) -> None:
    """A drop-in apply writes holds printable ASCII lines only (no NUL, CR or other control character a value could
    smuggle a directive with); anything else is refused."""
    for line in text.split("\n"):
        if not _UNIT_LINE.fullmatch(line):
            raise ApplyError(f"refused to write a unit line with a control character: {line[:60]!r}")


def _write_enterprise_egress(ex: _Exec, enterprise_on: bool, *, resolve: Callable[[str], list[str]] = default_resolve,
                             discover: bool = True) -> bool:
    """Write or remove the egress drop-in; True when the file changed. An unreadable policy removes it (fail closed:
    the unit's own rules stay)."""
    text: str | None = None
    f = _under(ex.root, ENTERPRISE_EGRESS_DROPIN)
    old = _read_text(f)
    failed: list[str] = []
    if enterprise_on:
        from .enterprise import policy
        try:
            pol = policy.load_policy()
        except policy.PolicyError as e:
            print(f"warning: the enterprise policy could not be read ({e}); the kit service gets no enterprise egress")
            pol = None
        if pol is not None:
            text, notes = enterprise_egress_text(pol, resolve=resolve,
                                                 discover=_oidc_discover(pol) if discover and not ex.dry else None,
                                                 keep=egress_allowed(old), failed=failed)
            for n in notes:
                print(f"warning: {n}")
            if failed and not ex.dry:
                _egress_lookup_event(failed, old)
    if text is not None:
        if old == text or (old is not None and set(egress_allowed(old)) == set(egress_allowed(text))):
            return False                # the same addresses (in any order): nothing to rewrite or restart
        ex.write(ENTERPRISE_EGRESS_DROPIN, text.encode("utf-8"), 0o644)
        if not ex.dry:
            _egress_addresses_event(old, text)
        return True
    if old is not None and not ex.dry:
        f.unlink()
        _egress_addresses_event(old, None)
        return True
    return False


def egress_allowed(text: str | None) -> list[str]:
    """The addresses an egress drop-in's IPAddressAllow line names ([] for no drop-in)."""
    m = re.search(r"^IPAddressAllow=(.*)$", text or "", re.M)
    return m[1].split() if m else []


def _egress_addresses_event(old: str | None, new: str | None) -> None:
    """An audit event when the addresses the kit service may reach change (at apply, `enterprise egress` and its
    hourly timer, filament-kit-egress.timer): an endpoint that moved, or a DNS answer that changed."""
    before, after = egress_allowed(old), egress_allowed(new)
    if set(before) == set(after):
        return
    from . import event_sink
    event_sink.emit_stored("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
                           {"setting": "egress_addresses", "state": "changed" if after else "removed",
                            "changes": f"IPAddressAllow: {' '.join(before) or 'none'} -> {' '.join(after) or 'none'}"})


def _egress_lookup_event(failed: list[str], old: str | None) -> None:
    """An audit event when an endpoint's name did not resolve: its last addresses stay allowed (F-096)."""
    from . import event_sink
    event_sink.emit_stored("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
                           {"setting": "egress_addresses", "state": "lookup_failed",
                            "changes": f"{', '.join(failed)[:200]} did not resolve; still allowed: "
                                       f"{' '.join(egress_allowed(old)) or 'none'}"})


def _enterprise_egress_dropin(ex: _Exec, enterprise_on: str | bool) -> None:
    """Write or remove the filament-kit.service outbound egress drop-in from the enterprise policy (apply restarts
    the service after it), and the LDAP sync unit's."""
    _write_enterprise_egress(ex, enterprise_on == "on" or enterprise_on is True)
    _write_ldap_sync_egress(ex, enterprise_on == "on" or enterprise_on is True)


def refresh_enterprise_egress(*, run: Callable[[list[str]], None] = run_checked, root: Path = Path("/"),
                              resolve: Callable[[str], list[str]] = default_resolve, restart: bool = True,
                              discover: bool = True) -> bool:
    """After a policy change or an endpoint's new address: rewrite the egress drop-in and, when it changed, reload
    systemd and restart the kit service (`restart` False: the caller restarts it). True when it changed."""
    ex = _Exec(run, Path("."), Path(root))
    on = "enterprise" in modules.enabled(config.load())
    changed = _write_enterprise_egress(ex, on, resolve=resolve, discover=discover)
    if _write_ldap_sync_egress(ex, on, resolve=resolve) and not changed:
        try:
            ex.cmd(["systemctl", "daemon-reload"])     # the LDAP sync unit is a oneshot: its next run reads it
        except (subprocess.CalledProcessError, OSError) as e:
            raise ApplyError(f"LDAP sync egress drop-in: {e}") from e
    if changed:
        try:
            ex.cmd(["systemctl", "daemon-reload"])
            if restart:
                ex.cmd(["systemctl", "try-restart", "filament-kit.service"])
        except (subprocess.CalledProcessError, OSError) as e:
            raise ApplyError(f"enterprise egress drop-in: {e}") from e
    return changed


def ldap_sync_egress_text(pol: dict, *, resolve: Callable[[str], list[str]] = default_resolve,
                          keep: list[str] | None = None, extra: list[str] | tuple[str, ...] = ()) -> str | None:
    """The LDAP sync unit's egress drop-in (I8): the directory's resolved addresses, filtered as the kit service's
    (`enterprise_egress_text`; ldap3 never uses the proxy), and `extra` (the remote database's pinned address, which
    root reaches from this unit as from the helper's). None when there is nothing to allow: the unit's own rules stay
    (loopback and the home network)."""
    toggles = pol.get("toggles") or {}
    ldap_only = {"toggles": {"ldap_sso": bool(toggles.get("ldap_sso"))}, "ldap": pol.get("ldap") or {}}
    failed: list[str] = []
    text, _notes = enterprise_egress_text(ldap_only, resolve=resolve, keep=keep, failed=failed)
    addrs = egress_allowed(text)
    for a in extra:
        try:
            net = ipaddress.ip_network(str(a), strict=False)
        except ValueError:
            continue
        if str(net) not in addrs:
            addrs.append(str(net))
    if not addrs:
        return None
    text = ("[Service]\n"
            "# Written from the enterprise policy (ldap.url) and the remote database's address. An address that "
            "changes needs: sudo spoolwarden enterprise egress\n"
            f"IPAddressAllow={' '.join(addrs)}\n")
    _check_unit_text(text)
    return text


def _write_ldap_sync_egress(ex: _Exec, enterprise_on: bool, *,
                            resolve: Callable[[str], list[str]] = default_resolve) -> bool:
    """Write or remove the LDAP sync unit's egress drop-in; True when the file changed. Enterprise off, or a policy
    that cannot be read, removes it (fail closed: the unit's own rules stay). The kit service's drop-in already
    reports lookups and address changes; this one says nothing of its own."""
    f = _under(ex.root, LDAP_SYNC_EGRESS_DROPIN)
    old = _read_text(f)
    text: str | None = None
    if enterprise_on:
        from .enterprise import policy
        try:
            pol = policy.load_policy()
        except policy.PolicyError:
            pol = None
        if pol is not None:
            remote = _read_text(_under(ex.root, ENTERPRISE_DB_REMOTE_DROPIN.format(unit="filament-kit-setup@.service")))
            text = ldap_sync_egress_text(pol, resolve=resolve, keep=egress_allowed(old), extra=egress_allowed(remote))
    if text is not None:
        if old == text:
            return False
        ex.write(LDAP_SYNC_EGRESS_DROPIN, text.encode("utf-8"), 0o644)
        return True
    if old is not None and not ex.dry:
        f.unlink()
        return True
    return False


def enterprise_was_on(root: Path = Path("/")) -> bool:
    """Whether the last apply left Enterprise on. Its database drop-ins are written while it is on and removed by the
    apply that turns it off, after the events are carried; so with the module off they mark that one apply."""
    return any(_under(root, tmpl.format(unit=unit)).exists()
               for unit in ENTERPRISE_DB_UNITS for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN))


def enterprise_key_dropin_text() -> str:
    """The drop-in that gives a unit the master key as the encrypted credential (I13)."""
    from .enterprise import secrets_store
    text = ("# Written by spoolwarden modules apply: the enterprise master key as an encrypted systemd credential\n"
            "# (sudo spoolwarden enterprise key-mode file turns it back into the key file)\n"
            "[Service]\n"
            f"LoadCredentialEncrypted={secrets_store.CREDENTIAL_NAME}:{secrets_store.credential_path()}\n"
            f"Environment={secrets_store.MODE_ENV}=credential\n")
    _check_unit_text(text)
    return text


def _write_enterprise_key_dropins(ex: _Exec, on: bool) -> bool:
    """Each ENTERPRISE_KEY_UNITS drop-in written (`on`) or removed; True when one changed. Also removes any stale
    master-key drop-in left on retired units such as filament-kit-backup.service."""
    changed = False
    text = enterprise_key_dropin_text() if on else None
    for unit in ENTERPRISE_KEY_UNITS:
        dest = ENTERPRISE_KEY_DROPIN.format(unit=unit)
        f = _under(ex.root, dest)
        old = _read_text(f)
        if text is not None and old != text:
            ex.write(dest, text.encode("utf-8"), 0o644)
            changed = True
        elif text is None and old is not None and not ex.dry:
            f.unlink()
            changed = True
    for unit in _RETIRED_ENTERPRISE_KEY_UNITS:
        f = _under(ex.root, ENTERPRISE_KEY_DROPIN.format(unit=unit))
        if f.exists() and not ex.dry:
            f.unlink()
            changed = True
    return changed


def enterprise_db_dropin_text(unit: str, *, major: int | None = 16, local: bool = True) -> str:
    """Render 40-enterprise-db.conf for a Hub unit (design §7.1, §7.5, §13.3)."""
    if not local:
        text = "[Service]\nLimitCORE=0\n"
    elif unit in ("filament-kit.service", "filament-kit-web.service"):
        pg_unit = f"postgresql@{int(major or 16)}-spoolwarden.service"
        text = (
            "[Unit]\n"
            f"Wants={pg_unit}\n"
            f"After={pg_unit}\n"
            "[Service]\n"
            "SupplementaryGroups=spoolwarden-db\n"
            "LimitCORE=0\n"
        )
    elif unit == "filament-kit-setup@.service":
        pg_unit = f"postgresql@{int(major or 16)}-spoolwarden.service"
        text = (
            "[Unit]\n"
            f"After={pg_unit}\n"
            "[Service]\n"
            "LimitCORE=0\n"
        )
    else:
        text = "[Service]\nLimitCORE=0\n"
    _check_unit_text(text)
    return text


def postgres_core_dropin_text() -> str:
    """Render 40-spoolwarden.conf disabling core dumps on the local PostgreSQL cluster (design §7.1, §13.3)."""
    text = "[Service]\nLimitCORE=0\n"
    _check_unit_text(text)
    return text


def _write_enterprise_db_dropins(
    ex: _Exec,
    *,
    on: bool,
    major: int | None = None,
    local: bool = True,
    remote_dropins: dict[Path, str] | None = None,
) -> bool:
    """Write or remove 40-enterprise-db.conf, 40-spoolwarden.conf, and 41-enterprise-db-remote.conf drop-ins."""
    changed = False
    if on:
        for unit in ENTERPRISE_DB_UNITS:
            dest = ENTERPRISE_DB_DROPIN.format(unit=unit)
            text = enterprise_db_dropin_text(unit, major=major, local=local)
            if _read_text(_under(ex.root, dest)) != text:
                ex.write(dest, text.encode("utf-8"), 0o644)
                changed = True
        if local and major is not None:
            pg_dest = POSTGRES_CORE_DROPIN.format(major=int(major))
            pg_text = postgres_core_dropin_text()
            if _read_text(_under(ex.root, pg_dest)) != pg_text:
                ex.write(pg_dest, pg_text.encode("utf-8"), 0o644)
                changed = True
            for unit in ENTERPRISE_DB_UNITS:
                rf = _under(ex.root, ENTERPRISE_DB_REMOTE_DROPIN.format(unit=unit))
                if rf.exists() and not ex.dry:
                    rf.unlink()
                    changed = True
        elif not local and remote_dropins:
            for dest_path, content in remote_dropins.items():
                _check_unit_text(content)
                dest = str(dest_path)
                if _read_text(_under(ex.root, dest)) != content:
                    ex.write(dest, content.encode("utf-8"), 0o644)
                    changed = True
        return changed

    for unit in ENTERPRISE_DB_UNITS:
        for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN):
            f = _under(ex.root, tmpl.format(unit=unit))
            if f.exists() and not ex.dry:
                f.unlink()
                changed = True
    sysd = _under(ex.root, "/etc/systemd/system")
    if sysd.is_dir() and not ex.dry:
        for pg_drop in sysd.glob("postgresql@*-spoolwarden.service.d/40-spoolwarden.conf"):
            pg_drop.unlink()
            changed = True
    return changed


def _enterprise_db_prep(ex: _Exec) -> None:
    """Prepare /etc/postgresql-common/createcluster.d/50-spoolwarden.conf before apt installs PostgreSQL (§7.2#1)."""
    from .enterprise.store import cluster
    if ex.dry:
        print("would prepare /etc/postgresql-common/createcluster.d/50-spoolwarden.conf")
        return
    try:
        ex.pg_prep = cluster.snapshot_preexisting_pg(run=ex._run)
        cluster.ensure_createcluster_conf(root=ex.root, run=ex._run)
    except cluster.ClusterError as e:
        raise ApplyError(str(e)) from e


def _regrant_web_access() -> None:
    """Re-grant web_access ACLs when the web user exists (e.g. after database.xml is written)."""
    try:
        import pwd

        web = pwd.getpwnam(config.WEB_USER)
    except (ImportError, KeyError):
        return
    from . import web_access

    state = config.paths().state
    try:
        kit_uid = os.stat(state).st_uid if state.exists() else (config.uid_of(config.KIT_USER) or 0)
    except OSError:
        kit_uid = config.uid_of(config.KIT_USER) or 0
    web_access.grant(web.pw_uid, kit_uid)


def _enterprise_db(ex: _Exec, state: str | bool, *, resolve: Callable[[str], list[str]] = default_resolve) -> None:
    """Provision/migrate/import Enterprise PostgreSQL on enable, or carry events, stop cluster & clean drop-ins on disable."""
    from .enterprise.store import cluster

    on = state == "on" or state is True
    if ex.dry:
        print("would set up the Enterprise PostgreSQL database and drop-ins" if on
              else "would stop the Enterprise PostgreSQL cluster, carry event IDs and remove DB/key drop-ins")
        return

    if not on:
        # only the apply that turns Enterprise off carries the events: a later apply with the module still off
        # connects to nothing and leaves the file store's chain head as it is
        was_on = enterprise_was_on(ex.root)
        has_db_xml = cluster.database_xml_path().is_file()
        info = cluster.cluster_info(root=ex.root, run=ex._run)
        if was_on and (has_db_xml or info is not None):
            cluster.carry_events_to_files()
        if info is not None:
            ex.ok(["systemctl", "disable", "--now", cluster.cluster_unit(info.major)])
        _write_enterprise_key_dropins(ex, False)
        _write_enterprise_db_dropins(ex, on=False)
        return

    print("\n==> Enterprise database")
    # off to on: the drop-ins below are written only by this action and removed only by the off one
    was_off = _enterprise_db_was_off(ex)
    try:
        db_cfg = cluster.read_database_config()
        if db_cfg is not None and db_cfg.get("mode") == "remote":
            from .enterprise.store import remote as store_remote
            eff_cfg = dict(db_cfg)
            if not eff_cfg.get("hostaddr") and eff_cfg.get("host"):
                addrs = resolve(str(eff_cfg["host"]))
                if not addrs:
                    raise ApplyError(f"cannot resolve remote PostgreSQL host {eff_cfg['host']!r}")
                eff_cfg["hostaddr"] = addrs[0]
            remote_dropins = store_remote.render_remote_dropins(eff_cfg)
            cluster.migrate_and_import_events(db_cfg=eff_cfg, end_sessions=was_off)
            _write_enterprise_db_dropins(ex, on=True, local=False, remote_dropins=remote_dropins)
            _regrant_web_access()
            return

        info, _changed = cluster.provision_local_cluster(
            root=ex.root,
            run=ex._run,
            preexisting_packages=ex.pg_prep.get("preexisting_packages", ()),
            preexisting_main_clusters=ex.pg_prep.get("preexisting_main_clusters", ()),
        )
        cluster.migrate_and_import_events(end_sessions=was_off)
        _write_enterprise_db_dropins(ex, on=True, major=info.major, local=True)
        _regrant_web_access()
    except ApplyError:
        raise
    except RuntimeError as e:
        raise ApplyError(str(e)) from e


def _enterprise_db_was_off(ex: _Exec) -> bool:
    """Whether the Enterprise module is going from off to on: no unit has its Enterprise database drop-in, which
    the "on" action writes and the "off" action removes (a first enable counts as well)."""
    return not any(
        _under(ex.root, tmpl.format(unit=unit)).exists()
        for unit in ENTERPRISE_DB_UNITS
        for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN)
    )


def _enterprise_key_mode(ex: _Exec) -> bool:
    """The master key where the switch puts it (I13): the credential with the units' drop-ins, or the key file
    without them. A credential is never left without its drop-ins, and a drop-in never names a missing credential
    (the unit would not start). A failure keeps the key where it was and says so. True when anything changed."""
    from .enterprise import secrets_store
    if ex.dry:
        print("would put the enterprise master key where `enterprise key-mode` says")
        return False
    setting = secrets_store.key_mode_setting()
    mode = secrets_store.effective_key_mode(setting)
    if setting == "credential" and mode != "credential":
        print("warning: enterprise key-mode is credential, but this host's systemd cannot load encrypted credentials "
              f"(it needs systemd {secrets_store.CREDENTIAL_MIN_SYSTEMD} or later with systemd-creds); the key file "
              "stays")
    try:
        moved = secrets_store.use_credential() if mode == "credential" else secrets_store.use_key_file()
    except (secrets_store.SecretsError, OSError) as e:
        print(f"warning: the enterprise master key stays where it is ({e})")
        moved = False
    have = os.path.lexists(secrets_store.credential_path())
    changed = _write_enterprise_key_dropins(ex, have)
    if moved:
        print("Enterprise master key: " + ("an encrypted systemd credential (no key file is kept)" if have
                                           else f"the key file {secrets_store._master_key_path()}"))
    return moved or changed


def refresh_enterprise_key_mode(*, run: Callable[[list[str]], None] = run_checked, root: Path = Path("/")) -> bool:
    """`enterprise key-mode` and `key-import`: the key where the switch puts it, systemd reloaded and the units that
    hold the key restarted, so every one has the same key. True when anything changed."""
    ex = _Exec(run, Path("."), Path(root))
    changed = _enterprise_key_mode(ex)
    try:
        ex.cmd(["systemctl", "daemon-reload"])
        ex.cmd(["systemctl", "try-restart", "filament-kit.service"])
    except (subprocess.CalledProcessError, OSError) as e:
        raise ApplyError(f"enterprise master key: {e}") from e
    return changed


def _station_pairing_owner(ex: _Exec) -> None:
    """A pairing kept across a plain uninstall (it keeps /etc/filament-kit-station, it removes the user): the
    reinstalled station user may have another uid, so hand the folder and token to the user there is now."""
    from .station import server_api
    if not server_api.pairing_dir().is_dir():
        return
    group = "root:filament-kit-station"
    ex.cmd(["chown", group, str(server_api.pairing_dir())])
    if not ex.dry:
        server_api.move_server_file()
    for f in (server_api.server_file(), server_api.old_server_file(), server_api._old_sha_file()):
        if f.exists():
            ex.cmd(["chown", group, str(f)])
    if server_api.token_file().exists():
        ex.cmd(["chown", "filament-kit-station:filament-kit-station", str(server_api.token_file())])


def _step(ex: _Exec, a: Action) -> None:
    k, arg = a.kind, a.arg
    if k == "user":
        _user(ex, arg)
    elif k == "spoolman_fetch":
        ex.cmd(["bash", str(ex.resources / "spoolman.sh")])
    elif k == "spoolman_allow":
        first = not _under(ex.root, SPOOLMAN_DROPIN).exists()
        ex.write(SPOOLMAN_DROPIN, arg.encode("utf-8"), 0o644)
        if first:
            print("\nSpoolman now answers only this machine and these networks: "
                  f"{arg.split('IPAddressAllow=localhost')[1].split(chr(10))[0].strip() or 'none'}. A client elsewhere (Tailscale, Docker, "
                  "another subnet) needs its network in spoolman.allow in /etc/filament-kit/config.json, then: "
                  "sudo spoolwarden modules apply")
    elif k == "install_unit":
        ex.write(f"/etc/systemd/system/{arg}", (ex.resources / "systemd" / arg).read_bytes(), 0o644)
    elif k == "install_file":
        dest, content, mode, owner = arg
        old = _read_text(_under(ex.root, dest)) if dest == DROPIN else None
        ex.write(dest, content.encode("utf-8"), int(mode, 8), owner)
        if dest == DROPIN and not ex.dry:
            _dropin_says(old, content)
    elif k == "remove_file":
        f = _under(ex.root, arg)
        if f.exists():
            f.unlink()
    elif k == "server_setup":
        _server_setup(ex, arg)
    elif k == "tmpfiles":
        ex.cmd(["systemd-tmpfiles", "--create", arg])
    elif k == "web_state":
        _web_state(ex)
    elif k == "udev_reload":
        ex.cmd(["udevadm", "control", "--reload"])
        ex.cmd(["udevadm", "trigger", "--subsystem-match=hidraw"])
    elif k == "remove_pkg":
        if ex.probe(["dpkg", "-s", arg]):
            ex.cmd([*APT, "remove", "-y", "-q", arg])
    elif k == "disable_ext":
        if ex.probe(["systemctl", "is-enabled", arg]):
            ex.cmd(["systemctl", "disable", "--now", arg])
    elif k == "mask_sleep":
        ex.cmd(["systemctl", "mask", *SLEEP_TARGETS])
    elif k == "alsa_unmute":
        _alsa_unmute(ex)
    elif k == "disable":
        # A unit that was never installed needs nothing; asking systemd anyway prints
        # "Failed to disable unit ... does not exist" on every apply. Its failure stays harmless.
        if _under(ex.root, f"/etc/systemd/system/{arg}").exists():
            ex.ok(["systemctl", "disable", "--now", arg])
    elif k == "daemon_reload":
        ex.cmd(["systemctl", "daemon-reload"])
    elif k == "enable":
        _enable(ex, arg)
    elif k == "wait_http":
        _wait_http(ex, arg)
    elif k == "remote_install":
        _remote_install(ex, arg)
    elif k == "remote_unpin":
        f = _under(ex.root, remote.TIMER_DROPIN)
        if f.exists():
            f.unlink()
            print("remote.acme_window is unset: removed the certbot timer drop-in.")
    elif k == "remote_route":
        _remote_route(ex, arg[0], arg[1])
    elif k == "remote_off":
        _remote_off(ex, arg)
    elif k == "remote_print":
        _remote_print(ex, arg)
    elif k == "ensure_fields":
        ex.cmd([WRAPPER, "ensure-fields"])  # the wrapper runs it as the filament-kit user
    elif k == "library_fetch":
        # The first download happens when the library is switched on. No network, a private or unpublished
        # repository: a warning, never a failure (the daily timer tries again).
        print("\n==> Downloading the filament library")
        if not ex.ok([WRAPPER, "library", "update"]):
            print("warning: the library could not be downloaded now; it is tried again every day "
                  "(or run: sudo spoolwarden library update)")
    elif k == "station_pairing_owner":
        _station_pairing_owner(ex)
    elif k == "station_voice":
        try:  # the voice is a nicety: nothing in it may stop the install or the services after it
            _station_voice(ex, arg)
        except Exception as e:  # noqa: BLE001
            print(f"warning: the Piper voice step failed ({type(e).__name__}: {e}); the panel speaks with espeak-ng")
    elif k == "enterprise_deps":
        try:
            _enterprise_deps(ex)
        except Exception as e:  # noqa: BLE001
            print(f"warning: the Enterprise dependency step failed ({type(e).__name__}: {e})")
    elif k == "enterprise_egress_dropin":
        _enterprise_egress_dropin(ex, arg)
    elif k == "enterprise_key_mode":
        _enterprise_key_mode(ex)
    elif k == "enterprise_db_prep":
        _enterprise_db_prep(ex)
    elif k == "enterprise_db":
        _enterprise_db(ex, arg)
    elif k == "first_build":
        # Before the PC sync has uploaded the Bambu Studio presets this only prints what to do next;
        # it never stops apply.
        print("\n==> Building presets")
        ex.ok([WRAPPER, "profiles", "build"])
    else:
        raise ApplyError(f"unknown action {k!r}")


def _label(a: Action) -> str:
    if a.kind == "spoolman_allow":      # its arg is the file's text
        return f"{a.kind} {SPOOLMAN_DROPIN}"
    if isinstance(a.arg, tuple):
        return f"{a.kind} {a.arg[0]}"
    return f"{a.kind} {a.arg}".rstrip()


def _fail(a: Action, e: Exception) -> None:
    print(f"FAIL {_label(a)}")
    arg = a.arg if isinstance(a.arg, str) else ""
    print(f"     fix: {_HINTS.get(a.kind, f'see the messages above, then {_AGAIN}').replace('<arg>', arg)}")
    raise ApplyError(f"{_label(a)}: {e}") from e


def step_name(a: Action) -> str:
    """The sentence of the job step an action belongs to (the design, components 8.4): the actions of the plan, grouped by what
    the person is waiting for."""
    k, arg = a.kind, a.arg
    if k in ("apt", "apt_lean", "enterprise_db_prep"):
        return "Installing the packages the features need"
    if k == "wait_http" or (k == "enable" and arg == "spoolman.service"):
        return "Starting Spoolman"
    if k == "ensure_fields" or (k == "enable" and arg in ("filament-kit.service", "filament-kit-setup.socket")):
        return "Restarting the Hub service"
    if k in ("enable", "remote_route", "remote_print"):
        return "Starting the other services"
    if k == "library_fetch":
        return "Downloading the Filament Catalog"
    if k == "first_build":
        return "Building the presets"
    return "Writing the service files and settings"


def step_names(actions: list[Action]) -> list[str]:
    """The steps `execute` tells its `step` about, in order: a new one starts where the sentence changes."""
    return [n for i, n in enumerate(map(step_name, actions)) if i == 0 or n != step_name(actions[i - 1])]


def execute(actions: list[Action], *, run: Callable[[list[str]], None] = run_checked,
            resources: Path | None = None, root: Path = Path("/"),
            step: Callable[[str], None] | None = None) -> None:
    """Run `actions` in order; stop at the first failure with `FAIL <step>` / `fix: <hint>` (ApplyError).

    `resources` defaults to config.paths().opt / "resources" (what install.sh copies there). `step(sentence)` is told
    when each of step_names(actions) starts (steps.py)."""
    demo.stop()                  # the system is not configured, restarted or installed into in the demo
    if resources is None:
        resources = config.paths().opt / "resources"
    ex = _Exec(run, Path(resources), Path(root))
    i = 0
    while i < len(actions):
        a = actions[i]
        if step is not None and (i == 0 or step_name(a) != step_name(actions[i - 1])):
            step(step_name(a))
        if a.kind in ("apt", "apt_lean"):
            # one batched install for consecutive apt actions of the same kind; apt_lean skips recommended packages
            # (espeak-ng would otherwise pull in a whole audio stack)
            pkgs = []
            while i < len(actions) and actions[i].kind == a.kind:
                pkgs.append(actions[i].arg)
                i += 1
            flags = ["--no-install-recommends"] if a.kind == "apt_lean" else []
            try:
                ex.cmd([*APT, "install", "-y", "-q", *flags, *pkgs])
            except (subprocess.CalledProcessError, OSError) as e:
                _fail(Action(a.kind, " ".join(pkgs)), e)
            continue
        try:
            _step(ex, a)
        except (subprocess.CalledProcessError, OSError, ApplyError) as e:
            _fail(a, e)
        i += 1
    # Spec section 5: the station's system changes stay when the module is turned off; say so once.
    station_on = any(a.kind == "install_file" and a.arg[0] == UDEV_RULE for a in actions)
    if not station_on and (_under(ex.root, UDEV_RULE).exists() or _under(ex.root, OLD_UDEV_RULE).exists()):
        print("Station is off: brltty removal, ModemManager, suspend masking and audio levels "
              "were left as they are.")


def refresh_station(cfg: dict, *, run: Callable[[list[str]], None] = run_checked, root: Path = Path("/"),
                    resolve: Callable[[str], list[str]] = default_resolve,
                    subnets: Callable[[], list[str] | None] | None = None) -> str:
    """After `spoolwarden station pair` or a change of station.allow or station.page_from: rewrite the station
    drop-in (its IPAddressAllow names the paired server, the allow-list and what page_from admits) and restart the station, so the unit lets it reach the server. With the drop-in already right it does
    neither: a restart costs the reader about 6 s and resets the panel, and the running flow picks up new pairing
    files by itself (flow.api); a stopped station is started. Returns what it did: "restarted", "started" or
    "unchanged". Raises ApplyError or ModuleError."""
    demo.stop()                  # no restart of the station in the demo
    modules.validate(cfg)
    data = station_dropin(cfg, _resolve_all(cfg, resolve), subnets=subnets).encode("utf-8")
    ex = _Exec(run, Path("."), Path(root))
    old = _read_text(_under(ex.root, DROPIN))   # none yet, or unreadable: write it
    same = old is not None and old.encode("utf-8") == data
    try:
        if same:
            if ex.probe(["systemctl", "is-active", "--quiet", STATION_UNIT]):
                return "unchanged"
            ex.cmd(["systemctl", "start", STATION_UNIT])
            return "started"
        ex.write(DROPIN, data, 0o644, "" if ex.dry or Path(root) != Path("/") else "root:root")
        ex.cmd(["systemctl", "daemon-reload"])
        ex.cmd(["systemctl", "restart", STATION_UNIT])
    except (subprocess.CalledProcessError, OSError) as e:
        raise ApplyError(f"station drop-in: {e}") from e
    if not ex.dry:
        _dropin_says(old, data.decode("utf-8"))
    return "restarted"


def app_url(cfg: dict) -> str:
    """Where a phone downloads the Android app from this server: the first address of the pairing link (its IPs),
    else the mDNS name."""
    ips = pairing.local_ips()
    host = ips[0] if ips else f"{pairing.short_hostname()}.local"
    return f"https://{host}{hubport.url_port(cfg.get('port', 8710))}/app.apk"


def _show_app(cfg: dict, tty: bool) -> bool:
    """The Android app's download QR code (when the server has the app), then a wait until it is installed.
    Without a terminal: the link as text, no wait. Returns False when the person skips pairing."""
    from . import cli  # cli imports apply; import here, not at module load
    if not (config.paths().opt / "app" / "filament-kit.apk").is_file():
        return True
    url = app_url(cfg)
    if not tty:
        print(f"\n==> Android app: download it on the phone from {url}")
        return True
    from . import output
    with output.shown():            # the context of the question below: seen even where --quiet drops the results
        print("\n==> Android app: scan this code with the phone's camera to download it")
        print(cli._qr_text(url))
        print(f"It downloads filament-kit.apk from this server ({url}); the browser warns about the kit's own "
              "certificate: continue, then open the file to install the app.")
    answer = _ask("Press Enter when the app is installed and you're ready to pair (or s to skip) ")
    return answer.strip()[:1] not in ("s", "S")


def _wait_for_server(port: int) -> None:
    """Wait for the kit's own API. At a terminal a person reads what `status` says next, so a silent server only ends the
    wait. With none (the updater, the setup page's jobs, a provisioning script) nobody does: ApplyError, so an update
    whose server does not start fails and the updater puts the earlier version back."""
    tty = _tty()
    print("\n==> Waiting for Spoolwarden to start")
    seconds = SERVER_WAIT_TERMINAL if tty else SERVER_WAIT_NO_TERMINAL
    for _ in range(seconds):
        if _https_local_ok(f"https://127.0.0.1:{port}/api/info"):
            return
        time.sleep(1)
    if not tty:
        raise ApplyError(f"Spoolwarden did not answer on port {port} within {seconds} s; "
                         "see: journalctl -u filament-kit")


def finish(cfg: dict, *, run: Callable[[list[str]], None] = run_checked, pairing: bool = True) -> None:
    """install.sh step 8, for the modules that are on: status, the app's download code, the pairing code, the
    closing line. Without a terminal both links are printed as text and nothing waits but the server's start, which
    raises ApplyError if it does not come.

    `pairing=False` (modules set/enable/disable, config menu) prints the status only, no QR code."""
    demo.stop()                  # no wait for the server, no unit started in the demo
    ex = _Exec(run, Path("."), Path("/"))
    on = modules.enabled(cfg)
    host = socket.gethostname()
    if "server" in on:
        port = int(cfg.get("port", 8710))
        if not ex.dry:
            _wait_for_server(port)
        print("\n==> Status")
        if not ex.ok([WRAPPER, "status"]):
            print("Some checks failed; follow the 'fix:' lines above.")
        if pairing and not _guided():       # Guided Setup: the page has the app and the pairing
            tty = _can_ask()
            if not _show_app(cfg, tty):
                print("\nPairing skipped: pair a phone later with: sudo spoolwarden pair")
            elif tty:
                print("\n==> Pair a phone: open the Spoolwarden app and scan this code")
                ex.ok([WRAPPER, "pair", "--no-wait"])
            else:
                # no terminal (the updater, a provisioning script): the output goes to a log, so no pairing token
                print("\nPair a phone at a terminal: sudo spoolwarden pair  (pairing links are not written to logs)")
    if "station" in on:
        from .station import server_api
        lines = server_api.pairing_lines()
        if not lines[0].startswith("OK"):  # e.g. an upgrade from v0.2.0: that station never called the server
            print("\n==> The intake station's button flow")
            print("\n".join(lines))
    parts = ["Done."]
    guided = _guided() and "server" in on
    if "spoolman" in on and not guided and not _spoolman_local(cfg):
        parts.append(f"Spoolman: http://{host}.local:7912")
    if "server" in on and not guided:
        parts.append("Pair another phone: sudo spoolwarden pair")
    if "station" in on:
        st = config._merge(config.DEFAULTS["station"], cfg.get("station") or {})
        parts.append(f"Station: {_station_address(host, st['port'])}")
    print("\n" + "   ".join(parts))
    if "server" in on and pairing and guided:
        _setup_line(cfg)                    # Guided Setup ends with the address, then the firewall line
    if not ex.dry:
        _firewall_note(cfg, set(on))
    if "server" in on and pairing and not guided:
        _setup_line(cfg)


def _station_address(host: str, port) -> str:
    """The address the Weigh Station answers: https, with no port on 443 (hubport.url_port); plain http only for a
    station that told the Hub it could not make its certificate."""
    try:
        plain = bool(pairing.station_plain_reason())
    except (OSError, ValueError):
        plain = False
    return f"{'http' if plain else 'https'}://{host}.local{hubport.url_port(port)}/state"


def _firewall_note(cfg: dict, on: set) -> None:
    """When ufw is on and has no rule for a port the kit's modules need: the lines to open it. Printed only, like every
    firewall text of the kit's: the owner opens ports. Nothing is said once a port has its rule."""
    if not shutil.which("ufw"):
        return
    try:
        status = subprocess.run(["ufw", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return
    if not status.startswith("Status: active"):
        return
    ports = []
    if "server" in on:
        ports += hubport.firewall_ports(cfg)
    if "spoolman" in on and not _spoolman_local(cfg):      # spoolman.host 127.0.0.1: nothing to open
        ports.append("7912/tcp")
    if "remote" in on:        # nginx's; the web unit listens on 127.0.0.1 only
        ports.append("443/tcp")
    words = status.split()      # whole rule words: a rule for 8443/tcp is not one for 443/tcp; "443" alone covers both
    missing = [p for p in ports if p not in words and p.split("/")[0] not in words]
    if missing:
        print("\nThe ufw firewall is on, and the kit does not change it. For other devices to reach this computer, run:")
        for p in missing:
            print(f"  sudo ufw allow {p}")


def _setup_line(cfg: dict) -> None:
    """The setup page's address, with its code only at a terminal: an install log must not carry the code."""
    from . import setup_code
    guided = _guided()
    url = setup_code.base_url(cfg) if guided else setup_code.page_url(cfg)
    code = setup_code.read() if _can_ask() else None
    if code:
        print(f"\nOpen {url}  (setup code: {setup_code.shown(code)})")
        if guided:
            print("Guided Setup starts there.")
    else:
        print(f"\nSetup page: {url}  (its setup code, at a terminal: sudo spoolwarden setup-code)")
