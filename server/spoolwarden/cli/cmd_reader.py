"""Tag Reader token management and firmware flashing CLI commands."""
from __future__ import annotations

import os
from pathlib import Path

from .. import config, klipper_cli, output, secret_input
from . import context, reader_usb
from .cmd_station import _port_check
from .common import _err_line
from .reader_usb import (
    _StationBusy,
    _answers_as_panel,
    _load_reader_targets,
    _port_hint,
    _reader_setup_usb,
    _refuse_panel_board,
    _wifi_password,
)
from .registry import ArgSpec, CommandSpec


def cmd_reader(action: str, name: str | None = None, ref: str | None = None, yes: bool = False) -> int:
    """Manage Tag Reader tokens (``new-token``, ``list``, ``revoke``)."""
    from .. import reader_tokens

    if action in ("token", "revoke") and not context._is_root():
        return output.need_sudo(
            context._sudo_command(f"sudo spoolwarden tag-reader {'new-token' if action == 'token' else action}")
        )
    store = reader_usb._token_store(reader_tokens)
    try:
        if action == "token":
            tid, tok = store.issue(name)
            context._hub_audit(f"reader token {tid} made")
            output.emit({"ok": True, "id": tid, "name": reader_tokens._clean_name(name), "token": tok})
            output.out(f"New Tag Reader token {tid} ({reader_tokens._clean_name(name)}):")
            output.out_lines([tok])
            output.out("Shown only this once. tag-reader flash puts it on the reader for you.")
            return 0
        if action == "tokens":
            rows = store.list()
            output.emit(rows)
            if not rows:
                output.out("No Tag Reader tokens.")
                output.out("Make one: sudo spoolwarden tag-reader new-token --name bench")
                return 0
            output.out_lines(output.table(["ID", "Name", "Made"], [[t["id"], t["name"], t["created"]] for t in rows], long=1, whole=True))
            return 0
        rows = store.list()
        hit = [t for t in rows if t["id"] == ref] or [t for t in rows if t["name"] == ref]
        if len(hit) == 1:
            tid = hit[0]["id"]
            stop = context._confirm(
                f"Revoke the token {tid}? A Tag Reader using it is refused from now on. Set it up again "
                "with sudo spoolwarden tag-reader flash to give it a new token.",
                f"revoking the token {tid}",
                yes=yes,
            )
            if stop is not None:
                return stop
            if reader_usb._token_store(reader_tokens).revoke(tid):
                context._hub_audit(f"reader token {tid} revoked")
                output.emit({"ok": True, "id": tid})
                output.result(f"Revoked the token {tid}.")
                return 0
        output.error(f'"{ref}" does not name one Tag Reader token.', "use an ID or a name from:", cmd="sudo spoolwarden tag-reader list")
        return output.USAGE
    except reader_tokens.TokenFileError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    except PermissionError as e:
        _err_line(f"{e} (try with sudo)")
        return 1


def _pick_source_port(a, rs, ask) -> tuple[str | None, int]:
    found = rs.find_readers()
    explicit = a.port is not None
    if explicit:
        port = _port_check(a.port, [(r.port, r.by_id or r.port) for r in found], "reader setup would write")
        if port is None:
            return None, output.USAGE
    elif len(found) == 1:
        port = found[0].port
    elif not found:
        _err_line("no ESP32 board on USB here. Plug the reader in with a data cable (a charge-only cable shows nothing), or name the port with --port.")
        return None, 1
    else:
        output.error(
            "there are several ESP32 boards on USB: " + ", ".join(r.port for r in found) + "; nothing was written.",
            "name the reader's board with --port, for example --port " + found[0].port + ".",
        )
        return None, output.USAGE
    refused = _refuse_panel_board(port, explicit, found)
    if refused is not None:
        return None, refused
    shown = next((r for r in found if r.port == port), None)
    yes = bool(getattr(a, "yes", False))
    if not yes and ask is input and not output.terminal():
        return None, output.no_terminal("writing the firmware", context._sudo_command("sudo spoolwarden reader setup") + " --yes")
    if not explicit and shown:
        print(f"Found a USB board: {shown.by_id or port} ({shown.product})")
    try:
        stop = context._confirm(
            f"Write the reader firmware to {port}? What is on the board now is replaced.",
            "writing the firmware",
            yes=yes,
            ask=None if ask is input else ask,
        )
    except KeyboardInterrupt:
        output.result("\nNothing was flashed.")
        return None, 1
    return (port, 0) if stop is None else (None, stop)


def _flash_existing_secrets(a, rs, port: str | None, pio, who) -> int:
    try:
        text = Path(a.secrets).read_text(encoding="utf-8")
    except OSError as e:
        _err_line(f"cannot read {a.secrets} ({e.strerror or e})")
        return 1
    try:
        with reader_usb._station_stopped() as late:
            rc = rs.flash(Path(a.source), text, port, pio, who=who)
    except _StationBusy as e:
        _err_line(str(e))
        return 1
    if rc != 0:
        _err_line(f"the build or flash failed (PlatformIO exit {rc}){_port_hint(who)}")
        return 1
    output.result("Flashed.")
    return output.FAILED if late else 0


