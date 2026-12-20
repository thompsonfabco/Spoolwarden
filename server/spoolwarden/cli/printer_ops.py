"""Printer add, remove, rename, address, auth, and scan CLI operations."""
from __future__ import annotations

import asyncio
import re
import urllib.parse
from functools import partial
from types import SimpleNamespace

from .. import address_texts, datastore_mode, hostaddr, klipper_cli, output
from ..bridge import registry
from ..core.constants import Timeouts
from . import common, context, printer_map
from .printer_map import _secret_answer

_addr_say = address_texts.say


def _quoted(name: str) -> str:
    return name if re.fullmatch(r"[\w.-]+", name) else '"' + name.replace('"', '\\"') + '"'


def _address_of(row: dict) -> str:
    return f"{row['host']}:{row['port']}" if row["family"] == "klipper" else row["ip"]


def _printer_match(arg: str, rows: list[dict]) -> dict | None:
    a = arg.strip().lower()
    if not a:
        return None
    hit = [r for r in rows if r["serial"].lower() == a]
    if len(hit) != 1:
        hit = [r for r in rows if r["name"].lower() == a] or [r for r in rows if r["name"].lower().startswith(a)]
    return hit[0] if len(hit) == 1 else None


def _printer_named(arg: str, *, found: bool = False, found_verb: str = "use") -> dict | None:
    if not found:
        from ..setup_page import SetupPage

        local_rows = SetupPage._printer_rows(SimpleNamespace(families=context._families(), printers=context._Hub(None), mapper=None))
        row = _printer_match(arg, local_rows)
        if row is not None and row["configured"]:
            return row
    rows = context._hub().rows()
    row = _printer_match(arg, rows)
    if row is None:
        a = arg.strip().lower()
        close = [r for r in rows if a and (a in r["name"].lower() or a in r["serial"].lower())][:5]
        fix = "use a name, serial or id from spoolwarden printer list." + (
            " Close matches:\n" + "\n".join(f"{r['name']}  {r['serial']}" for r in close) if close else ""
        )
        output.error(f'"{arg}" does not name one printer.', fix)
        return None
    if not row["configured"] and not found:
        fix = (
            f"sudo spoolwarden printer add --address {row['ip']}"
            if row["family"] == "bambu" and found_verb == "use"
            else f"sudo spoolwarden printer {found_verb} {_quoted(row['name'])}"
        )
        output.error(f"{row['name']} is found on the network but not added yet.", cmd=fix)
        return None
    return row


def _family_refusal(row: dict, family: str, what: str, fix_cmd: str | None = None) -> bool:
    if row["family"] == family:
        return False
    kind = "a Klipper printer" if row["family"] == "klipper" else "a Bambu Lab printer"
    output.error(f"{row['name']} is {kind}; it has no {what}.", cmd=fix_cmd)
    return True


def _entry(row: dict) -> registry.Printer:
    return registry.load()[row["serial"]]


def _prompted(given, prompt: str):
    if given is not None:
        return given
    return (common._ask(prompt) or "").strip() if output.terminal() else None


def _api_key_ok(key: str) -> bool:
    from ..setup_console import printers_tab

    if key and not printers_tab.API_KEY.fullmatch(key):
        output.error(printers_tab.BAD_API_KEY)
        return False
    return True


def _found_printers(klipper: bool) -> tuple[str, int] | None:
    if not klipper:
        output.out(_addr_say("printer_guided_bambu_by_address"))
        return None
    hub = context._hub()
    try:
        with output.wait(_addr_say("cli_printer_add_looking")):
            hub.page._manager("klipper")
            r = asyncio.run(hub.route("/printers/scan")(SimpleNamespace(path_params={}, headers={}, client=None), {}))
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001
        r = {"found": []}
    printers = registry.load()
    rows = [(f, printers[f["serial"]]) for f in r["found"] if f["serial"] in printers and not f["configured"]]
    if not rows:
        output.out(_addr_say("cli_printer_add_none"))
        return None
    output.out(_addr_say("cli_printer_add_found"))
    for n, (f, p) in enumerate(rows, 1):
        output.out(_addr_say("cli_printer_add_found_row", number=n, name=registry.display_name(p), family="Klipper", address=f"{f['host']}:{f['port']}"))
    pick = _prompted(None, _addr_say("cli_printer_add_pick"))
    if pick and pick.isdigit() and 1 <= int(pick) <= len(rows):
        f = rows[int(pick) - 1][0]
        return f["host"], f["port"]
    return None


