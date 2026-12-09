"""Printer slot-mapping, report collection, and certificate-unpin CLI helpers."""
from __future__ import annotations

import signal
import sys
import time

from .. import config, hostlayout, output, secret_input
from ..bridge import registry
from . import context, printer_manual_map
from .common import CONNECT_POLL, CONNECT_WAIT, REPORT_WAIT, _err_line

STOP_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")
NOT_CONNECTED = {
    "wrong_code": "the printer refused its Access Code; enter it again (sudo spoolwarden config, Printers)",
    "cert_changed": "the printer's certificate changed; add it again with its Access Code (sudo spoolwarden config, Printers)",
}


def _on_stop_signals(handler) -> dict:
    old = {}
    for name in STOP_SIGNALS:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            old[sig] = signal.signal(sig, handler)
        except (ValueError, OSError):
            pass
    return old


def _restore_signals(old: dict) -> None:
    for sig, h in old.items():
        try:
            signal.signal(sig, h)
        except (ValueError, OSError):
            pass


def _secret_answer(given: str | None, prompt: str, flag: str, doing: str) -> str | None:
    if given == "-":
        try:
            return sys.stdin.readline().strip()
        except (OSError, ValueError):
            return ""
    if not output.json_mode():
        try:
            return secret_input.ask(prompt).strip()
        except (EOFError, RuntimeError, OSError):
            pass
    output.error(
        f"{doing} needs it, and " + ("--json does not ask." if output.json_mode() else "there is no terminal to ask."),
        f"give it on standard input with {flag} -.",
    )
    return None


def _print_map_view(serial: str, v: dict, stopped: list) -> int:
    output.emit({**v, "ok": not stopped and v.get("outcome") in ("confirmed", "partial")})
    for s in v.get("slots") or []:
        where = "no number yet" if s.get("global") is None else f"printer slot {s['global']}"
        print(f"  {s['label']}: AMS {s['ams_id']} tray {s['tray_id']} -> {where}")
    for prob in v.get("problems") or []:
        print(f"  problem: {prob}")
    for note in v.get("notes") or []:
        print(f"  note: {note}")
    if v.get("report_wanted"):
        output.out(f"  {v.get('report_why') or 'A printer report would help.'} To collect one: sudo spoolwarden printer report {serial}")
    if stopped:
        print("Mapping stopped. Any slot listed above as not restored may still hold a test colour; the next mapping run restores it first.")
        return 130 if stopped[0] == getattr(signal, "SIGINT", None) else 1
    print(v["outcome_text"])
    if v.get("next_step"):
        print(f"Next: {v['next_step']}")
    return 0 if v["outcome"] in ("confirmed", "partial") else 1


def _map_via_server(api, serial: str) -> int:
    from ..web.slots import SlotError

    try:
        api.post(f"/api/printers/{serial}/map", {})
    except SlotError as e:
        _err_line(str(e))
        return 1
    stopped: list = []

    def on_signal(signum, _frame):
        first = not stopped
        stopped.append(signum)
        if first:
            try:
                print("\n  Stopping: putting the slots back first (this takes a few seconds) ...", flush=True)
                api.post(f"/api/printers/{serial}/map/stop", {})
            except (OSError, RuntimeError, SlotError):
                pass

    old = _on_stop_signals(on_signal)
    seen = None
    try:
        with output.wait(f"Mapping the slots of {printer_manual_map._printer_name(serial)}…"):
            while True:
                try:
                    v = api.get(f"/api/printers/{serial}/map")
                except SlotError as e:
                    _err_line(str(e))
                    return 1
                if v.get("state") == "running":
                    if v.get("step") and v["step"] != seen:
                        seen = v["step"]
                        print(f"  {seen}", flush=True)
                    time.sleep(1.0)
                    continue
                break
    finally:
        _restore_signals(old)
    return _print_map_view(serial, v, stopped)


def _connect(m, serial: str) -> str | None:
    m.sync()
    p = registry.load().get(serial)
    name = registry.display_name(p) if p else serial
    deadline = time.monotonic() + CONNECT_WAIT
    with output.wait(f"Connecting to {name}" + (f" at {p.ip}" if p and p.ip else "") + "…"):
        state = m.wait_settled(serial, CONNECT_WAIT)
        while state not in ("connected", *NOT_CONNECTED, "not_configured") and time.monotonic() < deadline:
            time.sleep(min(CONNECT_POLL, max(0.0, deadline - time.monotonic())))
            state = m.state(serial)
    if state != "connected":
        return NOT_CONNECTED.get(state, "the printer did not answer; check that it is on and on the network ({state})").format(serial=serial, state=state)
    with output.wait(f"Waiting for {name} to report…"):
        report = m.wait_report(serial, lambda r: "gcode_state" in r, REPORT_WAIT)
    if report is None:
        return "the printer connected but sent no report; try again in a moment"
    return None


def cmd_printer_map(serial: str, manager_factory, manual: bool = False, yes: bool = False) -> int:
    from ..bridge import mapping
    from ..bridge.connection import PrinterOffline, UnknownPrinter
    from ..bridge.slottest import PrinterBusy

    p = registry.load().get(serial)
    if p is None or not p.configured:
        _err_line(f"no printer {serial} is set up (see: sudo spoolwarden config, Printers)")
        return output.USAGE
    if manual:
        api = context._server_api()
        if api is None:
            _err_line("map by loading filament needs the running kit server.\nfix: sudo systemctl start "
                      + hostlayout.HUB_UNIT.removesuffix(".service"))
            return output.HUB_DOWN
        return printer_manual_map._manual_map_via_server(api, serial)
    if p.family != "bambu":
        _err_line(f"{registry.display_name(p)} is a Klipper printer; Klipper printers are mapped by loading filament: spoolwarden printer map --manual {serial}")
        return 1
    name = registry.display_name(p)
    stop = context._confirm(
        f"Map the slots of {name}? The printer changes its slot colours briefly and runs a short job with no motion. The colours are put back afterwards.",
        f"mapping the slots of {name}",
        yes=yes,
    )
    if stop is not None:
        return stop
    print(f"Mapping the slots of {name}. Each slot's colour changes briefly and the printer runs a job with no heating and no motion.")
    api = context._server_api()
    if api is not None:
        return _map_via_server(api, serial)
    return _map_direct(serial, p, manager_factory, mapping, PrinterOffline, UnknownPrinter, PrinterBusy)