def _write_secrets_out(a, rs, reader_tokens, text: str, who, tid: str | None, flashing: bool) -> int | None:
    out = Path(a.out)
    try:
        if not rs.out_ok(out, who.uid if who else os.getuid() if hasattr(os, "getuid") else 0):
            raise OSError(f"{out} exists and is not a file of yours; choose a new name")
        rs.write_private(out, text)
        sudo_uid, sudo_gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if context._is_root() and sudo_uid and sudo_gid:
            os.chown(out, int(sudo_uid), int(sudo_gid))
    except OSError as e:
        if tid:
            reader_usb._token_store(reader_tokens).revoke(tid)
        _err_line(f"cannot write {out} ({e.strerror or e})" + ("; the new token was removed" if tid else ""))
        return 1
    print(f"Wrote {out} (mode 600). It holds the token and the Wi-Fi password: delete it once the reader is flashed.")
    if not flashing:
        output.out(
            "Build and flash with it as reader/README.md says (copy it to reader/src/secrets.h, then "
            + f"pio run -e esp32-c3-supermini -t upload), or here with: sudo spoolwarden tag-reader flash --secrets {out} --source <checkout>/reader"
        )
    return None


def _flash_pio_source(a, rs, reader_tokens, text: str, port: str | None, pio, who, tid: str | None, ssid: str,
                      base: str) -> tuple[int, bool]:
    """(1 when nothing was flashed, else 0; whether the station is not known to run again)."""
    busy = late = None
    try:
        with reader_usb._station_stopped() as late:
            rc = rs.flash(Path(a.source), text, port, pio, who=who)
    except _StationBusy as e:
        rc, busy = 1, e
    if rc != 0:
        dropped = bool(tid) and not a.out
        if dropped:
            reader_usb._token_store(reader_tokens).revoke(tid)
        _err_line(
            f"{busy}" if busy else f"the build or flash failed (PlatformIO exit {rc})"
            + ("; the new token was removed, since nothing holds it" if dropped else "")
            + _port_hint(who)
        )
        if busy and dropped:
            output.note("The new token was removed, since nothing holds it.")
        return 1, bool(late)
    output.result(f"Flashed. The reader joins {ssid} and calls {base}.")
    return 0, bool(late)


def _setup_source_or_out(a, rs, reader_tokens, ask, ask_secret, *, flashing: bool, low: bool, who, pio, port: str | None) -> int:
    targets, rc = _load_reader_targets(a, rs)
    if targets is None:
        return rc
    base, home, key_pem, real_key, token = targets
    if token is None and not context._is_root():
        output.error(
            "this needs administrator rights to make the reader's token.",
            "run it with sudo, or pass --token-file with a token made by:",
            cmd="sudo spoolwarden tag-reader new-token",
        )
        return output.NEEDS_SUDO
    ssid = a.ssid or ask("Wi-Fi name the reader joins: ").strip()
    password = _wifi_password(a, ask_secret)
    if password is None:
        return 1
    try:
        rs.secrets_h(ssid, password, base, token or "x" * 43, key_pem, low, home)
        if a.out and not rs.out_ok(Path(a.out), who.uid if who else os.getuid() if hasattr(os, "getuid") else 0):
            raise rs.SetupError(f"{a.out} exists and is not a file of yours; choose a new name")
    except rs.SetupError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    tid = None
    if token is None:
        try:
            tid, token = reader_usb._token_store(reader_tokens).issue(a.name or "reader")
        except reader_tokens.TokenFileError as e:
            _err_line(f"{e}; nothing was changed")
            return 1
    text = rs.secrets_h(ssid, password, base, token, key_pem, low, home)
    if a.out:
        err_rc = _write_secrets_out(a, rs, reader_tokens, text, who, tid, flashing)
        if err_rc is not None:
            return err_rc
    late = False    # a flash that worked, with the station not running again: said in full, exit code not 0
    if flashing:
        rc, late = _flash_pio_source(a, rs, reader_tokens, text, port, pio, who, tid, ssid, base)
        if rc != 0:
            return rc
    if a.out or flashing:
        print(
            f"Buzzer: {'low' if low else 'high'}-triggered"
            + (" (a buzzer with a driver board)." if low else " (a bare buzzer). A reader with a buzzer on a driver board needs --buzzer low.")
        )
    if tid:
        output.out(f"Reader token {tid} ({a.name or 'reader'}). Remove it later with: sudo spoolwarden tag-reader revoke {tid}")
    if not real_key:
        print("Note: without --ota-pubkey this reader refuses every update over Wi-Fi until it is flashed again with the key (py tools/ota_publish.py --init-key prints it).")
    return output.FAILED if late else 0


