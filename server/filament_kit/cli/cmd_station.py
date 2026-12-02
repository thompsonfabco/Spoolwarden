"""Weigh Station pairing, display flashing, Wi-Fi, and voice test CLI commands."""
from __future__ import annotations

import os
import subprocess
import sys
import time

from .. import config, modules, output, pairing, secret_input, spools_cli, steps, voice_cli
from ..core.constants import Timeouts
from . import context
from .cmd_certs import _fingerprint_lines
from .common import _err_line, _input_ended
from .registry import ArgSpec, CommandSpec

_STATION_SERVICE = "filament-kit-station.service"


def _port_check(port: str, boards: list[tuple[str, ...]], what: str) -> str | None:
    """Validate ``--port`` against discovered boards."""
    if not port.strip():
        output.error(
            "--port needs the board's port name; nothing was written.",
            ("use one of: " + ", ".join(b[0] for b in boards) + ".")
            if boards
            else "no board was found; plug it into this PC with a data cable (a charge-only cable shows nothing).",
        )
        return None
    want = os.path.realpath(port)
    for names in boards:
        if any(n == port or os.path.realpath(n) == want for n in names):
            return names[0]
    output.error(
        f"{port} is not one of the boards {what}; nothing was written.",
        ("use one of: " + ", ".join(b[0] for b in boards) + ".")
        if boards
        else "no such board was found; plug it into this PC with a data cable (a charge-only cable shows nothing).",
    )
    return None


def _paired_with_hub(link, result) -> None:
    output.emit({"ok": True, "address": link.host})
    output.result(f"Paired with the Hub at {link.host}.")
    rest = result.message.partition("Paired.")[2].strip().replace("modules enable station", "features on weigh-station")
    if rest and result.status != "paired_not_restarted":
        output.result(rest)


def cmd_station_pair(ask=input) -> int:
    """Pair this Weigh Station with the Hub using the pairing link."""
    from . import cmd_station as _self  # noqa: F401
    from ..station import server_api

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        return output.need_sudo(context._sudo_command("sudo spoolwarden weigh-station pair"))
    if ask is input and not output.terminal():
        output.error(
            "pairing asks for the link and for you to compare the fingerprint, and there is no terminal to ask.",
            "run it at a terminal:",
            cmd=context._sudo_command("sudo spoolwarden weigh-station pair"),
        )
        return output.USAGE
    no_terminal = (
        "sudo spoolwarden weigh-station pair needs a terminal: it asks for the link and for you to "
        "compare the fingerprint. Nothing was saved."
    )
    try:
        text = ask("Paste the link from the Hub (sudo spoolwarden pair --weigh-station): ")
    except (EOFError, RuntimeError, OSError):
        _err_line(no_terminal)
        return 1
    try:
        link = server_api.parse_link(text)
    except ValueError as e:
        _err_line(str(e))
        return 1

    def owner_compares(seen: str) -> bool:
        with output.shown():
            output.out_lines(_fingerprint_lines(seen))
        try:
            answer = ask("Does it match the fingerprint the Hub shows? [y/N] ")
        except (EOFError, RuntimeError, OSError):
            _err_line(no_terminal)
            return False
        return answer.strip().lower() in ("y", "yes")

    result = server_api.pair_with_link(link, confirm=owner_compares)
    if result.status == "declined":
        output.result("Not paired. Nothing changed.")
        return output.CANCELLED
    if result.status == "failed":
        _err_line(result.message)
        return 1
    if result.status == "paired_not_restarted":
        output.note(result.message)
    _paired_with_hub(link, result)
    return 0


def _stop_station_service(run, *, failure_note: str) -> tuple[bool, bool]:
    """Stop the station service if running; returns ``(was_active, stopped_ok)``."""
    was_active = run(["systemctl", "is-active", _STATION_SERVICE], check=False).returncode == 0
    with output.wait("Stopping the Weigh Station service…", programs=True):
        stopped = run(["systemctl", "stop", _STATION_SERVICE], check=False)
    if stopped.returncode not in (0, 5):
        _err_line(f"could not stop {_STATION_SERVICE} (systemctl exit {stopped.returncode}); {failure_note}")
        return was_active, False
    return was_active, True


