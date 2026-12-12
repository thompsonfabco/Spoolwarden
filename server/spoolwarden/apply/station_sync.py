"""Station, remote router, and voice provisioning helpers."""
from __future__ import annotations

import hashlib
import importlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from .. import config, demo, envnames, hostlayout, hubport, modules, remote
from ..core.constants import FileMode
from ..modules import ModuleError
from ..station import voice
from .systemd_units import (
    DROPIN,
    OLD_UDEV_RULE,
    STATION_UNIT,
    UDEV_RULE,
    ApplyError,
    _Exec,
    _env_assign,
    _read_text,
    _under,
    _uniq,
    _voice_path,
    run_checked,
)

PAGE_FROM = ("home", "subnets", "allowed")      # the values of station.page_from
LOOPBACK_RANGES = ("127.0.0.0/8", "::1/128")      # this computer's own address ranges
HOME_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10",
               *LOOPBACK_RANGES)   # the home-network ranges a page opens from under page_from home
PAGE_MARK = "# page_from="      # the drop-in says which value wrote it: an older drop-in has no such line
PAGE_UNREAD = "(the subnets could not be read)"      # the note when this machine's subnets cannot be read
TEXT_PAGE_NOW_HOME = ("Weigh Station: its page now opens from computers on your home network; its data still answers "
                      "only the Hub and a browser the Hub has let in. To keep it to the allow-list: "
                      "sudo spoolwarden config set station.page_from allowed")   # said when the page now opens from the home network
TEXT_PAGE_UNREAD = ("Weigh Station: the subnets of this machine could not be read, so its page opens from the home "
                    "network ranges, as for station.page_from home.")   # said when the subnets could not be read
# udev applies rules in file-name order and the last GROUP= wins: the name sorts after the ops station's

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


def paired_server_ips() -> list[str]:
    """The kit server's addresses from the station's pairing file (`spoolwarden station pair`), or [] (not paired,
    unreadable). Only literal IP addresses: they go into the unit's IPAddressAllow."""
    from ..station import server_api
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
           f"SPOOLWARDEN_STATE={hostlayout.STATION_STATE}",     # where it leaves its update and restart requests for root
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


