"""Interactive Printers menu screens for ``spoolwarden config`` and ``printer menu``."""
from __future__ import annotations

import io

from .. import config, hostaddr, klipper_cli, menu_ui, moonraker_takeover, output, secret_input
from ..bridge import registry
from ..inventory_backends import configured_client
from . import common, context
from .common import _Ended, _secret
from .printer_map import _connect, cmd_printer_map, cmd_printer_report, cmd_printer_unpin

_BAMBU_KEYS = (
    ("c", "collect a report"),
    ("t", "test connection"),
    ("m", "map slots"),
    ("b", "map by loading filament"),
    ("v", "saved reports"),
    ("r", "rename"),
    ("e", "change address"),
    ("k", "replace Access Code"),
    ("u", "forget certificate"),
    ("f", "forget printer"),
)
_KLIPPER_KEYS = (
    ("t", "test connection"),
    ("d", "detect model and slots"),
    ("b", "map by loading filament"),
    ("r", "rename"),
    ("e", "change address"),
    ("k", "set or replace Moonraker API key"),
    ("n", "lane data"),
    ("x", "clear API key"),
    ("f", "forget printer"),
)
_FOUND_KEYS = (("u", "use this printer"), ("t", "test connection"), ("f", "dismiss"))
ACCESS_WHERE = "(on the printer: Settings > Network/LAN)"


def _printer_states() -> dict:
    api = context._server_api()
    if api is None:
        return {}
    try:
        return {p["id"]: p.get("state") for p in api.get("/api/printers").get("printers", [])}
    except Exception:  # noqa: BLE001
        return {}


def _printer_state_word(p, states: dict) -> str:
    if not p.configured:
        return "found, not added"
    st = states.get(p.serial)
    return "" if st is None else "connected" if st == "connected" else "offline"


def _printer_address(p) -> str:
    return f"{p.host}:{p.port}" if p.family == "klipper" else p.ip


def _printers_screen(ui) -> None:
    sep, show = output.sym("sep"), True
    while True:
        try:
            printers = list(registry.load().values())
        except registry.RegistryError as e:
            ui.error(str(e))
            return
        states = _printer_states()
        rows = []
        for p in printers:
            word = _printer_state_word(p, states)
            state = output.state(word, io.StringIO()) if word else ""
            kind = "Klipper" if p.family == "klipper" else "Bambu"
            rows.append(menu_ui.Row(registry.display_name(p), f"{kind:<8} {_printer_address(p)}  {state}".rstrip(), note="Enter opens this printer."))
        found = sum(1 for p in printers if not p.configured)
        sc = menu_ui.Screen(
            "printers",
            f"Printers{sep}{len(printers) - found} set up{sep}{found} found",
            rows,
            actions=(("a", "add a printer"), ("l", "look again")),
            leave="back",
            empty="No printers yet. Printers on your network appear here once they announce themselves.",
        )
        ev = ui.choose(sc, show)
        show = False
        if ev[0] == "eof":
            raise _Ended
        if ev[0] == "leave":
            return
        if ev[0] == "action":
            if ev[1] == "a":
                with ui.suspended():
                    _printer_add(ui)
            show = True
        elif ev[0] == "open":
            _printer_screen(ui, printers[ev[1]].serial)
            show = True


def _printer_add_klipper() -> None:
    from ..bridge.klipper import discovery

    host = hostaddr.clean(common._ask("Address: ") or "")
    port = common._ask("Port [7125]: ")
    name = (common._ask("Name (optional): ") or "").strip()
    key = _secret("Moonraker API key (optional): ").strip()
    bad = hostaddr.form_error(host) if host else "give the printer's address"
    if bad:
        output.error(str(bad))
        return
    try:
        number = int((port or "").strip() or 7125)
    except ValueError:
        output.error("the port is a number.", "give the port as digits, for example 7125.")
        return
    p = discovery.add(name, host, number)
    if key:
        registry.set_api_key(p.serial, key)
    output.out(f"Added {registry.display_name(p)}.")