def _restart_station_service(run, was_active: bool) -> None:
    if not was_active:
        return
    started = run(["systemctl", "start", _STATION_SERVICE], check=False)
    if started.returncode == 0:
        output.result("Started the Weigh Station service again.")
    else:
        output.error(
            f"could not start {_STATION_SERVICE} again (systemctl exit {started.returncode}).",
            "see why:",
            cmd=f"sudo journalctl -u {_STATION_SERVICE} -n 50",
        )


def _flash_and_verify(panel, port: str, version: str) -> int:
    with output.wait(f"Writing the firmware to {port}…", programs=True):
        result = panel.flash_panel_result(port, version)
    if not result.ok:
        _err_line(
            f"writing the firmware to {port} failed (esptool); the board may still be blank. Unplug and "
            "replug it, then run this again."
        )
        return 1
    time.sleep(Timeouts.LOCAL_FAST)
    ser = panel.open_panel(port)
    seen = ser.panel_version if ser else None
    if ser:
        ser.close()
    if seen != version:
        _err_line(
            f"{port} was written but does not answer with firmware {version}"
            + (f" (it says {seen})" if seen else "")
            + ". Unplug and replug it, then run this again."
        )
        return 1
    output.emit({"ok": True, "port": port, "version": version, **({"notice": result.notice} if result.notice else {})})
    output.out_lines(output.status_row("done", "The display answered."))
    if result.notice:
        output.out(output.fill(result.notice, command=spools_cli.COMMAND))
    return 0


def cmd_station_flash_panel(ask=input, run=subprocess.run, yes: bool = False, only_port: str | None = None) -> int:
    """Write the display firmware to a blank ESP32-C3 board."""
    from ..station import panel

    if not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden weigh-station flash-display"))
    if not yes and ask is input and not output.terminal():
        return output.no_terminal(
            "writing the firmware",
            context._sudo_command("sudo spoolwarden weigh-station flash-display") + " --yes",
        )
    was_active = False
    try:
        was_active, ok = _stop_station_service(run, failure_note="its panel port may look blank. Nothing was flashed.")
        if not ok:
            return 1
        version = panel.fw_version()
        if not version:
            _err_line("this station has no panel firmware bundled; nothing was flashed.")
            return 1
        ports = panel.blank_c3_ports()
        if only_port is not None:
            only_port = _port_check(only_port, [(p,) for p in ports], "weigh-station flash-display would write")
            if only_port is None:
                return output.USAGE
            ports = [only_port]
        if not ports:
            output.error(
                "no blank display board found on USB.",
                "plug the display in with a data cable, then run this again (a board that already runs the display firmware does not need flashing).",
            )
            return 1
        if yes and len(ports) > 1:
            output.error(
                "more than one board could be the intake panel: " + ", ".join(ports) + "; nothing was written.",
                "name the board with --port, for example --port " + ports[0] + ".",
            )
            return output.USAGE
        for port in ports:
            if only_port is None:
                print(f"Found a USB serial board on {port} that does not answer as the intake panel.")
            try:
                stop = context._confirm(
                    f"Write the intake panel firmware to {port}?",
                    "writing the firmware",
                    yes=yes,
                    ask=None if ask is input else ask,
                )
            except KeyboardInterrupt:
                output.result("\nNothing was flashed.")
                return 1
            if stop is None:
                return _flash_and_verify(panel, port, version)
        return output.CANCELLED
    finally:
        _restart_station_service(run, was_active)


def _speaker_count(speaker_range) -> int | None:
    if not speaker_range or len(speaker_range) < 2:
        return None
    return speaker_range[1] - speaker_range[0] + 1