def _klipper_test(host: str, port: int, key: str) -> bool:
    from ..bridge.klipper.moonraker import Moonraker, MoonrakerError

    try:
        Moonraker(host, port, api_key=key, timeout=Timeouts.HTTP_SHORT).info()
    except MoonrakerError:
        return False
    return True


def _map_offer(serial: str | None, manager_factory) -> int:
    p = registry.load().get(serial) if serial else None
    if p is None or not output.terminal():
        return 0
    output.out(_addr_say("printer_guided_map_body"))
    answer = common._ask(_addr_say("cli_printer_map_ask") + " [Y/n] ")
    if answer is not None and answer.strip().lower() in ("", "y", "yes"):
        return printer_map.cmd_printer_map(serial, manager_factory or context._default_manager, manual=p.family == "klipper")
    output.out(_addr_say("cli_printer_map_later", name=registry.display_name(p)))
    return 0


def _klipper_add(name: str | None, host: str, port: int, key: str) -> int:
    hub = context._hub()
    r, rc = hub.call(hub.route("/printers/klipper"), None, {"host": host, "port": port, "name": name or "", "api_key": key})
    if rc is not None:
        return rc
    p = registry.load()[r["serial"]]
    output.result(f"Added {registry.display_name(p)} as {p.serial} ({p.host}:{p.port}).")
    if r.get("note"):
        output.note(r["note"])
    if r.get("listener"):
        output.note(r["listener"])
    return klipper_cli._describe(p, {"ok": True, "id": p.serial, "name": registry.display_name(p), "host": p.host, "port": p.port})


def _add_klipper_cmd(address: str, port: int | None, name: str | None, api_key: str | None, manager_factory) -> int:
    from ..setup_console import printers_tab
    from ..setup_page import Refused

    raw_port = _prompted(port, "Port [7125]: ")
    port_body = {"port": raw_port} if raw_port not in (None, "") else {}
    try:
        context._hub().page._manager("klipper")
        port = printers_tab.port_of(port_body)
        host, _, _ = printers_tab.checked_address({"host": address}, "host")
    except Refused as e:
        return context._Hub.refused(e)
    name = _prompted(name, "Name (optional): ") or ""
    key = _secret_answer(api_key, "Moonraker API key (optional): ", "--api-key", "printer add") if (api_key == "-" or (api_key is None and output.terminal())) else ""
    if key is None or not _api_key_ok(key):
        return output.USAGE
    at = f"{hostaddr.url_host(host)}:{port}"
    with output.wait(_addr_say("cli_printer_add_asking", address=at)):
        answers = _klipper_test(host, port, key)
    if not answers:
        output.error(_addr_say("printer_guided_test_failed", address=at))
        if not output.terminal():
            return 1
        if output.confirm(_addr_say("cli_printer_add_anyway"), yes=False, doing="adding the printer") is not None:
            output.out(_addr_say("cli_printer_add_not_added"))
            return 1
    rc = _klipper_add(name, address, port, key)
    if rc == 0:
        found = registry.klipper_at(registry.load(), host, port)
        rc = _map_offer(found.serial if found else None, manager_factory)
    return rc


def _add_bambu_cmd(address: str, name: str | None, serial: str | None, access_code: str | None, manager_factory) -> int:
    code = _secret_answer(access_code, "Access Code (on the printer: Settings > Network/LAN): ", "--access-code", "printer add")
    if code is None:
        return output.USAGE
    if not code:
        output.result("No Access Code entered; nothing added.")
        return output.CANCELLED
    body = {"address": address, "access_code": code, "name": _prompted(name, "Name (optional): ") or "", "serial": _prompted(serial, "Serial (optional: read from the printer): ") or ""}
    hub = context._hub()
    with output.wait(f"Asking the printer at {address}…"):
        r, rc = hub.call(hub.page.printer_add, None, body)
    if rc is not None:
        return rc
    p = registry.load().get(r["serial"])
    shown = registry.display_name(p) if p else r["serial"]
    output.emit({"ok": True, "serial": r["serial"], "name": shown, **({"note": r["note"]} if r.get("note") else {})})
    output.result(f"Added {shown} (serial {r['serial']}).")
    if r.get("note"):
        output.note(r["note"])
    return _map_offer(r["serial"], manager_factory)


