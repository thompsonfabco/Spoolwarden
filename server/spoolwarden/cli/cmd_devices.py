"""Pairing and paired-device management CLI commands."""
from __future__ import annotations

import time

from .. import config, demo, modules, output, pairing, qr, spools_cli
from ..station_client import station_reach
from . import context
from .cmd_certs import _fingerprint_lines
from .common import PAIR_POLL, _err_line, _fmt_time, _iso
from .registry import ArgSpec, CommandSpec


def _qr_text(payload: str) -> str:
    """The QR code as block characters; the link itself when it does not fit."""
    return qr.text(payload) or payload


def _station_server(cfg: dict) -> str:
    """The kit server's address a station-only machine answers, or ''."""
    allow = (cfg.get("station") or {}).get("allow") or []
    return next((str(a).strip() for a in allow if str(a).strip() not in ("127.0.0.1", "localhost", "::1")), "")


def _pending_device(token: str) -> str | None:
    """The id of the device a fresh pairing made, whose first use or code claims it."""
    h = pairing._hash(token)
    return next((d["id"] for d in pairing._read("devices.json") if d.get("hash") == h), None)


def _wait_for_device(device_id: str | None, expires: float, who: str, cmd: str) -> int:
    """Wait until the device has paired or the code expires."""
    if device_id is None:
        return 0
    until = time.strftime("%H:%M", time.localtime(expires))
    paired = None
    try:
        with output.wait(f"Waiting for {who}… (the code works until {until})"):
            while True:
                paired = next((d for d in pairing.devices() if d["id"] == device_id), None)
                if paired is not None or time.time() >= expires:
                    break
                time.sleep(PAIR_POLL)
    except KeyboardInterrupt:
        output.out(f"Stopped waiting. The code works until {until}.")
        return output.INTERRUPTED
    if paired is None:
        output.error("the pairing code expired before a device paired.", "make a new one with:", cmd=cmd)
        return output.FAILED
    output.result(f"Paired: {paired['name']}.")
    return 0


def _print_pair_instructions(
    pr,
    cfg: dict,
    fp: str,
    *,
    slicer_sync: bool,
    weigh_station: bool,
    home_assistant: bool,
    text: bool,
) -> None:
    if slicer_sync or weigh_station or home_assistant:
        output.out(
            "Paste this link into the Slicer Sync when it asks:"
            if slicer_sync
            else "Paste this link or code into Home Assistant:"
            if home_assistant
            else "On the Weigh Station run: sudo spoolwarden weigh-station pair, then paste this link:"
        )
        output.out(pr.qr)
    elif text:
        output.out("Open the Spoolwarden app and type the pairing code, or give it this link:")
        output.out(pr.qr)
    else:
        print(_qr_text(pr.qr), flush=True)
        output.out("Open the Spoolwarden app and scan this code, or type the pairing code.")

    phone_qr = not (slicer_sync or weigh_station or home_assistant or text)
    address = ""
    if home_assistant or phone_qr:
        ips = pairing.local_ips()
        host = ips[0] if ips else f"{pairing.short_hostname()}.local"
        address = f"https://{host}:{cfg['port']}"
        if home_assistant:
            output.out(address)
    output.out(f"Pairing code: {pr.code[:3]} {pr.code[3:]}")
    if phone_qr:
        output.out(f"Hub address: {address}")
    output.out(
        'Certificate fingerprint, all on the phone ("It matches" / "It does not match"):'
        if not (slicer_sync or weigh_station or home_assistant)
        else f"Certificate fingerprint (check it matches the one {'Home Assistant' if home_assistant else 'the Slicer Sync' if slicer_sync else 'the Weigh Station'} shows):"
    )
    output.out_lines(_fingerprint_lines(fp))
    output.out(
        f"Expires at {time.strftime('%H:%M', time.localtime(pr.expires))} "
        f"(in {max(1, -(-int(pr.expires - time.time()) // 60))} min)."
    )


def _pair_target_label(*, slicer_sync: bool, weigh_station: bool, home_assistant: bool) -> str:
    return (
        "Slicer Sync"
        if slicer_sync
        else "the Weigh Station"
        if weigh_station
        else "Home Assistant"
        if home_assistant
        else "the phone"
    )