def cmd_station_pair_local() -> int:
    """Pair a Weigh Station with the Hub on the same machine."""
    from ..station import server_api

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        return output.need_sudo(context._sudo_command("sudo spoolwarden weigh-station pair --local"))
    if "server" not in modules.enabled(config.load()):
        _err_line(
            "--local pairs a Weigh Station with the Hub on the same machine, and the Hub service is off "
            "here.\nfix: run sudo spoolwarden pair --weigh-station on the Hub, then sudo spoolwarden "
            "weigh-station pair here"
        )
        return 1
    try:
        result = server_api.pair_with_link(
            server_api.parse_link(pairing.issue(device_hint="station", scope="station").qr),
            step=steps.Steps(3).next,
        )
    except (pairing.PairingError, ValueError) as e:
        _err_line(str(e))
        return 1
    if result.status in ("failed", "paired_not_restarted"):
        print(result.message, file=sys.stderr)
    else:
        output.emit({"ok": True})
        output.result("The Weigh Station on this machine is paired with this Hub.")
    return 1 if result.status == "failed" else 0


def cmd_station_voice_test() -> int:
    """Play a short test message on the Weigh Station."""
    if not context._no_systemd() and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden weigh-station voice-test"))
    return voice_cli.cmd_voice_test(context._server_api)


def _open_panel_port(panel, station_state):
    for dev in station_state.panel_ttys():
        ser = panel.open_panel(dev)
        if ser:
            return ser
    return None


def _panel_wifi_disable(panel_setup, send, ser) -> None:
    done = panel_setup.disable(send if ser else None)
    output.emit({"ok": True, **done})
    output.out_lines(output.status_row("done", "The panel is back on the USB cable."))
    if not ser:
        output.out(spools_cli.CLI_PANEL_WIFI_OFF_NO_USB)
    elif not done["panel_forgotten"]:
        output.out(
            "The panel did not confirm that it forgot its Wi-Fi settings; its token is gone, so it can "
            "no longer connect."
        )


def _panel_wifi_enable(panel_setup, station_state, send, ser, *, ask, secret, address: str | None) -> int:
    if not ser:
        output.error("no panel answered on USB.", "plug the panel in with a data cable, then run this again.")
        return 1
    cfg = config.load()
    if not (station_state.tls_dir() / "key.pem").is_file():
        output.error(
            "the Weigh Station has no certificate yet.",
            "start it once, then run this again:",
            cmd="sudo systemctl start " + _STATION_SERVICE,
        )
        return 1
    _, _, fingerprint = station_state.ensure_cert()
    host = address or next(iter(pairing.local_ips()), "")
    try:
        ssid = ask("Wi-Fi name: ").strip()
        password = secret("Wi-Fi password (empty for an open network): ")
    except (EOFError, KeyboardInterrupt):
        return _input_ended()
    done = panel_setup.enable(
        send,
        version=getattr(ser, "panel_version", None),
        ssid=ssid,
        password=password,
        address=host,
        port=config.panel_port(cfg),
        fingerprint=fingerprint,
    )
    output.emit({"ok": True, **done})
    output.out_lines(output.status_row("done", "The panel is set up for Wi-Fi."))
    return 0


def cmd_station_panel_wifi(off: bool = False, ask=input, secret=None, run=subprocess.run, address: str | None = None) -> int:
    """Configure the Weigh Station display panel for Wi-Fi or back to USB."""
    from ..station import panel, panel_setup, state as station_state

    command = f"sudo {spools_cli.COMMAND} weigh-station panel-wifi" + (" --off" if off else "")
    if not context._is_root():
        return output.need_sudo(context._sudo_command(command))
    if not off and ask is input and not output.terminal():
        output.error(
            "setting up the panel asks for the Wi-Fi name and password, and there is no terminal to ask.",
            "run it at a terminal:",
            cmd=context._sudo_command(command),
        )
        return output.USAGE
    secret = secret or secret_input.ask
    was_active, ok = _stop_station_service(run, failure_note="its panel port may look busy. Nothing was changed.")
    if not ok:
        return 1
    ser = None
    try:
        with output.wait("Looking for the panel…", programs=True):
            ser = _open_panel_port(panel, station_state)

        def send(line):
            if line is not None:
                ser.write(line.encode() + b"\n")
            ser.timeout = Timeouts.HTTP_SHORT
            return ser.readline().decode(errors="replace")

        try:
            if off:
                _panel_wifi_disable(panel_setup, send, ser)
            else:
                rc = _panel_wifi_enable(panel_setup, station_state, send, ser, ask=ask, secret=secret, address=address)
                if rc != 0:
                    return rc
        except panel_setup.PanelSetupError as e:
            output.error(output.fill(str(e), command=spools_cli.COMMAND))
            return 1
        if ser:
            ser.close()
            ser = None
        return context._run_apply(pairing=False)
    finally:
        if ser:
            ser.close()
        _restart_station_service(run, was_active)


