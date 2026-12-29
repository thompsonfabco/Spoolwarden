"""Printer management CLI commands (``printer list|show|test|add|map|...``)."""
from __future__ import annotations

import argparse
import sys

from .. import config, hubport, klipper_cli, output, pairing, spools_cli
from ..bridge import registry
from . import context, printer_map
from .common import _bare, _cli_text, _fmt_time, _iso
from .printer_menu import cmd_printer_menu
from .printer_ops import (
    _address_of,
    _entry,
    _family_refusal,
    _printer_named,
    _quoted,
    cmd_printer_access_code,
    cmd_printer_add,
    cmd_printer_address,
    cmd_printer_api_key,
    cmd_printer_dismiss,
    cmd_printer_forget,
    cmd_printer_rename,
    cmd_printer_scan,
    cmd_printer_use,
)
from .registry import ArgSpec, CommandSpec

_STATE_WORD = {
    "connected": "connected",
    "unknown_model": "connected",
    "unknown": "unknown",
    "offline": "offline",
    "connecting": "offline",
    "wrong_code": "wrong Access Code",
    "cert_changed": "certificate changed",
    "not_configured": "not set up",
}


def _state_word(row: dict) -> str:
    return "found, not added" if not row["configured"] else _STATE_WORD.get(row["state"], "needs a look")


def cmd_printer_list() -> int:
    hub = context._hub()
    rows = hub.rows()
    output.emit(rows)
    if not hub.up:
        output.note("the Hub is not running, so connection states are unknown.")
    if not rows:
        output.out("No printer yet. Printers on the network appear here once they announce themselves.")
        output.out("Add one: sudo spoolwarden printer add")
        return 0
    lines = output.table(
        ["Name", "Type", "Id", "Address", "State"],
        [[r["name"], "Klipper" if r["family"] == "klipper" else "Bambu", r["serial"], _address_of(r), _bare(output.state(_state_word(r)))] for r in rows],
        long=0,
        whole=True,
    )
    if len(lines) == len(rows) + 1:
        for i, r in enumerate(rows, 1):
            word = output.state(_state_word(r))
            if lines[i].endswith(_bare(word)):
                lines[i] = lines[i][: len(lines[i]) - len(_bare(word))] + word
    output.out_lines(lines)
    output.out()
    mine = [r for r in rows if r["configured"]]
    found = [r for r in rows if not r["configured"]]
    words = [_state_word(r) for r in mine]
    summary = f"{len(mine)} set up"
    if hub.up and mine:
        looking = [r for r in mine if _state_word(r) not in ("connected", "offline")]
        summary += f": {words.count('connected')} connected, {words.count('offline')} offline" + (f", {len(looking)} need a look" if looking else "")
    output.out(summary + "." + (f" {len(found)} found on the network, not added." if found else ""))
    mark = "" if output.plain() else output.paint("▲" if output.unicode_glyphs() else "!", "warn", sys.stdout) + " "
    for r in mine if hub.up else []:
        if _state_word(r) != "connected":
            output.out(f"{mark}{r['name']} needs a look: spoolwarden printer show {_quoted(r['name'])}")
    for r in found:
        how = f"use {_quoted(r['name'])}" if r["family"] == "klipper" else f"add --address {r['ip']}"
        output.out(f"Add the found one: sudo spoolwarden printer {how}" if len(found) == 1 else f"Add {r['name']}: sudo spoolwarden printer {how}")
    return 0


def _slot_rows(units: list) -> list[list]:
    rows = []
    for u in units or []:
        for s in u.get("slots") or []:
            spool = s.get("spool") or {}
            filament = spool.get("name") or s.get("type") or ""
            if s.get("present") is False and not filament:
                rows.append([s.get("label", ""), "empty", "", ""])
                continue
            weight = spool.get("remaining_weight")
            what = (filament or "unknown") + (" (sensor reads empty)" if s.get("sensor_empty") else "")
            rows.append([s.get("label", ""), what, "#" + s["color_hex"].upper() if s.get("color_hex") else "", f"{round(weight)} g" if isinstance(weight, (int, float)) else ""])
    return rows


