"""USB and PlatformIO Tag Reader flashing helpers."""
from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path

from .. import config, hostlayout, output, steps
from ..core.constants import Timeouts
from . import context
from .cmd_station import _port_check
from .common import _err_line

_STATION_SERVICE = "filament-kit-station.service"
_RUNNING = ("active", "activating", "reloading")    # the `is-active` answers of a station that is up or coming up
_owed: list[str] = []       # the station, while this flash still has to bring it up again
_failed: list[str] = []     # the station, once a start of it in this flash ended with an error


def _token_store(reader_tokens):
    """Recheck token access after prompts, USB work or a failed flash."""
    reader_tokens.guard_tokens()
    return reader_tokens.TokenStore()


def _port_hint(who) -> str:
    name = who.name if who else "you"
    return (
        f". If it could not open the serial port: {name} must be in the dialout group "
        f"(sudo usermod -aG dialout {name if who else '$USER'}, then log in again)"
    )


class _StationBusy(Exception):
    """filament-kit-station.service could not be stopped, so it may still hold the serial ports."""


def _ask(run, *cmd: str) -> subprocess.CompletedProcess:
    return run(["systemctl", *cmd], check=False, capture_output=True, text=True, timeout=Timeouts.HTTP_MEDIUM)


def _state(run) -> tuple[bool, str]:
    """Whether the station is up or coming up, and what `is-active` said."""
    asked = _ask(run, "is-active", _STATION_SERVICE)
    said = (asked.stdout or "").strip()
    return asked.returncode == 0 or said in _RUNNING, said


def _was_wanted(run) -> bool:
    """Up, coming up, or with a start queued: a station waiting for a unit it is ordered after is "inactive"."""
    if _state(run)[0]:
        return True
    jobs = _ask(run, "list-jobs", "--no-legend", _STATION_SERVICE).stdout or ""     # "id unit type state"
    return any(line.split()[1:3] in ([_STATION_SERVICE, "start"], [_STATION_SERVICE, "restart"])
               for line in jobs.splitlines())


def _start_station(run, late: list[str]) -> None:
    """Start the station again, and say so when it is not running afterwards. `late` is filled then."""
    by_hand = f"Start it with: sudo systemctl start {_STATION_SERVICE}"    # for the owner
    try:
        code = run(["systemctl", "start", _STATION_SERVICE], check=False,
                   timeout=hostlayout.UNIT_START_TIMEOUT_S).returncode
        up, state = _state(run) if code == 0 else (False, "")
    except subprocess.TimeoutExpired:       # systemd goes on with it
        late.append(_STATION_SERVICE)
        output.note(hostlayout.still_starting(_STATION_SERVICE))
        return
    except (OSError, subprocess.SubprocessError) as e:
        _failed.append(_STATION_SERVICE)
        output.note(f"could not start {_STATION_SERVICE} again: {e}. {by_hand}")
        return
    if code != 0:
        _failed.append(_STATION_SERVICE)
        output.note(f"{_STATION_SERVICE} did not start again (systemctl exit {code}). {by_hand}")
    elif not up:
        late.append(_STATION_SERVICE)
        output.note(f"{_STATION_SERVICE} is not running again ({state or 'no state'}). {by_hand}")
    else:
        _owed.clear()


@contextlib.contextmanager
def _station_stopped(run=subprocess.run):
    """Stop the station for the block and start it again. Yields a list that is not empty afterwards when the station
    is not known to run again, or a start of it in this flash ended with an error."""
    late: list[str] = []
    if context._no_systemd():
        yield late
        return
    if not context._is_root():
        output.note(
            f"not root, so {_STATION_SERVICE} (if it runs) is not stopped and may hold the board's port; run with "
            "sudo for a reliable check."
        )
        yield late
        return
    try:
        # One owed from the board question is started again, whatever became of it since.
        wanted = _was_wanted(run) or bool(_owed)
    except FileNotFoundError:
        yield late
        return
    except (OSError, subprocess.SubprocessError) as e:
        raise _StationBusy(f"could not ask systemd about {_STATION_SERVICE} ({e}). Nothing was flashed.")
    if wanted and not _owed:
        _owed.append(_STATION_SERVICE)
    try:
        try:
            stopped = run(["systemctl", "stop", _STATION_SERVICE], check=False, timeout=Timeouts.SYSTEM_OP)
        except (OSError, subprocess.SubprocessError) as e:
            raise _StationBusy(f"could not stop {_STATION_SERVICE} ({e}). Nothing was flashed.")
        if stopped.returncode not in (0, 5):
            raise _StationBusy(
                f"could not stop {_STATION_SERVICE} (systemctl exit {stopped.returncode}); it may hold the "
                "board's port. Nothing was flashed."
            )
        yield late
    finally:
        if wanted:
            _start_station(run, late)
        late.extend(_failed)