def cmd_station_pairing_state(old_spelling: bool = False) -> int:
    """Print whether this Weigh Station is paired with the Hub."""
    from ..station import server_api

    state = server_api.pairing_state()
    word, _, address = state.partition(" ")
    output.emit({"state": word, "address": address or None})
    if old_spelling:
        print(state)
    else:
        print({"paired": f"paired with {address}", "unpaired": "not paired", "unchecked": "not checked yet"}.get(word, state))
    return 0


def _handle_station_pair(args, **_kw) -> int:
    return cmd_station_pair_local() if args.local else cmd_station_pair()


def _handle_station_flash(args, **_kw) -> int:
    return cmd_station_flash_panel(yes=args.yes, only_port=args.port)


def _handle_station_voice(_args, **_kw) -> int:
    return cmd_station_voice_test()


def _handle_station_panel_wifi(args, **_kw) -> int:
    return cmd_station_panel_wifi(off=args.off, address=args.address)


def _handle_station_pairing_state(args, **_kw) -> int:
    return cmd_station_pairing_state(old_spelling=getattr(args, "old_spelling", False))


def _station_specs(name: str, *, alias: bool) -> tuple[CommandSpec, ...]:
    flash_name = "flash-panel" if alias else "flash-display"
    return (
        CommandSpec(
            path=(name,),
            help=(
                "the old spelling of weigh-station"
                if alias
                else "the Weigh Station on this computer: pair it, write its display, ask its pairing"
            ),
        ),
        CommandSpec(
            path=(name, "pair"),
            help="pair this Weigh Station with the Hub (the link comes from 'pair --weigh-station')",
            args=(ArgSpec(("--local",), {"action": "store_true", "help": "the Hub is this machine: no link, nothing to compare"}),),
            requires_root=True,
            handler=_handle_station_pair,
        ),
        CommandSpec(
            path=(name, flash_name),
            help="write the display firmware to a blank ESP32-C3 board, after you confirm the port",
            args=(
                ArgSpec(("--port",), {"help": "the board's serial port (/dev/ttyACM0): only that one is offered"}),
                ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
            ),
            requires_root=True,
            handler=_handle_station_flash,
        ),
        CommandSpec(
            path=(name, "pairing-state"),
            help="whether this Weigh Station is paired, as one line (paired, unpaired, unchecked in --json)",
            handler=_handle_station_pairing_state,
        ),
        CommandSpec(
            path=(name, "voice-test"),
            help="play a short test message on the Weigh Station",
            requires_root=True,
            handler=_handle_station_voice,
        ),
        CommandSpec(
            path=(name, "panel-wifi"),
            help="set the display panel up to reach the Weigh Station over Wi-Fi, or with --off back to the USB cable (root)",
            args=(
                ArgSpec(("--off",), {"action": "store_true", "help": "back to the USB cable: the panel forgets its Wi-Fi settings"}),
                ArgSpec(("--address",), {"help": "the Weigh Station's address as the panel reaches it (default: this computer's first)"}),
            ),
            requires_root=True,
            handler=_handle_station_panel_wifi,
        ),
    )


COMMANDS: tuple[CommandSpec, ...] = _station_specs("weigh-station", alias=False) + _station_specs("station", alias=True)