def _printer_add_bambu() -> None:
    from .. import setup_page

    ip = hostaddr.clean(common._ask("IP address or name (e.g. 192.0.2.40 or printer.local): ") or "")
    code = _secret(f"Access Code {ACCESS_WHERE}: ").strip()
    name = (common._ask("Name (optional): ") or "").strip()
    serial = (common._ask("Serial (optional: read from the printer): ") or "").strip()
    model = (common._ask("Model (optional, e.g. H2D, X1C, P1S; it picks the camera): ") or "").strip()
    if not code:
        output.out("No Access Code entered; nothing added.")
        return
    if not ip:
        output.error("an address is needed.")
        return
    _, problem, note = hostaddr.inspect(ip)
    if problem:
        output.error(f"not added: {problem}.")
        return
    if note:
        output.note(f"{note}.")
    try:
        seen, why = setup_page.setup_serial(ip), ""
    except OSError as e:
        seen, why = None, f"the printer at {ip} did not answer ({type(e).__name__})"
    if seen and serial and seen.upper() != serial.upper():
        output.error(f"not added: the printer at {ip} names itself {seen}, not {serial.upper()}.", "check the address, or leave the serial empty to take the printer's own.")
        return
    serial = seen or serial
    if not serial:
        output.error(f"{why or f'the printer at {ip} did not name its serial'}, so it cannot be read.", "give the serial number; it is on the printer's label and in Bambu Studio.")
        return
    if not registry.SERIAL.fullmatch(serial):
        output.error(f"not added: {registry.BAD_SERIAL}.")
        return
    problem = registry.check_fields(serial, code)
    if problem:
        output.error(f"not added: {problem}.")
        return
    old = registry.load().get(serial)
    sm = configured_client(config.load()) if name and old is not None and old.configured else None
    added = registry.add_bambu(serial, name, model or (old.model if old else ""), ip, code, inventory_client=sm)
    output.out(f"Added {registry.display_name(added)}.")


def _printer_add(_ui) -> None:
    kind = common._ask("Add a Bambu Lab printer (b) or a Klipper printer (k)? [b]: ")
    if kind is None:
        raise _Ended
    try:
        if kind.strip().lower() in ("k", "klipper"):
            _printer_add_klipper()
        else:
            _printer_add_bambu()
    except (registry.RegistryError, ValueError) as e:
        output.error(str(e))


def _printer_keys(p, state: str) -> tuple[tuple[str, str], ...]:
    if not p.configured:
        return _FOUND_KEYS
    if p.family == "klipper":
        return _KLIPPER_KEYS
    keys = list(_BAMBU_KEYS)
    if state != "connected":
        return tuple(keys)
    keys[0], keys[1] = keys[1], keys[0]
    return tuple(keys)


def _printer_screen(ui, serial: str) -> None:
    sep, show = output.sym("sep"), True
    while True:
        p = registry.load().get(serial)
        if p is None:
            return
        word = _printer_state_word(p, _printer_states())
        facts = [
            f"{'Klipper' if p.family == 'klipper' else 'Bambu'}{sep}{_printer_address(p)}"
            + (f"{sep}{p.model}" if p.model else "")
            + (f"{sep}serial {p.serial}" if p.family != "klipper" else ""),
            (output.state(word, io.StringIO()) if word else "set up") + (f"{sep}certificate pinned" if p.cert_fp else ""),
        ]
        sc = menu_ui.Screen(f"printer-{serial}", f"Printers > {registry.display_name(p)}", [], intro=tuple(facts), actions=_printer_keys(p, word), leave="back", prompt="Number or letter: ")
        ev = ui.choose(sc, show)
        show = False
        if ev[0] == "eof":
            raise _Ended
        if ev[0] == "leave":
            return
        if ev[0] == "action":
            with ui.suspended():
                try:
                    gone = _printer_do(p, ev[1])
                except registry.RegistryError as e:
                    output.error(str(e))
                    gone = False
            if gone:
                return
            show = True


def _printer_do_auth_or_remove(p, letter: str) -> bool:
    name, serial = registry.display_name(p), p.serial
    if letter == "k" and p.family == "klipper":
        key = _secret(f"Moonraker API key for {name}: ").strip()
        if key:
            registry.set_api_key(serial, key)
            output.out(f"Stored the API key of {name}.")
        else:
            output.out("Unchanged.")
    elif letter == "k":
        code = _secret(f"New Access Code for {name} {ACCESS_WHERE}: ").strip()
        problem = registry.check_fields(serial, code) if code else None
        if not code:
            output.out("Unchanged.")
        elif problem:
            output.error(f"nothing changed: {problem}.")
        else:
            registry.set_code(serial, code, replace=True)
            output.out(f"Replaced the Access Code of {name}.")
    elif letter == "n":
        mode = (common._ask(f"Lane data of {name} (auto, on or off) [{p.lane_data}]: ") or "").strip().lower()
        if mode in registry.LANE_DATA:
            registry.set_lane_data(serial, mode)
            output.out(f"{name}: lane_data {mode}.")
        else:
            output.out("Unchanged.")
    elif letter == "x":
        stop = context._confirm(
            f"Clear the Moonraker API key of {name}? Spoolwarden then connects without a key. If Moonraker asks for one, the printer's test says so until a key is set.",
            f"clearing the API key of {name}",
            yes=False,
            ask=common._ask,
        )
        if stop is None:
            registry.set_api_key(serial, "")
            output.out(f"Cleared the API key of {name}.")
    elif letter == "f":
        if not p.configured:
            stop = context._confirm(f"Dismiss {name}? It leaves this list. A new scan may find it again.", f"dismissing {name}", yes=False, ask=common._ask)
            word = "Dismissed"
        else:
            what = "its Moonraker API key, if one is saved." if p.family == "klipper" else "its Access Code. To use it again, add it again."
            stop = context._confirm(f"Forget {name}? Spoolwarden stops connecting to it and deletes {what}", f"forgetting {name}", yes=False, ask=common._ask)
            word = "Forgot"
        if stop is None:
            try:
                registry.remove(serial)
            except registry.RenameBlocked as e:
                output.error(str(e))
                return False
            output.out(f"{word} {name}.")
            for note in moonraker_takeover.take_notes():     # what the Klipper listener did, or what still has access
                output.note(note)
            return True
    return False