def cmd_printer_add(*, klipper: bool = False, address: str | None = None, port: int | None = None, name: str | None = None, serial: str | None = None, access_code: str | None = None, api_key: str | None = None, manager_factory=None) -> int:
    if address is None and output.terminal():
        picked = _found_printers(klipper)
        if picked:
            address, port = picked[0], (port if port is not None else picked[1])
    address = _prompted(address, "Address: " if klipper else "IP address or name (e.g. 192.0.2.40 or printer.local): ")
    if address is None or not address.strip():
        output.error("printer add needs an address, and there is no terminal to ask." if address is None else "give the printer's address.", "give it with --address.")
        return output.USAGE
    if klipper:
        return _add_klipper_cmd(address, port, name, api_key, manager_factory)
    return _add_bambu_cmd(address, name, serial, access_code, manager_factory)


def cmd_printer_use(arg: str, api_key: str | None = None) -> int:
    row = _printer_named(arg, found=True)
    if row is None:
        return output.USAGE
    if row["configured"]:
        output.error(f"{row['name']} is already added.")
        return 1
    if row["family"] == "bambu":
        output.error(f"{row['name']} is a Bambu Lab printer; it needs its Access Code.", cmd=f"sudo spoolwarden printer add --address {row['ip']}")
        return output.USAGE
    key = _secret_answer(api_key, "", "--api-key", "printer use") if api_key == "-" else ""
    if key is None or not _api_key_ok(key):
        return output.USAGE
    hub = context._hub()
    r, rc = hub.call(hub.route("/printers/{serial}/connect"), row["serial"], {"api_key": key})
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "host": row["host"], "port": row["port"]})
    output.result(f"Added {row['name']} ({_address_of(row)}).")
    if r and r.get("listener"):
        output.note(r["listener"])
    return 0


def cmd_printer_dismiss(arg: str, yes: bool = False) -> int:
    row = _printer_named(arg, found=True)
    if row is None:
        return output.USAGE
    if row["configured"]:
        output.error(f"{row['name']} is added, so it cannot be dismissed.", cmd=f"sudo spoolwarden printer forget {_quoted(row['name'])}")
        return output.USAGE
    stop = context._confirm(f"Dismiss {row['name']}? It leaves this list. A new scan may find it again.", f"dismissing {row['name']}", yes=yes)
    if stop is not None:
        return stop
    hub = context._hub()
    _, rc = hub.call(hub.page.printer_forget, row["serial"])
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"]})
    output.result(f"Dismissed {row['name']}.")
    return 0


def _drop_auto(hub: context._Hub, serial: str) -> None:
    if not hub.up:
        return
    from ..web.slots import SlotError

    try:
        hub.api.post(f"/api/printers/{urllib.parse.quote(serial, safe='')}/auto/cancel", {})
    except SlotError:
        pass


def cmd_printer_forget(arg: str, yes: bool = False) -> int:
    row = _printer_named(arg, found_verb="dismiss")
    if row is None:
        return output.USAGE
    question = (
        f"Forget {row['name']}? Spoolwarden stops connecting to it and deletes its Moonraker API key, if one is saved."
        if row["family"] == "klipper"
        else f"Forget {row['name']}? Spoolwarden stops connecting to it and deletes its Access Code. To use it again, add it again."
    )
    stop = context._confirm(question, f"forgetting {row['name']}", yes=yes)
    if stop is not None:
        return stop
    hub = context._hub()
    _drop_auto(hub, row["serial"])
    r, rc = hub.call(hub.page.printer_forget, row["serial"])
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"]})
    output.result(f"Forgot {row['name']}.")
    if r.get("listener"):
        output.note(r["listener"])
    return 0


def cmd_printer_rename(arg: str, name: str) -> int:
    from ..setup_console import printers_tab

    row = _printer_named(arg)
    if row is None:
        return output.USAGE
    hub = context._hub()
    result, rc = hub.call(partial(printers_tab.rename_printer, hub.page), row["serial"], {"name": name})
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": result.current})
    if not result.changed:
        output.result("Unchanged.")
    elif result.previous == result.current:
        output.result(f"Rename completed for {result.current}.")
    else:
        output.result(f"Renamed {result.previous} to {result.current}.")
    return 0