def _answers_as_panel(port: str) -> bool:
    try:
        from ..station import panel

        ser = panel.open_panel(port)
    except Exception:  # noqa: BLE001
        return False
    if ser:
        ser.close()
    return ser is not None


def _refuse_panel_board(port: str, explicit: bool, found, run=None) -> int | None:
    _owed.clear()
    _failed.clear()
    try:
        with _station_stopped(run) if run else _station_stopped():
            is_panel = _answers_as_panel(port)
    except _StationBusy as e:
        _err_line(str(e))
        return 1
    if not is_panel:
        return None
    said = f"{port} answers as the intake station's button panel, not a reader; nothing was written."
    if explicit:
        others = [r.port for r in found if r.port != port]
        output.error(
            said,
            ("use one of: " + ", ".join(others) + ".")
            if others
            else "plug the reader into this PC with a data cable (a charge-only cable shows nothing).",
        )
        return output.USAGE
    _err_line(said + " Plug the reader in, or name its port with --port.")
    return 1


def _wifi_password(a, ask_secret) -> str | None:
    if getattr(a, "password", None) == "-":
        try:
            return sys.stdin.readline().rstrip("\r\n")
        except (OSError, ValueError):
            return ""
    password = ask_secret("Its Wi-Fi password: ")
    if ask_secret("The password again: ") != password:
        _err_line("the two passwords differ; nothing was changed")
        return None
    return password


def _ask_choice(ask, prompt: str, choices: dict[str, str], default: str) -> str | None:
    for _ in range(3):
        try:
            got = ask(prompt).strip().lower()
        except (EOFError, RuntimeError, OSError):
            return None
        if not got:
            return default
        if got in choices:
            return choices[got]
        print("Please answer " + " or ".join(sorted(choices)) + ".")
    return None


def _pick_usb_port(a, found, answers, ask, yes: bool) -> tuple[str | None, int]:
    explicit = a.port is not None
    if explicit:
        port = _port_check(a.port, [(r.port, r.by_id or r.port) for r in found], "reader setup would write")
        return (port, 0) if port is not None else (None, output.USAGE)
    if not found:
        _err_line(
            "no ESP32 board on this server's USB. Plug the reader in with a data cable (a "
            "charge-only cable shows nothing), or name the port with --port."
        )
        return None, 1
    if len(found) == 1:
        print(f"Found an ESP32 board on {found[0].by_id or found[0].port}.")
        return found[0].port, 0
    if answers is not None:
        _err_line("there are several ESP32 boards on this server's USB: pick the Printer Station's port on the setup page; nothing was changed")
        return None, 1
    if yes:
        output.error(
            "there are several ESP32 boards on this server's USB: " + ", ".join(r.port for r in found) + "; nothing was written.",
            "name the reader's board with --port, for example --port " + found[0].port + ".",
        )
        return None, output.USAGE
    for i, r in enumerate(found, 1):
        print(f"  {i}. {r.by_id or r.port} ({r.product})")
    pick = _ask_choice(ask, "Which one is the reader? [number] ", {str(i): r.port for i, r in enumerate(found, 1)}, "")
    if not pick:
        _err_line("no board picked; nothing was changed")
        return None, 1
    return pick, 0


def _load_reader_targets(a, rs):
    try:
        base = a.base.rstrip("/") if a.base else rs.reader_base(config.load())
        if not base.startswith("https://"):
            raise rs.SetupError("--base must be an https address plus /reader")
        home = None if a.base else rs.home_settings(getattr(a, "printer", None) or "")
        key_pem, real_key = rs.pubkey(Path(a.ota_pubkey).read_text(encoding="utf-8") if a.ota_pubkey else rs.default_ota_pubkey())
        token = Path(a.token_file).read_text(encoding="utf-8").strip() if a.token_file else None
        return (base, home, key_pem, real_key, token), 0
    except rs.UnknownPrinter as e:
        _err_line(str(e))
        return None, output.USAGE
    except (rs.SetupError, OSError) as e:
        _err_line(str(e))
        return None, 1


def _confirm_usb_flash(a, ask, port: str, yes: bool) -> int | None:
    if getattr(a, "pending", False):
        return None
    if not yes and ask is input and not output.terminal():
        return output.no_terminal("writing the firmware", context._sudo_command("sudo spoolwarden reader setup") + " --yes")
    try:
        return context._confirm(
            f"Write the reader firmware to {port}? What is on the board now is replaced.",
            "writing the firmware",
            yes=yes,
            ask=None if ask is input else ask,
        )
    except KeyboardInterrupt:
        output.result("\nNothing was flashed.")
        return 1