def _printer_do(p, letter: str) -> bool:
    name, serial = registry.display_name(p), p.serial
    if letter == "c":
        cmd_printer_report(serial, context._default_manager)
    elif letter == "m":
        cmd_printer_map(serial, context._default_manager)
    elif letter == "b":
        cmd_printer_map(serial, context._default_manager, manual=True)
    elif letter == "u" and p.configured:
        cmd_printer_unpin(serial)
    elif letter == "u":
        if p.family == "klipper":
            registry.configure_klipper(serial)
            output.out(f"Using {name}.")
            return False
        code = _secret(f"Access Code of {name} {ACCESS_WHERE}: ").strip()
        problem = registry.check_fields(serial, code) if code else None
        if not code:
            output.out("No Access Code entered; nothing added.")
        elif problem:
            output.error(f"not added: {problem}.")
        else:
            registry.set_code(serial, code)
            output.out(f"Added {name}.")
    elif letter == "t":
        _printer_test(p)
    elif letter == "d":
        output.out(f"{name} ({p.host}:{p.port})")
        klipper_cli._describe(p)
    elif letter == "v":
        found = sorted((config.paths().state / "printers" / serial).glob("printer-report-*.xml"))
        output.out_lines([f"  {f}" for f in found] if found else [f"No saved reports for {name}."])
    elif letter == "r":
        new = (common._ask("New name: ") or "").strip()
        if new:
            try:
                sm = configured_client(config.load()) if p.family == "bambu" and p.configured else None
                result = registry.rename_with_result(serial, new, inventory_client=sm)
            except registry.RenameBlocked as e:
                output.error(str(e))
            else:
                if result is None:
                    output.error("Printer no longer found.")
                elif not result.changed:
                    output.out("Unchanged.")
                elif result.previous == result.current:
                    output.out(f"Rename completed for {result.current}.")
                else:
                    output.out(f"Renamed {result.previous} to {result.current}.")
        else:
            output.out("Unchanged.")
    elif letter == "e":
        _printer_address_change(p)
    else:
        return _printer_do_auth_or_remove(p, letter)
    return False


def _printer_address_change(p) -> None:
    name = registry.display_name(p)
    host = hostaddr.clean(common._ask(f"Address of {name} [{_printer_address(p)}]: ") or "")
    if not host:
        output.out("Unchanged.")
        return
    bad = hostaddr.form_error(host)
    if bad:
        output.error(str(bad))
        return
    if p.family == "klipper":
        port = common._ask(f"Port [{p.port}]: ")
        registry.set_address(p.serial, host, int(port.strip()) if (port or "").strip().isdigit() else None)
        output.out(f"Changed the address of {name}.")
        return
    code = _secret(f"Access Code of {name} {ACCESS_WHERE}: ").strip()
    if not code:
        output.out("No Access Code entered; nothing changed.")
        return
    problem = registry.check_fields(p.serial, code)
    if problem:
        output.error(f"nothing changed: {problem}.")
        return
    pinned = p.cert_fp
    registry.set_address(p.serial, host)
    registry.set_code(p.serial, code, replace=True)
    if pinned:
        registry.pin(p.serial, pinned)
    output.out(f"Changed the address of {name}.")


def _printer_test(p) -> None:
    name = registry.display_name(p)
    if p.family == "klipper":
        with output.wait(f"Asking {name}…"):
            d = klipper_cli.detect(p, spoolman=False)
        output.out(f"{output.state('connected')} {name} answers at {p.host}:{p.port}." if d["ok"] else d["message"])
        return
    state = _printer_states().get(p.serial)
    if state is not None:
        output.out(f"{name}: {output.state('connected') if state == 'connected' else output.state('offline')}")
        return
    m = context._default_manager(p.serial)
    try:
        why = _connect(m, p.serial)
    finally:
        m.stop()
    if why:
        output.error(why)
    else:
        output.out(f"{output.state('connected')} {name} answers at {p.ip}.")


def cmd_printer_menu() -> int:
    if not output.numbered() and not menu_ui._stdin_tty():
        output.error("printer menu is a menu, and there is no terminal to ask on.", "run it again with --numbered, giving the answers on standard input.")
        return output.USAGE
    try:
        with menu_ui.open_ui(common._ask, secret_input.ask) as ui:
            try:
                _printers_screen(ui)
            except _Ended:
                pass
    except KeyboardInterrupt:
        return output.INTERRUPTED
    return 0