def cmd_reader_setup(a, ask=input, ask_secret=None) -> int:
    """Flash Tag Reader firmware over USB or build/export secrets with PlatformIO."""
    from .. import reader_setup as rs
    from .. import reader_tokens

    ask_secret = ask_secret or secret_input.ask
    if not (a.source or a.out or getattr(a, "secrets", None)):
        return _reader_setup_usb(a, ask, ask_secret)
    flashing = bool(a.source)
    low = getattr(a, "buzzer", "high") == "low"
    who = rs.owner()
    pio = rs.find_pio(who) if flashing else None
    if flashing and pio is None:
        whose = f"{who.name}'s" if who else "your"
        _err_line(
            f"PlatformIO is not installed in {whose} account (no pio in ~/.platformio/penv/bin or "
            "~/.local/bin, nor in /usr/local/bin or /usr/bin). Install it as that user, not with sudo: "
            "python3 -m pip install --user platformio. Or leave out --source, use --out, "
            "and build on a PC that has it (reader/README.md)."
        )
        return 1
    if flashing and not rs.is_source(Path(a.source)):
        _err_line(f"{a.source} is not the reader's source folder (a checkout's reader/, with platformio.ini)")
        return 1
    if a.secrets and not flashing:
        _err_line("--secrets flashes a secrets.h made earlier, so it needs --source")
        return 1
    port = None
    if flashing:
        port, rc = _pick_source_port(a, rs, ask)
        if port is None:
            return rc
    if a.secrets:
        return _flash_existing_secrets(a, rs, port, pio, who)
    return _setup_source_or_out(a, rs, reader_tokens, ask, ask_secret, flashing=flashing, low=low, who=who, pio=pio, port=port)


def _tag_reader_specs(name: str, *, alias: bool) -> tuple[CommandSpec, ...]:
    tok_name = "token" if alias else "new-token"
    list_name = "tokens" if alias else "list"
    flash_name = "setup" if alias else "flash"
    return (
        CommandSpec(
            path=(name,),
            help="the old spelling of tag-reader" if alias else "the Tag Reader tokens and the reader's firmware: make, list, revoke, flash",
        ),
        CommandSpec(
            path=(name, tok_name),
            help="make a Tag Reader token and print it once (root)",
            args=(ArgSpec(("--name",), {"help": "what the token is for, e.g. bench"}),),
            requires_root=True,
            handler=lambda a, **_kw: cmd_reader("token", a.name, None, yes=False),
        ),
        CommandSpec(
            path=(name, list_name),
            help="list the Tag Reader tokens (never the tokens themselves)",
            handler=lambda _a, **_kw: cmd_reader("tokens", None, None, yes=False),
        ),
        CommandSpec(
            path=(name, "revoke"),
            help="remove a Tag Reader token (root)",
            args=(
                ArgSpec(("ref",), {"help": "its id (r1 ...) or name"}),
                ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"}),
            ),
            requires_root=True,
            handler=lambda a, **_kw: cmd_reader("revoke", None, a.ref, yes=a.yes),
        ),
        CommandSpec(
            path=(name, flash_name),
            help="write the kit's firmware to the Tag Reader plugged into this computer's USB, then its Wi-Fi and token (root to make the token)",
            args=(
                ArgSpec(("--name",), {"help": "what its token is for, e.g. bench"}),
                ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question before writing the firmware to the board"}),
                ArgSpec(("--ssid",), {"help": "the Wi-Fi network it joins (asked if left out); the password is always asked"}),
                ArgSpec(("--password",), {"type": klipper_cli.dash, "metavar": "-", "help": "give - and type the Wi-Fi password on standard input"}),
                ArgSpec(("--source",), {"help": "the reader's source folder (a checkout's reader/): build and flash it here"}),
                ArgSpec(("--port",), {"help": "its USB serial port"}),
                ArgSpec(("--out",), {"help": "write its secrets.h here (0600) to build elsewhere"}),
                ArgSpec(("--ota-pubkey",), {"help": "the PEM public key OTA images are signed with"}),
                ArgSpec(("--token-file",), {"help": "a token made on the server (new-token) instead of a new one"}),
                ArgSpec(("--base",), {"help": "READER_BASE when this machine is not the server"}),
                ArgSpec(("--secrets",), {"help": "flash a secrets.h written earlier with --out (needs --source)"}),
                ArgSpec(("--reflash",), {"action": "store_true", "help": "write the kit's firmware even when the board already runs that build"}),
                ArgSpec(("--pending",), {"action": "store_true", "help": "take the answers the setup page left"}),
                ArgSpec(("--buzzer",), {"choices": ("high", "low"), "default": None, "help": "the buzzer's trigger: high or low"}),
                ArgSpec(("--printer",), {"help": "the printer id the reader starts on"}),
            ),
            handler=lambda a, **_kw: cmd_reader_setup(a),
        ),
    )


COMMANDS: tuple[CommandSpec, ...] = _tag_reader_specs("tag-reader", alias=False) + _tag_reader_specs("reader", alias=True)