def _map_direct(serial: str, p, manager_factory, mapping, PrinterOffline, UnknownPrinter, PrinterBusy) -> int:
    m = manager_factory(serial)
    stopped: list = []
    try:
        why = _connect(m, serial)
        if why:
            _err_line(why)
            return 1
        mapper = mapping.Mapper(m)

        def on_signal(signum, _frame):
            first = not stopped
            stopped.append(signum)
            mapper.abort(serial)
            if first:
                try:
                    print("\n  Stopping: putting the slots back first (this takes a few seconds) ...", flush=True)
                except (OSError, RuntimeError):
                    pass

        old = _on_stop_signals(on_signal)
        try:
            with output.wait(f"Mapping the slots of {registry.display_name(p)}…"):
                v = mapper.run(serial, on_step=lambda t: print(f"  {t}", flush=True))
        except mapping.LoadRunning:
            _err_line("a spool is being loaded into this printer; try again in a moment")
            return 1
        except mapping.AlreadyRunning:
            _err_line("slot mapping is already running for this printer")
            return 1
        except mapping.CertChanged:
            _err_line("the printer's certificate changed. If you reset the printer or its mainboard was replaced, add it again with its Access Code. If not, something else may be answering at the printer's address: check the printer's IP before re-adding")
            return 1
        except PrinterBusy as e:
            _err_line(f"the printer is busy ({e}); try again once it is idle")
            return 1
        except (PrinterOffline, UnknownPrinter):
            _err_line("the printer is offline (or its Access Code is wrong); check that it is on and on the network")
            return 1
        except Exception as e:
            from ..plugins.print_management import control_gate

            if isinstance(e, control_gate.ControlBlocked):
                _err_line(str(e))
                return 1
            raise
        finally:
            _restore_signals(old)
    finally:
        m.stop()
    return _print_map_view(serial, v, stopped)


def _report_said(r: dict) -> int:
    output.emit({"ok": True, **r})
    if not r.get("live", True):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["saved_until"])) if r.get("saved_until") else "unknown"
        print(f"The printer could not be reached: this report is built from what the kit saved (newest record {when}), without the printer's own live state.")
    print(f"Printer report saved: {r['path']}")
    print("It holds no serial, address, name or account id. Attach it to a 'Printer report' issue on the project's GitHub.")
    return 0


def cmd_printer_report(serial: str, manager_factory) -> int:
    from ..bridge import mapping
    from ..bridge.connection import PrinterOffline, UnknownPrinter

    p = registry.load().get(serial)
    if p is None or not p.configured or p.family != "bambu":
        _err_line(f"no Bambu printer {serial} is set up here")
        return output.USAGE
    api = context._server_api()
    if api is not None:
        from ..web.slots import SlotError
        try:
            with output.wait(f"Collecting a report from {registry.display_name(p)}…"):
                r = api.post(f"/api/printers/{serial}/report", {})
        except SlotError as e:
            _err_line(str(e))
            return 1
        return _report_said({**r, "path": str(config.paths().state / "printers" / serial / r["name"])})
    m = manager_factory(serial)
    try:
        why = _connect(m, serial)
        r = mapping.Mapper(m).report(serial)
    except (PrinterOffline, UnknownPrinter):
        _err_line(f"{why or 'the printer cannot be reached'}; and the kit has saved nothing about it yet (no slot map, no mapping run), so there is no report to make")
        return 1
    finally:
        m.stop()
    if why and not r.get("live", True):
        print(f"Not reached: {why}.")
    return _report_said(r)


def cmd_printer_unpin(serial: str, yes: bool = False, access_code: str | None = None) -> int:
    p = registry.load().get(serial)
    if p is None:
        _err_line(f"no printer {serial}")
        return output.USAGE
    if p.family != "bambu":
        _err_line(f"{registry.display_name(p)} is a Klipper printer; it has no certificate to forget.")
        return 1
    if not p.configured:
        _err_line(f"{serial} is not set up here; add it with its Access Code first")
        return 1
    name = p.name or serial
    stop = context._confirm(
        f"Forget the certificate of {name}? The next connection trusts whatever certificate answers at {p.ip or 'its address'} and remembers it. Do this only after the printer was reset or replaced.",
        f"forgetting the certificate of {name}",
        yes=yes,
    )
    if stop is not None:
        return stop
    code = _secret_answer(access_code, f"Access Code of {name} (on the printer: Settings > Network/LAN): ", "--access-code", "printer forget-certificate")
    if code is None:
        return output.USAGE
    if not code:
        output.result("No Access Code entered; nothing changed.")
        return output.CANCELLED
    problem = registry.check_fields(serial, code)
    if problem:
        _err_line(f"nothing changed: {problem}")
        return 1
    registry.set_code(serial, code, replace=True)
    output.emit({"ok": True, "serial": serial, "name": name})
    output.result(f"Forgot the certificate of {name}; the next connection pins the one it presents.")
    return 0