def cmd_printer_show(arg: str) -> int:
    from ..bridge import ams, models

    row = _printer_named(arg, found=True)
    if row is None:
        return output.USAGE
    hub = context._hub()
    row = next((r for r in hub.rows() if r["serial"] == row["serial"]), row)
    output.emit(row)
    klipper = row["family"] == "klipper"
    fields = [
        ("Model", (hub.view(row["serial"]) or {}).get("model_name") or models.model_name(row["model"]) or "not known yet"),
        ("Address", _address_of(row)),
        ("ID" if klipper else "Serial", row["serial"]),
        ("State", output.state(_state_word(row))),
    ]
    if row["configured"] and klipper:
        fields += [("API key", output.state("set" if row["api_key"] else "not set")), ("Lane data", row["lane_data"])]
    elif row["configured"]:
        fields += [("Certificate", "pinned" if row["pinned"] else "not pinned yet"), ("Slots", "mapped" if ams.load_map(row["serial"]).slots else "not mapped")]
    output.out_lines([row["name"]] + [f"  {label:<11}  {value}" for label, value in fields])
    if row.get("report_why"):
        output.out_lines(output.status_row("needs a look", row["report_why"]))
    if not row["configured"]:
        return 0
    slots = hub.slots(row["serial"]) if _state_word(row) == "connected" else None
    auto = (hub.view(row["serial"]) or {}).get("auto")
    if auto:
        output.out()
        if auto.get("state") == "choose" and auto.get("slots"):
            choices = list(auto["slots"])
            output.out_lines(output.status_row("needs a look", f"{auto.get('text', '')} {', '.join(choices)}", f"spoolwarden printer load {klipper_cli._q(row['name'])} {choices[0]} {auto.get('spool_id')}"))
        else:
            output.out_lines([f"Note: {auto.get('text', '')}"])
    output.out()
    if slots is None:
        output.out("No slot data while offline." if hub.up else "No slot data while the Hub is not running.")
    else:
        output.out_lines(output.table(["Slot", "Filament", "Colour", "Left"], _slot_rows(slots), long=1, right=(3,)))
        for text in hub.reused(row["serial"]) if klipper else []:
            output.out(f"Note: {text}")
    return 0


def cmd_printer_test(arg: str) -> int:
    row = _printer_named(arg, found=True)
    if row is None:
        return output.USAGE
    hub = context._hub()
    with output.wait(f"Testing {row['name']}…"):
        r, rc = hub.call(hub.page.printer_test, row["serial"])
    if rc is not None:
        return rc
    output.emit(r)
    text = r["text"][:1].upper() + r["text"][1:]
    output.out_lines(output.status_row("OK" if r["reachable"] else "failed", text.rstrip(".") + "."))
    return 0 if r["reachable"] else 1


def cmd_printer_lane_data(arg: str, mode: str) -> int:
    row = _printer_named(arg)
    if row is None or _family_refusal(row, "klipper", "lane data"):
        return output.USAGE
    hub = context._hub()
    _, rc = hub.call(hub.route("/printers/{serial}/lane_data"), row["serial"], {"mode": mode})
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "lane_data": mode})
    output.result(f"Saved. Lane data: {mode}.")
    return 0


def cmd_printer_detect(arg: str) -> int:
    row = _printer_named(arg)
    if row is None or _family_refusal(row, "klipper", "model to detect"):
        return output.USAGE
    return klipper_cli.detect_printer(_entry(row))


def cmd_printer_reports(arg: str) -> int:
    row = _printer_named(arg)
    if row is None or _family_refusal(row, "bambu", "printer reports"):
        return output.USAGE
    hub = context._hub()
    r, rc = hub.call(hub.route("/printers/{serial}/reports"), row["serial"])
    if rc is not None:
        return rc
    output.emit({**r, "reports": [{**x, "at": _iso(x["at"])} for x in r["reports"]]})
    if not r["reports"]:
        output.out("No report kept for this printer yet.")
        return 0
    output.out_lines(output.table(["Made", "Size", "Name"], [[_fmt_time(x["at"]), f"{max(1, round(x['size'] / 1024)):,} KiB", x["name"]] for x in r["reports"]], long=2, right=(1,)))
    output.out(f"Kept in {config.paths().state / 'printers' / row['serial']}.")
    return 0


def cmd_printer_live(arg: str) -> int:
    if _printer_named(arg) is None:
        return output.USAGE
    ips = pairing.local_ips()
    host = ips[0] if ips else f"{pairing.short_hostname()}.local"
    url = f"https://{host}{hubport.url_port(config.load().get('port', 8710))}/intake#printers"
    output.emit({"available": False, "where": "web app", "url": url})
    output.out(f"Camera and controls are in the web app: {url}")
    return 0