def _put_back(path: Path, old: bytes | None, mode: int = int(FileMode.SECRET_FILE)) -> None:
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
    ex.write(remote.ROUTER_CONF, conf.encode("utf-8"), int(FileMode.PUBLIC_FILE))
    for name, dest, mode in (("mcp-proxy.conf", remote.PROXY_CONF, int(FileMode.PUBLIC_FILE)),
                             ("route.template", f"{remote.ROUTER_DIR}/route.template", int(FileMode.PUBLIC_FILE)),
                             ("mcp-route", remote.MCP_ROUTE, int(FileMode.PUBLIC_DIR)),
                             ("acme-hooks.sh", remote.HOOK, int(FileMode.PUBLIC_DIR))):
        ex.write(dest, remote.read_resource(ex.resources, name).encode("utf-8"), mode)
    ex.write(f"{remote.ROUTER_DIR}/host", f"{host}\n".encode("utf-8"), int(FileMode.PUBLIC_FILE))
    # The deploy hook deliberately runs from two places: the lineage's renewal conf (set by `remote issue`) and
    # this renewal-hooks/deploy file. A later `certbot --expand` rewrites the renewal conf and drops its hook
    # (known from the ops install); this file keeps the cert reaching nginx. The hook acts only on our lineage.
    ex.write(remote.DEPLOY_HOOK_FILE, f"#!/bin/sh\nexec {remote.HOOK} deploy\n".encode("utf-8"), int(FileMode.PUBLIC_DIR))
    # nginx loads the certificate and key at start: this drop-in has the hook check they match first (it never blocks)
    ex.write(remote.NGINX_DROPIN, remote.NGINX_DROPIN_TEXT.encode("utf-8"), int(FileMode.PUBLIC_FILE))
    ex.ok(["systemctl", "daemon-reload"])     # systemd reads the drop-in only after this
    for d, mode in ((remote.ROUTE_DIR, int(FileMode.PUBLIC_DIR)), (remote.TLS_DIR, int(FileMode.GROUP_DIR))):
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
        ex.write(remote.PLACEHOLDER_MARK, ("\n".join(both) + "\n").encode("ascii"), int(FileMode.PUBLIC_FILE))
        old_key = key.read_bytes() if key.exists() else None
        if old_cert is not None and old_key is not None:    # the check at nginx start falls back to this pair
            prev = key.parent / "previous"
            prev.mkdir(mode=int(FileMode.PRIVATE_DIR), exist_ok=True)
            _put_back(prev / "fullchain.pem", old_cert, int(FileMode.PUBLIC_FILE))
            _put_back(prev / "privkey.pem", old_key, int(FileMode.SECRET_FILE))
        ex.write(f"{remote.TLS_DIR}/privkey.pem", key_pem, int(FileMode.SECRET_FILE))
        try:
            ex.write(f"{remote.TLS_DIR}/fullchain.pem", cert_pem, int(FileMode.PUBLIC_FILE))
        except BaseException:       # a stop between the two replaces: put the old key back so the pair still matches
            # (not when the new certificate is already in place: an error after its replace, in the chmod, would
            # leave the old key beside it)
            if not (cert.exists() and cert.read_bytes() == cert_pem):
                _put_back(key, old_key)
            raise
        ex.write(remote.PLACEHOLDER_MARK, (new + "\n").encode("ascii"), int(FileMode.PUBLIC_FILE))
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
    ex.write(remote.KIT_ROUTES, (name + "\n").encode("utf-8"), int(FileMode.PUBLIC_FILE))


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
        ex.write(remote.KIT_ROUTES, "".join(f"{n}\n" for n in listed if n != name).encode("utf-8"), int(FileMode.PUBLIC_FILE))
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
    """The [station-tts] extra's requirements, from the installed package's metadata (pyproject is the one pin).
    `spoolwarden` is asked first: where it is installed, `filament-kit` is only the stub dist, which has no extra."""
    for dist in ("spoolwarden", "filament-kit"):
        try:
            reqs = importlib.metadata.requires(dist) or []
        except importlib.metadata.PackageNotFoundError:
            continue
        return [r.split(";")[0].strip() for r in reqs if "station-tts" in r.split(";", 1)[-1]]
    return []


def _station_voice(ex: _Exec, name: str) -> None:
    """Piper for the button panel's speech: the [station-tts] extra into this venv, then the voice into
    resources/voice (pinned hashes). No network: a note; a mismatch: a warning. espeak-ng speaks either way, and
    the install goes on (_step turns any failure here into a warning: final review I3)."""
    if envnames.env_for_old("FK_STATION_TTS") == "espeak":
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
    if not ex.ok([sys.executable, "-I", "-m", "spoolwarden.station.voice", vdir, name]):
        print(f"warning: the Piper voice {name} was not installed (see above: it did not match its pinned hash); "
              "the panel speaks with espeak-ng. Try again later: sudo spoolwarden modules apply")
    ex.ok(["chmod", "-R", "a+rX,go-w", vdir])   # the station's user reads it whatever root's umask was


def _station_pairing_owner(ex: _Exec) -> None:
    """A pairing kept across a plain uninstall (it keeps /etc/filament-kit-station, it removes the user): the
    reinstalled station user may have another uid, so hand the folder and token to the user there is now."""
    from ..station import server_api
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
        ex.write(DROPIN, data, int(FileMode.PUBLIC_FILE), "" if ex.dry or Path(root) != Path("/") else "root:root")
        ex.cmd(["systemctl", "daemon-reload"])
        ex.cmd(["systemctl", "restart", STATION_UNIT])
    except (subprocess.CalledProcessError, OSError) as e:
        raise ApplyError(f"station drop-in: {e}") from e
    if not ex.dry:
        _dropin_says(old, data.decode("utf-8"))
    return "restarted"