def cmd_printer_address(arg: str, address: str, port: int | None = None, access_code: str | None = None) -> int:
    row = _printer_named(arg)
    if row is None:
        return output.USAGE
    body: dict = {"address": address}
    if port is not None:
        body["port"] = port
    if row["family"] == "bambu":
        code = _secret_answer(access_code, f"Access Code of {row['name']} (on the printer: Settings > Network/LAN): ", "--access-code", "printer address")
        if code is None:
            return output.USAGE
        if not code:
            output.result("No Access Code entered; nothing changed.")
            return output.CANCELLED
        body["access_code"] = code
    elif access_code is not None:
        output.error(f"{row['name']} is a Klipper printer; it has no Access Code.")
        return output.USAGE
    hub = context._hub()
    r, rc = hub.call(hub.route("/printers/{serial}/address"), row["serial"], body)
    if rc is not None:
        return rc
    p = _entry(row)
    where = f"{p.host}:{p.port}" if p.family == "klipper" else p.ip
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "address": where, **({"note": r["note"]} if r.get("note") else {})})
    output.result(f"Saved. {row['name']} is at {where}.")
    if r.get("note"):
        output.note(r["note"])
    return 0


def cmd_printer_access_code(arg: str, access_code: str | None = None) -> int:
    row = _printer_named(arg)
    if row is None or _family_refusal(row, "bambu", "Access Code", f"sudo spoolwarden printer api-key {_quoted(row['name'])}"):
        return output.USAGE
    code = _secret_answer(access_code, f"New Access Code for {row['name']} (on the printer: Settings > Network/LAN): ", "--access-code", "printer access-code")
    if code is None:
        return output.USAGE
    if not code:
        output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "changed": False})
        output.result("Unchanged.")
        return 0
    hub = context._hub()
    _, rc = hub.call(hub.page.printer_code, row["serial"], {"access_code": code})
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "changed": True})
    output.result(f"Saved the Access Code of {row['name']}.")
    return 0


def cmd_printer_api_key(arg: str, api_key: str | None = None, clear: bool = False, yes: bool = False) -> int:
    row = _printer_named(arg)
    if row is None or _family_refusal(row, "klipper", "Moonraker API key", f"sudo spoolwarden printer access-code {_quoted(row['name'])}"):
        return output.USAGE
    if clear and api_key is not None:
        output.error("--clear and --api-key do not go together.", "use one of them.")
        return output.USAGE
    if clear:
        stop = context._confirm(
            f"Clear the Moonraker API key of {row['name']}? Spoolwarden then connects without a key. "
            "If Moonraker asks for one, the printer's test says so until a key is set.",
            f"clearing the API key of {row['name']}",
            yes=yes,
        )
        if stop is not None:
            return stop
        key = ""
    else:
        key = _secret_answer(api_key, f"Moonraker API key for {row['name']}: ", "--api-key", "printer api-key")
        if key is None:
            return output.USAGE
        if not key:
            output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "set": row["api_key"]})
            output.result("Unchanged.")
            return 0
    hub = context._hub()
    _, rc = hub.call(hub.route("/printers/{serial}/api_key"), row["serial"], {"key": key})
    if rc is not None:
        return rc
    output.emit({"ok": True, "serial": row["serial"], "name": row["name"], "set": bool(key)})
    output.result(f"Saved the API key of {row['name']}." if key else f"Cleared the API key of {row['name']}.")
    return 0


def cmd_printer_scan(subnet: str | None = None) -> int:
    from ..setup_console import printers_tab
    from ..setup_page import Refused

    hub = context._hub()
    try:
        hub.page._manager("klipper")
        net = printers_tab.scan_net(subnet)
    except Refused as e:
        return context._Hub.refused(e)
    with output.wait(f"Looking for Moonraker on {net}…"):
        r, rc = hub.call(hub.route("/printers/scan"), None, {"subnet": subnet})
    if rc is not None:
        return rc
    net, listed, lines = r["subnet"], [], []
    for f in r["found"]:
        p = registry.load()[f["serial"]]
        listed.append({**f, "id": p.serial, "name": registry.display_name(p)})
        where = f"{f['host']}:{f['port']}"
        lines.append(f"Found on {net}: {where} (added as {registry.display_name(p)})" if f["configured"] else f"Found on {net}: {where} (add it: sudo spoolwarden printer use {p.serial})")
    output.emit({"ok": True, "subnet": net, "found": listed})
    output.out_lines(lines or [f"No Moonraker found on {net}."])
    return 0