def cmd_pair(
    slicer_sync: bool = False,
    weigh_station: bool = False,
    home_assistant: bool = False,
    control: bool = False,
    text: bool = False,
    wait: bool = True,
) -> int:
    """Show a QR code/link and code to pair a device, then wait for it."""
    demo.stop()
    if control and not home_assistant:
        output.error("--control is only for --home-assistant.")
        return 2
    suffix = " --slicer-sync" if slicer_sync else " --weigh-station" if weigh_station else (" --home-assistant --control" if control else " --home-assistant") if home_assistant else ""
    cmd = "sudo spoolwarden pair" + suffix
    cfg = config.load()
    if "server" not in modules.enabled(cfg):
        addr = _station_server(cfg)
        output.error("this machine has no Hub, so it cannot pair devices.", "run it on the Hub" + (f" ({addr}, from station.allow)." if addr else "."))
        return 1
    try:
        pr = pairing.issue(
            device_hint="pc" if slicer_sync else "station" if weigh_station else "home-assistant" if home_assistant else "",
            role=(pairing.HA_CONTROL_ROLE if control else pairing.VIEWER_ROLE) if home_assistant else None,
            scope="station" if weigh_station else pairing.PC_SYNC_SCOPE if slicer_sync else None,
        )
    except pairing.PairingError as e:
        unreadable = isinstance(e, pairing.CertUnreadable) or not context._is_root()
        _err_line(f"{e}" + (f"\nfix: run it with sudo: {cmd}" if unreadable else ""))
        return 1
    fp = pairing.fingerprint((config.paths().etc / "cert.pem").read_bytes())
    if output.json_mode():
        output.emit({"ok": True, "code": pr.code, "link": pr.qr, "fingerprint": fp, "expires": _iso(pr.expires)})
        return 0
    _print_pair_instructions(pr, cfg, fp, slicer_sync=slicer_sync, weigh_station=weigh_station, home_assistant=home_assistant, text=text or output.plain())
    if not wait:
        output.out(f"The code works until {time.strftime('%H:%M', time.localtime(pr.expires))}.")
        return 0
    who = _pair_target_label(slicer_sync=slicer_sync, weigh_station=weigh_station, home_assistant=home_assistant)
    return _wait_for_device(_pending_device(pr.token), pr.expires, who, cmd)


def cmd_devices(yes: bool = False, forget: str | None = None) -> int:
    """List paired devices or forget one."""
    if forget is not None:
        return _devices_forget(forget, yes)
    from ..web.slots import CLI_DEVICE, INTAKE_DEVICE

    devs = pairing.devices()
    built_in = lambda d: d["name"] in (INTAKE_DEVICE, CLI_DEVICE)
    reach = station_reach(devs, (config.load().get("station") or {}).get("url"))
    output.emit(
        [
            {
                "id": d["id"],
                "name": d["name"],
                "type": d.get("type"),
                "paired": _iso(d["paired"]),
                "last_seen": _iso(d["last_seen"]),
                "reachable": reach.get(d["id"]),
                "built_in": built_in(d),
            }
            for d in devs
        ]
    )
    if not devs:
        output.out("Nothing paired yet.")
        output.out("Pair a phone: sudo spoolwarden pair")
        return 0
    word = lambda d: {True: "answering", False: "not answering"}.get(reach.get(d["id"]), "")
    seen = lambda d: (
        (_fmt_time(d["last_seen"]) + " (last check-in)")
        if d.get("type") == "station" and d["last_seen"]
        else _fmt_time(d["last_seen"])
    )
    output.out_lines(
        output.table(
            ["Name", "Type", "Paired", "Last seen", "Status", "ID"],
            [
                [
                    d["name"],
                    "Weigh Station" if d.get("type") == "station" else "",
                    "built in: this Hub's own pairing" if built_in(d) else _fmt_time(d["paired"]),
                    "" if built_in(d) else seen(d),
                    word(d),
                    d["id"],
                ]
                for d in devs
            ],
            whole=True,
        )
    )
    return 0


def _device_named(arg: str, rows: list[dict], unclaimed: list[dict]) -> dict | None:
    """Find a device by exact id, exact name, or unique name prefix."""
    a = arg.strip().lower()
    hit = [r for r in rows + unclaimed if r["id"].lower() == a] if a else []
    if len(hit) != 1:
        hit = (
            [r for r in rows if r["name"].lower() == a]
            or [r for r in rows if r["name"].lower().startswith(a)]
            if a
            else []
        )
    if len(hit) == 1:
        return hit[0]
    close = [r for r in rows if a and (a in r["name"].lower() or a in r["id"].lower())][:5]
    output.error(
        f'"{arg}" does not name one device.',
        "use a name or id from spoolwarden devices."
        + (" Close matches:\n" + "\n".join(f"{r['name']}  {r['id']}" for r in close) if close else ""),
    )
    return None