def _config_unreadable() -> int | None:
    try:
        config.load()
    except ValueError as e:
        output.error(f"config.json cannot be read: {e}.", f"correct {config.paths().etc / 'config.json'}, then run the command again.")
        return output.FAILED
    return None


def _dispatch_printer(a, manager_factory) -> int:
    bad = _config_unreadable()
    if bad is not None:
        return bad
    cmd = getattr(a, "printer_cmd", None) or getattr(a, "_sub_1", None)
    if not cmd:
        return None
    c = {"unpin": "forget-certificate"}.get(cmd, cmd)
    if c == "show" and getattr(a, "watch", False):
        if not output.terminal() and not output.json_mode():
            output.error(_cli_text("cli_watch_no_terminal"), output.fill(_cli_text("cli_watch_no_terminal_fix"), command=spools_cli.COMMAND))
            return output.USAGE
        row = _printer_named(a.printer, found=True)
        return output.USAGE if row is None else klipper_cli.cmd_printer_watch(context._server_api(), row)
    if c in ("load", "unload", "clear", "usage"):
        row = _printer_named(a.printer)
        return output.USAGE if row is None else klipper_cli.run_printer(a, context._server_api(), row)
    simple = {"show": cmd_printer_show, "test": cmd_printer_test, "detect": cmd_printer_detect, "reports": cmd_printer_reports, "live": cmd_printer_live}
    if c in simple:
        return simple[c](a.printer)
    row = _printer_named(a.printer)
    if row is None:
        return output.USAGE
    if c == "map":
        return printer_map.cmd_printer_map(row["serial"], manager_factory, manual=a.manual, yes=a.yes)
    if c == "report":
        return printer_map.cmd_printer_report(row["serial"], manager_factory)
    return printer_map.cmd_printer_unpin(row["serial"], yes=a.yes, access_code=a.access_code)


def _configure_printer_sub(parser: argparse.ArgumentParser) -> None:
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    sub.dest = "printer_cmd"
    klipper_cli.add_printer_parsers(sub)


_PRINTER = {"metavar": "printer", "help": "its name, serial or id (or the start of its name)"}
_SECRET = {"type": klipper_cli.dash, "metavar": "-", "help": "give - and type the secret on standard input"}
_YES = ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"})

def _checked(fn):
    def run(a, **kw):
        bad = _config_unreadable()
        return bad if bad is not None else fn(a, **kw)
    return run