def _reader_setup_usb(a, ask, ask_secret, run=subprocess.run) -> int:
    from .. import reader_flash as rf
    from .. import reader_setup as rs
    from .. import reader_tokens

    if not a.token_file and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden tag-reader flash"))
    answers = None
    if getattr(a, "pending", False):
        answers = rf.take_pending()
        if answers is None:
            _err_line("no answers from the setup page (or they were older than 15 minutes); start it again there")
            return 1
        a.ssid, a.port = str(answers.get("ssid") or ""), answers.get("port") or a.port
        a.buzzer, a.name = answers.get("buzzer") or "high", answers.get("name") or a.name
        a.printer = answers.get("printer") or ""
        typed = str(answers.get("pass") or "")
        ask_secret = lambda _prompt: typed
    if rf.bundled_image() is None:
        _err_line("this kit has no Printer Station firmware bundled (reader/firmware); update the kit, or build one yourself with --source <checkout>/reader")
        return 1
    job = steps.Steps(5)
    job.next("Finding the board")
    found = rs.find_readers()
    yes = bool(getattr(a, "yes", False))
    port, rc = _pick_usb_port(a, found, answers, ask, yes)
    if port is None:
        return rc
    refused = _refuse_panel_board(port, a.port is not None, found, run)
    if refused is not None:
        return refused
    targets, rc = _load_reader_targets(a, rs)
    if targets is None:
        return rc
    base, home, key_pem, real_key, token = targets
    return _finish_usb_flash(a, rs, rf, reader_tokens, ask, ask_secret, run, job, port, base, home, key_pem, real_key, token, yes)


def _finish_usb_flash(a, rs, rf, reader_tokens, ask, ask_secret, run, job, port, base, home, key_pem, real_key, token, yes: bool) -> int:
    try:
        ssid = a.ssid or ask("Wi-Fi name the reader joins: ").strip()
    except (EOFError, RuntimeError, OSError):
        _err_line("reader setup needs a terminal to ask you; nothing was changed")
        return 1
    password = _wifi_password(a, ask_secret)
    if password is None:
        return 1
    buzzer = a.buzzer or _ask_choice(
        ask,
        "Its buzzer: a [b]are buzzer (high-triggered, as in the parts list) or a buzzer with a [d]river board (low-triggered)? [b] ",
        {"b": "high", "bare": "high", "h": "high", "high": "high", "d": "low", "driver": "low", "l": "low", "low": "low"},
        "high",
    )
    if buzzer is None:
        _err_line("no answer for the buzzer; nothing was changed")
        return 1
    try:
        rs.secrets_h(ssid, password, base, token or "x" * 43, key_pem, home=home)
    except rs.SetupError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    stop = _confirm_usb_flash(a, ask, port, yes)
    if stop is not None:
        return stop
    tid = None
    if token is None:
        try:
            tid, token = _token_store(reader_tokens).issue(a.name or "printer-station")
        except reader_tokens.TokenFileError as e:
            _err_line(f"{e}; nothing was changed")
            return 1
    settings = {"ssid": ssid, "pass": password, "base": base, "token": token, "buzzer_low": buzzer == "low", **(home or {})}
    if real_key:
        settings["ota_key"] = key_pem
    try:
        with _station_stopped(run) as late:
            result = rf.setup(port, settings, reflash=bool(getattr(a, "reflash", False)), run=run, step=job.next)
    except _StationBusy as e:
        if tid:
            _token_store(reader_tokens).revoke(tid)
        _err_line(f"{e}" + (" The new token was removed." if tid else ""))
        return 1
    if not result.ok:
        if tid:
            _token_store(reader_tokens).revoke(tid)
        _err_line(f"{result.message}" + ("; the new token was removed" if tid else ""))
        return 1
    print(result.message)
    if tid:
        output.out(f"Reader token {tid} ({a.name or 'printer-station'}). Remove it later with: sudo spoolwarden tag-reader revoke {tid}")
    if late and getattr(a, "pending", False):     # the Hub page's job: its exit code alone reads as a failed flash
        # `_owed` still holds the station only when it does not run now; an earlier failed start alone is not that
        print(f"==> station not started {_STATION_SERVICE}" if _owed else "==> reader flashed", flush=True)
    print(f"Buzzer: {buzzer}-triggered. Unplug it from the server and power it where it lives; it keeps its settings.")
    if not real_key:
        print("Note: without --ota-pubkey it refuses updates over Wi-Fi; running this again with the board plugged in here updates it.")
    return output.FAILED if late else 0