def _devices_forget(arg: str, yes: bool) -> int:
    from ..web.slots import CLI_DEVICE, INTAKE_DEVICE

    rows = pairing.devices()
    unclaimed = [
        {"id": d["id"], "name": d.get("name") or d["id"]}
        for d in pairing._read("devices.json")
        if d.get("claimed") is None and isinstance(d.get("id"), str)
    ]
    dev = _device_named(arg, rows, unclaimed)
    if dev is None:
        return output.USAGE
    name = dev.get("name") or dev["id"]
    if name in (INTAKE_DEVICE, CLI_DEVICE):
        output.error(f"{name} is built in: it is this Hub's own pairing.")
        return output.USAGE
    stop = context._confirm(
        f"Unpair {name}? It can no longer reach the Hub until it is paired again.",
        f"unpairing {name}",
        yes=yes,
    )
    if stop is not None:
        return stop
    if pairing.revoke(dev["id"]):
        output.emit({"ok": True, "id": dev["id"], "name": name})
        output.result(f"Unpaired {name}.")
        return 0
    output.error(f'"{arg}" does not name one device.', "use a name or id from spoolwarden devices.")
    return output.USAGE


def _handle_pair(args, **_kw) -> int:
    return cmd_pair(
        slicer_sync=args.slicer_sync,
        weigh_station=args.weigh_station,
        home_assistant=args.home_assistant,
        control=args.control,
        text=args.text,
        wait=not args.no_wait,
    )


def _handle_devices_list(_args, **_kw) -> int:
    return cmd_devices()


def _handle_devices_show(args, **_kw) -> int:
    return spools_cli.cmd_devices_show(context._page_call(), args.device)


def _handle_devices_set(args, **_kw) -> int:
    return spools_cli.cmd_devices_set(context._page_call(), args.device, args.setting, args.value, yes=args.yes)


def _handle_devices_forget(args, **_kw) -> int:
    return cmd_devices(yes=args.yes, forget=args.device)


def _handle_unpair(args, **_kw) -> int:
    return cmd_devices(yes=args.yes, forget=args.device)


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        path=("pair",),
        help="show a QR code and code to pair a phone, then wait for it (--slicer-sync, --weigh-station, --home-assistant: a link to paste instead)",
        args=(
            ArgSpec(("--slicer-sync", "--pc"), {"dest": "slicer_sync", "action": "store_true", "help": "pair the Slicer Sync on a PC: print the link, no QR code"}, group="kind"),
            ArgSpec(("--weigh-station", "--station"), {"dest": "weigh_station", "action": "store_true", "help": "pair a Weigh Station on another computer: print the link"}, group="kind"),
            ArgSpec(("--home-assistant",), {"dest": "home_assistant", "action": "store_true", "help": "pair Home Assistant (viewer role): print the code and link"}, group="kind"),
            ArgSpec(("--control",), {"action": "store_true", "help": "with --home-assistant, allow printer and slot control (ha-control role)"}),
            ArgSpec(("--no-wait",), {"action": "store_true", "help": "show the code and end without waiting for the device"}),
            ArgSpec(("--text",), {"action": "store_true", "help": "print the pairing link and code without the QR code"}),
        ),
        handler=_handle_pair,
    ),
    CommandSpec(
        path=("devices",),
        help="the paired devices; show, set, or forget one",
        handler=_handle_devices_list,
    ),
    CommandSpec(
        path=("devices", "list"),
        help="the paired devices (also what devices alone shows)",
        handler=_handle_devices_list,
    ),
    CommandSpec(
        path=("devices", "show"),
        help="one device's details; a Weigh Station's status and settings too",
        args=(ArgSpec(("device",), {"help": "its name or id (or the start of its name)"}),),
        handler=_handle_devices_show,
    ),
    CommandSpec(
        path=("devices", "set"),
        help="change one setting of a Weigh Station",
        args=(
            ArgSpec(("device",), {"help": "its name or id (or the start of its name)"}),
            ArgSpec(("setting",), {"help": "the setting's id, as devices show lists it"}),
            ArgSpec(("value",), {"help": "its new value"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
        ),
        handler=_handle_devices_set,
    ),
    CommandSpec(
        path=("devices", "forget"),
        help="unpair a device, after asking",
        args=(
            ArgSpec(("device",), {"help": "its name or ID (or the start of its name)"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
        ),
        handler=_handle_devices_forget,
    ),
    CommandSpec(
        path=("unpair",),
        help="list or remove paired devices (the old spelling of devices and devices forget)",
        args=(
            ArgSpec(("device",), {"nargs": "?"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
        ),
        handler=_handle_unpair,
    ),
)