_RAW_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(path=("printer", "list"), help="every printer, set up or found, with its state", handler=lambda _a, **_kw: cmd_printer_list()),
    CommandSpec(path=("printer", "show"), help="one printer: its fields and its slots", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("--watch",), {"action": "store_true", "help": "redraw every 2 seconds with live state and temperatures until Ctrl-C"})), handler=lambda a, manager_factory=None, **_kw: _dispatch_printer(a, manager_factory or context._default_manager)),
    CommandSpec(path=("printer", "test"), help="check that a printer answers", args=(ArgSpec(("printer",), _PRINTER),), handler=lambda a, **_kw: cmd_printer_test(a.printer)),
    CommandSpec(path=("printer", "detect"), help="ask a Klipper printer what it is (read only)", args=(ArgSpec(("printer",), _PRINTER),), handler=lambda a, **_kw: cmd_printer_detect(a.printer)),
    CommandSpec(path=("printer", "reports"), help="the printer reports kept for a Bambu Lab printer", args=(ArgSpec(("printer",), _PRINTER),), handler=lambda a, **_kw: cmd_printer_reports(a.printer)),
    CommandSpec(path=("printer", "live"), help="where the camera and the controls are", args=(ArgSpec(("printer",), _PRINTER),), handler=lambda a, **_kw: cmd_printer_live(a.printer)),
    CommandSpec(path=("printer", "add"), help="add a Bambu Lab printer, or with --klipper a Klipper printer", args=(ArgSpec(("--klipper",), {"action": "store_true", "help": "a Klipper printer (Moonraker)"}), ArgSpec(("--address",), {"help": "its IP address or name"}), ArgSpec(("--port",), {"type": int, "help": "Klipper: Moonraker's port (7125)"}), ArgSpec(("--name",), {"help": "what to call it"}), ArgSpec(("--serial",), {"help": "Bambu Lab: its serial number"}), ArgSpec(("--access-code",), _SECRET), ArgSpec(("--api-key",), _SECRET)), handler=lambda a, manager_factory=None, **_kw: cmd_printer_add(klipper=a.klipper, address=a.address, port=a.port, name=a.name, serial=a.serial, access_code=a.access_code, api_key=a.api_key, manager_factory=manager_factory or context._default_manager)),
    CommandSpec(path=("printer", "use"), help="put a Klipper printer a scan found into use", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("--api-key",), _SECRET)), handler=lambda a, **_kw: cmd_printer_use(a.printer, a.api_key)),
    CommandSpec(path=("printer", "dismiss"), help="take a printer a scan found off the list", args=(ArgSpec(("printer",), _PRINTER), _YES), handler=lambda a, **_kw: cmd_printer_dismiss(a.printer, yes=a.yes)),
    CommandSpec(path=("printer", "rename"), help="give a printer another name", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("name",), {"help": "the new name"})), handler=lambda a, **_kw: cmd_printer_rename(a.printer, a.name)),
    CommandSpec(path=("printer", "address"), help="change the address of a printer", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("address",), {}), ArgSpec(("--port",), {"type": int, "help": "Klipper: Moonraker's port"}), ArgSpec(("--access-code",), _SECRET)), handler=lambda a, **_kw: cmd_printer_address(a.printer, a.address, a.port, a.access_code)),
    CommandSpec(path=("printer", "access-code"), help="replace the Access Code of a Bambu Lab printer", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("--access-code",), _SECRET)), handler=lambda a, **_kw: cmd_printer_access_code(a.printer, a.access_code)),
    CommandSpec(path=("printer", "api-key"), help="set the Moonraker API key of a Klipper printer, or --clear it", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("--api-key",), _SECRET), ArgSpec(("--clear",), {"action": "store_true", "help": "remove the key"}), _YES), handler=lambda a, **_kw: cmd_printer_api_key(a.printer, a.api_key, a.clear, yes=a.yes)),
    CommandSpec(path=("printer", "lane-data"), help="what a Klipper printer publishes to Moonraker's lane_data", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("mode",), {"choices": registry.LANE_DATA})), handler=lambda a, **_kw: cmd_printer_lane_data(a.printer, a.mode)),
    CommandSpec(path=("printer", "scan"), help="look for Moonraker on the network", args=(ArgSpec(("--subnet",), {"help": "CIDR to scan, at most a /24"}),), handler=lambda a, **_kw: cmd_printer_scan(a.subnet)),
    CommandSpec(path=("printer", "map"), help="map the AMS slots", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("--by-loading", "--manual"), {"dest": "manual", "action": "store_true", "help": "map by loading filament"}), _YES), handler=lambda a, manager_factory=None, **_kw: _dispatch_printer(a, manager_factory or context._default_manager)),
    CommandSpec(path=("printer", "report"), help="make a report that helps add a printer or AMS", args=(ArgSpec(("printer",), _PRINTER),), handler=lambda a, manager_factory=None, **_kw: _dispatch_printer(a, manager_factory or context._default_manager)),
    CommandSpec(path=("printer", "forget-certificate"), aliases=("unpin",), help="forget a Bambu printer's pinned TLS certificate", args=(ArgSpec(("printer",), _PRINTER), ArgSpec(("--access-code",), _SECRET), _YES), handler=lambda a, manager_factory=None, **_kw: _dispatch_printer(a, manager_factory or context._default_manager)),
    CommandSpec(path=("printer", "forget"), help="stop using a printer and delete what is kept for it", args=(ArgSpec(("printer",), _PRINTER), _YES), handler=lambda a, **_kw: cmd_printer_forget(a.printer, yes=a.yes)),
    CommandSpec(path=("printer", "menu"), help="the Printers screen", handler=lambda _a, **_kw: cmd_printer_menu()),
    CommandSpec(path=("printer",), help="printers: list, show, test, add, change, map slots, reports, forget", configure=_configure_printer_sub, handler=lambda a, manager_factory=None, **_kw: _dispatch_printer(a, manager_factory or context._default_manager)),
)

from dataclasses import replace as _replace_spec
COMMANDS: tuple[CommandSpec, ...] = tuple(_replace_spec(c, handler=_checked(c.handler)) for c in _RAW_COMMANDS)
