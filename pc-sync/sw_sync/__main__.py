"""spoolwarden-sync: pair this PC with a Hub, run one sync, show status, unpair.

The only module that reads the real environment (%APPDATA% for Bambu Studio and Orca Slicer, %LOCALAPPDATA% for
the sync's own files, %ProgramFiles% and the uninstall registry for the Orca Slicer install); the hidden
--appdata / --localappdata options override the first two. On Linux it reads $HOME and the XDG folders instead
(studio.LinuxLayout, store.linux_data_dir), unless --appdata / --localappdata are given (the tests' Windows-style
trees), and has two more commands: install-timer / uninstall-timer (the systemd user timer, sw_sync.timer). The pairing token is
read from stdin (inside the pasted link, or from the Hub after the 6-digit code), never from the
command line, and is never printed or logged.
"""
import argparse
import contextlib
import getpass
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from sw_sync import __version__, client, installer, orca_opc, statexml, store, studio, sync, sync_io, timer, zips  # absolute: PyInstaller runs this file as a script

BUSY_PAIR = "A sync run is in progress; try again in a minute. Nothing was changed."
APP = "spoolwarden-sync"  # the program's name (its command and exe)
SW_SYNC_CLI = True  # marks this module as the CLI when it runs as the frozen exe's `__main__` script (config_gui._cli)
LEGACY_REFUSED = "legacy_tokens_disabled"  # the Hub's 403 code: multi-user login refuses device tokens
MULTIUSER_PAIR_HELP = ("Update the Hub for scoped PC pairing, then make a fresh link with "
                       "'sudo spoolwarden pair --slicer-sync'. Pair and sign in separately.")  # Pairing guidance for older Hubs.
OLD_APP = "filament-kit-sync"  # the program's name before the rename: its exe, or its folder in ~/.local/opt
ROLLED_BACK_LOCK = ".rolled-back.lock"  # in this build's folder: held while it decides to stand aside (POSIX)
SHOW_LINK_ENV = ("SPOOLWARDEN_SYNC_SHOW_LINK", "FKSYNC_SHOW_LINK")  # either set to 1 shows the pasted link (new name, old)
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})$")


def _locked_file(e: PermissionError) -> str:
    """The file a PermissionError is about, as the user knows it (RTA-X0156). A failed os.replace names the hidden
    temp file first and the preset second, so the preset (filename2) wins; a bare temp name is shown as its preset."""
    name = e.filename2 or e.filename
    if not name:
        return "a preset file"
    p = store.plain_path(str(name))
    if p.name.startswith(".") and p.name.endswith(installer.TMP_SUFFIX):
        p = p.with_name(p.name[1:-len(installer.TMP_SUFFIX)])
    return str(p)


def _also(e: Exception) -> str:
    """The words for a second failure of the same run (sync.Run._raise_unread), or nothing."""
    also = getattr(e, "also", "")
    return f"; also, {also}" if also else ""


def _unread_words(e: PermissionError) -> str:
    """The words for a preset file that could not be read."""
    return (f"could not open {_locked_file(e)}: another program has it open or it is read-only. "
            f"Close that program; the next run tries again")


def _beside(e: Exception) -> str:
    """The words for Bambu Studio's failure, when Orca Slicer's ends the run (sync.Run._send_orca), or nothing."""
    unread = getattr(e, "beside", None)
    if unread is None:
        return ""
    words = _unread_words(unread) if isinstance(unread, PermissionError) else f"{type(unread).__name__}: {unread}"
    return f"; also, {words}"


def _sign_in_words(dirs: store.AppDirs, e: client.ApiError) -> str | None:
    """The words for a missing user sign-in, or None for any other answer. An expired session is cleared."""
    if e.status != 401 or e.code not in ("pc_login_required", "session_expired"):
        return None
    if e.code == "pc_login_required":
        return f"this Hub requires a user sign-in; run '{APP} login'"
    store.clear_user_session(dirs)
    return f"your session has expired; run '{APP} login'"


def _out(msg: str = "", end: str = "\n") -> None:
    if sys.stdout is not None:  # the windowed task exe has no console
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        text = store.plain_text(msg).encode(encoding, "replace").decode(encoding)  # what it cannot show becomes "?"
        print(text, end=end, flush=True)


def _utf8_redirected() -> None:
    """A pipe or a file gets UTF-8: the system's code page would turn names in other scripts into "?". A console keeps its
    own encoding, and PYTHONIOENCODING still decides when it is set."""
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream, real in ((sys.stdout, sys.__stdout__), (sys.stderr, sys.__stderr__)):
        if stream is not None and stream is real and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def _ask(prompt: str) -> str:
    _out(prompt + " ", end="")
    line = sys.stdin.readline() if sys.stdin is not None else ""
    return line.strip()


def _ask_link() -> str | None:
    """The pairing link carries the token, so at a terminal it is read without echo (not left in the scrollback);
    empty means "type the Hub address instead". Piped stdin (tests, scripts) keeps the one visible line, and
    SPOOLWARDEN_SYNC_SHOW_LINK=1 (or the old FKSYNC_SHOW_LINK=1) switches the hiding off. Returns None if a pairing link
    was rejected at the visible prompt."""
    if any(os.environ.get(name) == "1" for name in SHOW_LINK_ENV) or sys.stdin is None or not sys.stdin.isatty():
        return _ask("Paste the pairing link, or type the Hub address:")
    try:
        text = getpass.getpass(
            "Paste the pairing link (hidden for security; not shown as you type/paste), "
            "or press Enter to type the Hub address: "
        )
    except (EOFError, OSError):
        return ""
    text = text.strip()
    if text:
        _out("Pairing input received.")
        return text
    addr = _ask("Server address:")
    if client.is_pair_link(addr):
        _out("Pairing links contain a secret token and cannot be entered at the visible Server address prompt.")
        _out("Run 'pair' again and paste the fkit: link at the hidden prompt.")
        return None
    return addr


def _grouped(fp: str) -> str:
    return " ".join(fp[i:i + 4] for i in range(0, len(fp), 4))


def _at(host: str, port: int) -> str:
    """How an address is written: the web address's own port (443) is left off; an IPv6 host keeps its brackets with a port."""
    host = f"[{host}]" if ":" in host else host
    return host if port == 443 else f"{host}:{port}"


def _parse_address(text: str, bare=client.DEFAULT_PORT) -> tuple[str, int | None]:
    """(host, port); `bare` is the port of an address typed without one (None: the caller looks for the Hub's port)."""
    host, port = text.strip(), bare
    if host.lower().startswith("https://"):
        host = host[8:].rstrip("/")
    p = None
    bracketed = re.fullmatch(r"\[([^\]]*)\](?::(.*))?", host)
    if bracketed:
        host, p = bracketed.groups()
    elif host.count(":") == 1:
        host, _, p = host.partition(":")
    if p is not None:
        if not p.isdigit() or not 1 <= int(p) <= 65535:
            raise ValueError(f"{p!r} is not a port number")
        port = int(p)
    if ":" in host or bracketed:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError(f"{host!r} is not a server name or IP address") from None
    elif not _HOST.match(host):
        raise ValueError(f"{host!r} is not a server name or IP address")
    return host, port


# --- commands ------------------------------------------------------------------------------------

def _pairing_refused(e: Exception) -> bool:
    """A server that answered no, as opposed to one that wasn't reached or has a fault of its own."""
    return isinstance(e, client.CertChanged) or (isinstance(e, client.ApiError) and e.status < 500)


def _device_id(value: object) -> str | None:
    """A device id from the Hub, cleaned before it is kept or shown; None stays None."""
    return None if value is None else client.hub_text(value)


def _probe_pair(c: client.Client, info: dict) -> dict:
    if (info.get("enterprise") or {}).get("login_required"):
        return c.pairing_state()
    return c.state()


def _sync_client(dirs: store.AppDirs, cfg: dict, token: str, **kwargs) -> client.Client:
    device_token = store.load_token(dirs)
    if device_token and device_token != token:
        kwargs["pc_token"] = device_token
    return client.Client(cfg, token, **kwargs)


def _settle_pair(dirs: store.AppDirs, cfg: dict, token: str, echo) -> tuple[dict, str | None]:
    """A new pairing on trial: (the pairing to run with). Proven, the old one goes; refused, the old one comes back. Still
    not reached (Offline, a 5xx): raises like any request of the run, and the next run tries again."""
    if not store.pair_waiting(dirs):
        return cfg, token
    try:
        info = (c := client.Client(cfg, token, timeout=20)).info()
        st = _probe_pair(c, info)
    except (client.CertChanged, client.ApiError) as e:
        if not _pairing_refused(e):
            raise
        store.restore_pair_aside(dirs)
        _warn(dirs, echo, f"the new pairing was refused ({e}): the earlier pairing is back in place")
        return store.load_config(dirs), store.load_token(dirs)
    cfg["device"] = _device_id(st.get("you"))
    store.save_config(dirs, cfg)
    store.clear_user_session(dirs)  # The new pairing may point to a different Hub.
    store.drop_pair_aside(dirs)
    store.log(dirs, f"paired with {info.get('name', 'the Hub')} at {_at(cfg['host'], cfg['port'])} (device {cfg['device']})")
    return cfg, token


def _finish_pair(dirs: store.AppDirs, cfg: dict, token: str, appdata: Path | None = None,
                 layout: studio.LinuxLayout | studio.MacLayout | None = None) -> int:
    """Save the new pairing and prove it, keeping the one in place until then: a stale or mistyped link must not break
    a setup that works. The caller holds the lock. Refused (a 4xx, another certificate): the old one comes back. Not
    reached, or a 5xx: the new one stays on trial, since a blip must not force a new link, and the old one stays aside
    until the next run settles it (_settle_pair): an unclaimed link dies within minutes, and then the old one is needed."""
    old = {}
    try:
        old = store.load_config(dirs)
    except ValueError:
        pass
    had_old = store.pair_waiting(dirs) or (bool(old.get("host")) and store.win_long_path(dirs.token).exists())
    for key in ("variant", "user_id", "orca_user_id", "orca_install", "secondaries", "role", "slicer_paths"):  # survive re-pairing
        if key in old and key not in cfg:
            cfg[key] = old[key]
    store.set_pair_aside(dirs)
    store.save_config(dirs, cfg)
    store.save_token(dirs, token)
    c = client.Client(cfg, token, timeout=20)
    try:
        info = c.info()
        st = _probe_pair(c, info)
    except (client.CertChanged, client.ApiError, client.Offline) as e:
        if _pairing_refused(e):
            store.restore_pair_aside(dirs)
            if had_old:
                _out(f"The new link did not work ({e}); your previous pairing is unchanged.")
            else:
                _out(f"Not paired: {e}")
            if isinstance(e, client.ApiError) and e.status == 401 and e.code != "pc_repair_required":
                _out("The link has expired or was already used: run 'sudo spoolwarden pair --slicer-sync' again for a new one.")
            elif isinstance(e, client.ApiError) and e.status == 403 and e.code == LEGACY_REFUSED:
                _out(MULTIUSER_PAIR_HELP)
            return 1
        if had_old:
            store.mark_pair_waiting(dirs)
            _out(f"Saved, but not confirmed yet: {e}. It is tried again within 10 minutes; if the Hub refuses it, your "
                 "previous pairing comes back.")
        else:
            store.clear_user_session(dirs)
            store.drop_pair_aside(dirs)
            _out(f"Saved, but not confirmed yet: {e}. It is tried again within 10 minutes.")
        return 1
    cfg["device"] = _device_id(st.get("you"))
    store.save_config(dirs, cfg)
    store.clear_user_session(dirs)  # The new pairing may point to a different Hub.
    store.drop_pair_aside(dirs)
    store.log(dirs, f"paired with {info.get('name', 'the Hub')} at {_at(cfg['host'], cfg['port'])} "
                    f"(device {cfg['device']})")
    _out(f"Paired with {info.get('name', 'the Hub')} ({_at(cfg['host'], cfg['port'])}). "
         "The sync runs every 10 minutes and waits while Bambu Studio is open (and Orca Slicer, when the Hub "
         "makes Orca Slicer presets) "
         "('spoolwarden-sync status' shows a wait).")
    if st.get("login_required"):
        _out(f"This Hub requires a separate user sign-in. Run '{APP} login'.")
    owner = _device_id(st.get("owner"))
    if cfg.get("role") == "secondary":
        _out("Role:            secondary (pull-only; will not upload or request rebuilds).")
    elif owner and owner != cfg["device"]:
        _out("Another pairing owns the sync for this Hub (another PC, or this PC's earlier pairing). On the Hub: "
             f"sudo spoolwarden unpair {owner}")
    if appdata is not None or layout is not None:   # information only: the pairing is done whatever this finds
        try:
            folders, _why = studio.primary(appdata, cfg, sync_io.load_state(dirs).get("folder"), layout=layout)
            _out(f"Bambu Studio folder: {folders.user_filament}")
        except studio.NotFound as e:
            orca = _locate_orca(appdata, cfg, layout=layout)
            if orca is not None:
                _out(f"Orca Slicer folder: {orca.user_filament}")
            else:
                _out(e.message)
    return 0


def cmd_pair(dirs: store.AppDirs, appdata: Path | None = None,
             layout: studio.LinuxLayout | studio.MacLayout | None = None,
             secondary: bool = False) -> int:
    text = _ask_link()
    if text is None:
        return 1
    if not text:
        _out("Nothing entered.")
        return 1
    if client.is_pair_link(text):
        try:
            link = client.parse_link(text)
        except ValueError as e:
            _out(f"That link does not work: {e}.")
            return 1
        cfg = {"host": link.host, "port": link.port, "fp": link.fp, "ips": list(link.ips)}
        if secondary:
            cfg["role"] = "secondary"
        try:
            with store.single_instance(dirs):
                store.recover_interrupted_pair(dirs)
                return _finish_pair(dirs, cfg, link.token, appdata, layout)
        except store.AlreadyRunning:
            _out(BUSY_PAIR)
            return 1

    try:
        host, port = _parse_address(text, bare=None)
    except ValueError as e:
        _out(f"That address does not work: {e}.")
        return 1
    try:
        if port is None:                  # no port typed: 443, then 8710, whichever answers as a Hub
            port, fp, ip = client.find_hub(host)
        else:
            fp, ip = client.fetch_peer(host, port)
    except client.Offline as e:
        _out(f"Could not reach the Hub: {e}")
        return 1
    _out(f"The Hub at {_at(host, port)} shows this certificate fingerprint:")
    _out(f"  {_grouped(fp)}")
    if _ask("Does this match the fingerprint shown by 'sudo spoolwarden pair --slicer-sync'? [y/N]").lower() not in ("y", "yes"):
        _out("Not paired. Check that you typed the right address.")
        return 1
    code = _ask("6-digit code:")
    if not re.fullmatch(r"[0-9]{6}", code):
        _out("The code is the 6 digits shown by 'sudo spoolwarden pair --slicer-sync'. Not paired.")
        return 1
    cfg = {"host": host, "port": port, "fp": fp, "ips": [ip]}  # the IP connected to: fallback if the name stops resolving
    if secondary:
        cfg["role"] = "secondary"
    try:
        with store.single_instance(dirs):      # before the code is spent
            store.recover_interrupted_pair(dirs)
            try:
                token = client.Client(cfg, None, timeout=20).pair(code)
            except client.ApiError as e:
                _out(f"Not paired: {e.message or e.code}")
                return 1
            except (client.Offline, client.CertChanged) as e:
                _out(f"Not paired: {e}")
                return 1
            return _finish_pair(dirs, cfg, token, appdata, layout)
    except store.AlreadyRunning:
        _out(BUSY_PAIR)
        return 1


def cmd_run(dirs: store.AppDirs, appdata: Path | None, quiet: bool,
            layout: studio.LinuxLayout | studio.MacLayout | None = None,
            secondary: bool = False) -> int:
    echo = None if quiet else _out
    dirs.ensure()
    try:
        with store.single_instance(dirs):
            cfg, token, role = {}, None, "secondary" if secondary else "auto"
            try:
                store.recover_interrupted_pair(dirs)
                cfg = store.load_config(dirs)
                role = "secondary" if secondary else store.role_of(cfg)
                token = store.active_token(dirs)
                if cfg.get("host") and cfg.get("fp") and store.load_token(dirs):
                    cfg, dev_tok = _settle_pair(dirs, cfg, store.load_token(dirs), echo)
                    if not store.load_user_session(dirs):
                        token = dev_tok
                if not cfg.get("host") or not cfg.get("fp") or not token:
                    store.log(dirs, f"error: this PC is not paired; run '{APP} pair'")
                    if echo:
                        echo(f"This PC is not paired; run '{APP} pair'.")
                    return 1
                folders, why = None, None
                try:
                    folders, why = studio.primary(appdata, cfg, sync_io.load_state(dirs).get("folder"), layout=layout)
                    others, on = _secondaries(appdata, cfg, folders, layout)
                    orca = _locate_orca(appdata, cfg, warn=lambda m: _warn(dirs, echo, m), layout=layout)
                except studio.NotFound as bambu_err:
                    orca = _locate_orca(appdata, cfg, warn=lambda m: _warn(dirs, echo, m), layout=layout)
                    if orca is None:
                        return _fail(dirs, echo, bambu_err.message, "no_studio", cfg, token, role=role)
                    others, on = [], False
                c = _sync_client(dirs, cfg, token, log=lambda m: store.log(dirs, m))
                outcome = sync.run_once(c, folders, dirs, running=studio.running, now=time.time(), echo=echo,
                                        orca=orca, orca_running=studio.orca_running, others=others,
                                        secondaries=on, change_reason=why, role=role)
            except studio.NotFound as e:
                return _fail(dirs, echo, e.message, "no_studio", cfg, token, role=role)
            except client.ApiError as e:
                if e.status == 401:
                    if words := _sign_in_words(dirs, e):
                        return _fail(dirs, echo, f"{words}{_beside(e)}", "refused", role=role)
                    if e.code == "pc_repair_required":
                        return _fail(dirs, echo, f"the Hub cannot verify this PC; run '{APP} pair'{_beside(e)}", "refused", role=role)
                    return _fail(dirs, echo, f"the Hub no longer accepts this PC (unpaired?); run '{APP} pair'{_beside(e)}",
                                 "refused", role=role)
                if e.is_db_unavailable:
                    return _fail(dirs, echo, e.message or client.ENT_DB_UNAVAILABLE_MSG, "unavailable", role=role)
                return _fail(dirs, echo, str(e), "server", cfg, token, role=role)
            except client.Offline as e:  # the PC is away from home, the Hub is off: try next run
                store.log(dirs, f"warning: {e}")
                _remember_error(dirs, "offline", str(e))
                if echo:
                    echo(f"warning: {e}")
                return 0
            except client.CertChanged as e:
                return _fail(dirs, echo, f"{e}{_beside(e)}", "certificate", role=role)
            except PermissionError as e:  # RTA-X0156: a preset file is locked (open in another program) or read-only
                return _fail(dirs, echo, f"{_unread_words(e)}{_also(e)}", "crash", cfg, token, role=role)
            except Exception as e:  # noqa: BLE001 - the scheduled task logs it and retries next run
                why = client.hub_text(store.plain_text(e))  # one clean line, whatever the error holds
                return _fail(dirs, echo, f"{type(e).__name__}: {why}{_also(e)}", "crash", cfg, token, role=role)
    except store.AlreadyRunning:
        if echo:
            echo("Another sync run is in progress.")
        return 0
    return _exit_code(dirs, outcome, role)


def _exit_code(dirs: store.AppDirs, outcome: str, role: str = "auto") -> int:
    """0 for an outcome that heals itself (`refused` includes a stale build); 1 when someone has to act:
    another sync PC (`other_pc`), a build with no presets for this PC (RTA-X0158), or an install report the Hub
    refuses (a secondary sends none)."""
    if outcome not in sync.OUTCOMES or outcome == "other_pc":
        return 1
    st = sync_io.load_state(dirs)
    if role != "secondary" and sync_io.held_reports(st):
        return 1
    last = st.get("last") or {}
    return 1 if outcome == "refused" and last.get("code") == "empty_build" else 0


def cmd_retry_report(dirs: store.AppDirs, appdata: Path | None,
                     layout: studio.LinuxLayout | studio.MacLayout | None = None, quiet: bool = False) -> int:
    """Send the refused install reports now: make them due and run one sync, which sends them first."""
    echo = (lambda _msg: None) if quiet else _out
    dirs.ensure()
    try:
        with store.single_instance(dirs):
            st = sync_io.load_state(dirs)
            rows = sync_io.held_reports(st)
            if not rows:
                echo("No refused install report is waiting.")
                return 0
            sync_io.set_held_reports(st, [{k: v for k, v in row.items() if k != "tried"} for row in rows])
            sync_io.save_state(dirs, st)
    except store.AlreadyRunning:
        echo("Another sync run is in progress; try again in a moment.")
        return 1
    cmd_run(dirs, appdata, quiet, layout)
    st = sync_io.load_state(dirs)
    left = sync_io.held_reports(st)
    stay = "Uploads stay paused." if sync_io.paused_trees(st) else "Uploads go on."
    if not left:
        echo("No refused install report is waiting any more; uploads go on.")
        return 0
    if not any("tried" in row for row in left):
        echo(f"The install report was not sent this time; the next run sends it. {stay}")
    elif all(row.get("old_hub") for row in left):
        echo(f"The Hub is older than this Slicer Sync and takes the install report after its update. {stay}")
    else:
        echo(f"The Hub refused the install report again ({left[-1].get('error')}). {stay}")
    return 1


def cmd_dismiss_report(dirs: store.AppDirs, yes: bool = False, *, shown: list[dict] | None = None) -> int:
    """Give up the refused install reports, so that uploads go on. `shown`: the ones the user was asked about."""
    dirs.ensure()
    rows = sync_io.held_reports(sync_io.load_state(dirs)) if shown is None else shown
    if not rows:
        _out("No refused install report is waiting.")
        return 0
    if not yes:
        _out(f"Now {sync.paused_words(rows)}.")
        if _ask("Dismiss? The Slicer presets stay installed, the Hub keeps no record of that install, and uploads go on. "
                "[y/N]").lower() not in ("y", "yes"):
            paused = any(not row.get("old_hub") for row in rows)
            _out("Not dismissed. " + ("Uploads stay paused." if paused else "Uploads go on."))
            return 1
    try:
        with store.single_instance(dirs):
            st = sync_io.load_state(dirs)
            sync_io.dismiss_reports(st, rows)
            sync_io.save_state(dirs, st)
    except store.AlreadyRunning:
        _out("Another sync run is in progress; try again in a moment.")
        return 1
    store.log(dirs, f"the refused install report of build {', '.join(row['stamp'] for row in rows)} was dismissed")
    _out("Install report dismissed. The next run uploads again.")
    return 0


def cmd_watch(dirs: store.AppDirs, appdata: Path | None,
              layout: studio.LinuxLayout | studio.MacLayout | None = None, *,
              interval: float = 2.0, once: bool = False, secondary: bool = False,
              quiet: bool = False, max_ticks: int | None = None) -> int:
    """Poll until a running slicer exits, then run one sync; single_instance is acquired only inside cmd_run."""
    dirs.ensure()
    try:
        sync.watch_on_close(
            lambda: cmd_run(dirs, appdata, quiet, layout, secondary=secondary),
            is_running=lambda: studio.running() or studio.orca_running(),
            interval=interval,
            once=once,
            max_ticks=max_ticks,
        )
    except KeyboardInterrupt:
        pass
    return 0


def _secondaries(appdata: Path | None, cfg: dict, primary: studio.StudioFolders,
                 layout: studio.LinuxLayout | studio.MacLayout | None = None) -> tuple[list[studio.StudioFolders], bool]:
    """(this PC's other usable Bambu Studio folders, whether builds are installed there too: config `secondaries`,
    default on; off keeps the single-folder sync)."""
    return studio.secondaries(appdata, primary, layout=layout, pin=cfg), cfg.get("secondaries", True) is not False


def _when(t) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(t)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown"


def _differ_line(variant: str, names, key: str | None = None) -> None:
    """Kept presets that differ from the build. The primary's updates are accepted on the Hub; another folder's
    with apply-updates --folder on this PC (`key`)."""
    names = [n for n in names or [] if isinstance(n, str)]
    if names:
        more = f", and {len(names) - 20} more" if len(names) > 20 else ""
        how = (f"; to take the build's copies: {APP} apply-updates --folder {key} --all (or --name=\"<preset>\")" if key
               else "; to take the generated ones: sudo spoolwarden presets accept-updates")
        _out(f"Kept, differ:    {variant}: {len(names)} ({', '.join(names[:20])}{more}){how}")


def _program_files() -> list[Path]:
    out = []
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        v = os.environ.get(var)
        if v and Path(v) not in out:
            out.append(Path(v))
    return out


def _locate_orca(appdata: Path | None, cfg: dict, warn=None,
                 layout: studio.LinuxLayout | studio.MacLayout | None = None):
    """This PC's Orca Slicer folders, or None (Bambu Studio only). A stale `orca_user_id` / `orca_install` pin
    (e.g. Orca upgraded into a new folder) is warned about and ignored: discovery runs without it."""
    kw = ({"layout": layout} if layout is not None
          else {"program_files": _program_files(), "registry": studio._registry_entries})
    try:
        return studio.locate_orca(appdata, cfg, **kw)
    except studio.NotFound as e:
        if warn:
            warn(f"{e.message} Ignoring the Orca Slicer pin and looking for Orca Slicer instead.")
        unpinned = {k: v for k, v in cfg.items() if k not in ("orca_user_id", "orca_install")}
        return studio.locate_orca(appdata, unpinned, **kw)


def _warn(dirs: store.AppDirs, echo, msg: str) -> None:
    store.log(dirs, f"warning: {msg}")
    if echo:
        echo(f"warning: {msg}")


def _remember_error(dirs: store.AppDirs, kind: str, detail: str) -> None:
    """For `status`: what the last run hit. The next run that gets to its end clears it (sync.Run.finish)."""
    with contextlib.suppress(OSError):      # a full disk: the reason is in the log, and it must not change the run's end
        st = sync_io.load_state(dirs)
        st["last_error"] = {"class": kind, "detail": detail, "at": time.time()}
        sync_io.save_state(dirs, st)


def _fail(dirs: store.AppDirs, echo, msg: str, kind: str, cfg: dict | None = None, token: str | None = None,
          role: str = "auto") -> int:
    """Log it, keep it for `status`, and when the Hub can be told, tell it the class: never `msg`, which can hold a
    path with the Bambu Studio user folder. `cfg`/`token` are left out for a failure that means it can't be told."""
    msg = store.plain_text(msg)
    store.log(dirs, f"error: {msg}")
    if echo:
        echo(f"error: {msg}")
    _remember_error(dirs, kind, msg)
    outcome = sync.REPORTED_FAILURES.get(kind)
    if outcome and role != "secondary" and cfg and cfg.get("host") and token:
        sync.report_failure(dirs, _sync_client(dirs, cfg, token, timeout=10), outcome, role=role)
    return 1


TASK_NAME = "Spoolwarden sync"     # the scheduled task installer/install_task.ps1 registers


def _task_registered() -> bool | None:
    """Windows: whether the scheduled task exists; None when that is not known (another OS, schtasks missing)."""
    if sys.platform != "win32":
        return None
    try:
        r = subprocess.run([studio.system_tool("schtasks"), "/query", "/tn", TASK_NAME], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        return None
    return r.returncode == 0


def _orca_bambu(o) -> str:
    """Status: where Orca Slicer's Bambu presets come from and how many there are, or why none are sent."""
    try:
        pack = zips.bambu_pack(o)
        if pack is not None:
            return f"{len(pack[0])} from {o.system_opc.name} {store.plain_text(pack[2])}"
        count = sum(rel.casefold().endswith(".json") for rel, _ in zips.preset_files(o.system_bbl))
    except (orca_opc.OpcError, OSError) as e:
        return f"not sent: {o.system_opc.name if o.system_opc else 'BBL'} cannot be read: {store.plain_text(e)}"
    if not count:
        return "none (Orca Slicer has no Bambu Lab presets on this PC)"
    return f"{count} from the folder {o.system_bbl}"


def cmd_status(dirs: store.AppDirs, appdata: Path | None,
               layout: studio.LinuxLayout | studio.MacLayout | None = None) -> int:
    cfg, err, locked = {}, None, False
    with contextlib.suppress(store.AlreadyRunning):
        with store.single_instance(dirs):           # the read can rewrite the config: under the lock, as a run's is
            locked = True
            store.recover_interrupted_pair(dirs)
            try:
                cfg = store.load_config(dirs)
            except ValueError as e:
                err = e
    if not locked:                                  # a run holds the lock: status still answers, from the config as saved
        try:
            cfg = store.load_config(dirs)
        except ValueError as e:
            err = e
    if err is not None:
        _out(str(err))
        cfg = {}
    paired = bool(cfg.get("host")) and store.load_token(dirs) is not None
    if cfg.get("host"):
        ips = f" (also {', '.join(cfg['ips'])})" if cfg.get("ips") else ""
        _out(f"Hub:             {_at(cfg['host'], cfg.get('port', client.DEFAULT_PORT))}{ips}"
             f"{'' if paired else ' - not paired'}")
        _out(f"Fingerprint:     {_grouped(str(cfg.get('fp', '')))}")
        if cfg.get("device"):
            _out(f"Device id:       {client.hub_text(cfg['device'])}")
        if cfg.get("role") and cfg["role"] != "auto":
            desc = "secondary (pull-only)" if cfg["role"] == "secondary" else cfg["role"]
            _out(f"Role:            {desc}")
        if store.pair_waiting(dirs):
            _out("Pairing:         not confirmed yet; the next run tries it, and if the Hub refuses it the previous "
                 "pairing comes back")
    else:
        _out(f"Hub:             not paired; run '{APP} pair'")
    st = sync_io.load_state(dirs)
    f = None
    bambu_err = None
    try:
        f, why = studio.primary(appdata, cfg, st.get("folder"), layout=layout)
        pin = " (pinned in the config)" if cfg.get("variant") or cfg.get("user_id") else ""
        _out(f"Bambu Studio:    {f.variant}, user {f.user_id}{pin}")
        _out(f"Preset folder:   {f.user_filament}")
        _out(f"Primary:         {f.variant} (its presets are uploaded and builds are made from them; it stays this "
             f"folder whichever app you open last; to change folders, run '{APP} config' or Configure Slicer Sync, "
             f'or set "variant" in {dirs.config})' + (f"; changes at the next run because {why}" if why else ""))
    except studio.NotFound as e:
        bambu_err = e.message
    o = None
    orca_err = None
    try:
        o = _locate_orca(appdata, cfg, warn=lambda m: _out(f"Orca Slicer:     {m}"), layout=layout)
    except studio.NotFound as e:
        orca_err = e.message
    if f is None:
        if o is not None:
            _out("Bambu Studio:    not found (syncing Orca Slicer only)")
        else:
            _out(f"Bambu Studio:    {bambu_err}")
    if f is not None:
        others, on = _secondaries(appdata, cfg, f, layout)
        if not others:
            _out("Also installs:   none (no other Bambu Studio folder on this PC)")
        elif not on:
            _out("Also installs:   none (secondaries is off in the config; "
                 + "; ".join(f"{o.variant}, user {o.user_id}" for o in others) + " is not synced)")
        for sec in others if on else []:
            rec = sync_io.load_state(store.AppDirs(dirs.base / "folders" / studio.folder_key(sec)))
            stamp = (rec.get("installed") or {}).get("stamp")
            err = f"; last try failed: {rec['error']}" if rec.get("error") else ""
            _out(f"Also installs:   {sec.variant}, user {sec.user_id}: "
                 + (f"build {stamp}" if stamp else "nothing installed yet") + err)
    w = st.get("waiting")
    if isinstance(w, dict) and w.get("since"):
        _out(f"Waiting:         for {w.get('app') or 'Bambu Studio'} to close since {_when(w['since'])} "
             f"({int(w.get('skipped_runs') or 0)} runs skipped)")
    if orca_err is not None:
        _out(f"Orca Slicer:     {orca_err}")
    elif o is None:
        _out("Orca Slicer:     not found on this PC (only Bambu Studio is synced)")
    else:
        pin = " (pinned in the config)" if cfg.get("orca_user_id") == o.user_id else ""
        _out(f"Orca Slicer:     user {o.user_id}{pin}")
        _out(f"Orca folder:     {o.user_filament}")
        _out(f"Orca install:    {o.install or 'not found'}"
             + ("" if o.library_opc else " (no OrcaFilamentLibrary.opc: its presets are not uploaded)"))
        _out(f"Bambu presets:   {_orca_bambu(o)}")
        note = (st.get("orca") or {}).get("note")
        if note:
            _out(f"Orca Slicer:     {note}")
    for name in st.get("left_out") or []:
        _out(f"Not uploaded:    {name} (the Hub does not accept this name; the file stays on this PC)")
    failed = st.get("last_error") if isinstance(st.get("last_error"), dict) else None
    if failed:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(failed.get("at") or 0)))
        if failed.get("class") == "offline":
            _out(f"Last try:        could not reach the Hub at {when}; the next run tries again: {failed.get('detail')}")
        else:
            _out(f"Last error:      FAILED at {when}: {failed.get('detail')}")
    for kind, rec in (st.get("rejected") or {}).items():
        if isinstance(rec, dict):
            _out(f"Upload refused:  the Hub refused the {kind} upload: {rec.get('error')}. It is tried again later.")
    if cfg.get("role") != "secondary" and sync_io.held_reports(st):
        label = "Uploads paused:  " if sync_io.paused_trees(st) else "Install report:  "
        _out(f"{label}{sync.paused_words(sync_io.held_reports(st))}")
    for tree, rec in (installer.read_record(dirs) or {"edits": {}})["edits"].items():
        doubt = rec.get("unproven") or {}
        if doubt:
            _out(f"Not sure:        {len(doubt)} presets in {sync.ORCA if tree == 'orca' else sync.BAMBU} may hold your changes or "
                 f"older generated values; they stay as they are until you accept their updates on the Hub: {', '.join(sorted(doubt))}")
        names = sorted({n for n, keys in rec["edited"].items() if set(keys) - set((doubt.get(n) or {}).get("keys", []))}
                       | set(rec["deleted"]))
        if not names:
            continue
        _out(f"Your changes:    the installed build lacks {len(names)} of your changes in "
             f"{sync.ORCA if tree == 'orca' else sync.BAMBU}; they stay as you have them: {', '.join(names)}")
    partial = st.get("partial") if isinstance(st.get("partial"), dict) else None
    if partial:
        _out(f"Install stopped: build {partial.get('stamp')} was not fully installed; the next run finishes it.")
    last = st.get("last") or {}
    if last:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(last.get("at") or 0)))
        outcome = last.get("outcome")
        if outcome == "studio_running":
            app = (w.get("app") if isinstance(w, dict) else None) or "the slicer"
            _out(f"Last run:        Installation deferred at {when}. {last.get('detail', '')}")
            _out(f"                 Close {app} to resume sync on the next run.")
        else:
            label = "Last run:       " if outcome in ("refused", "other_pc") else "Last succeeded: "
            _out(f"{label} {outcome} at {when}: {last.get('detail', '')}")
    elif not failed:
        _out("Last run:        none yet")
    if _task_registered() is False:
        _out(f"Scheduled task:  '{TASK_NAME}' is not registered, so nothing runs the sync by itself; run "
             f"powershell -ExecutionPolicy Bypass -File install_task.ps1 -ExePath <install-folder>\\spoolwarden-sync-task.exe "
             f"from the install folder (or install again)")
    stamp = None
    stamp = (statexml.read(dirs.installed / "BUILD.json") or {}).get("stamp")
    _out(f"Installed build: {stamp or 'none yet'}")
    if f is not None:
        _differ_line(f.variant, st.get("differing"))
        others, on = _secondaries(appdata, cfg, f, layout)
        for o in others if on else []:
            rec = sync_io.load_state(store.AppDirs(dirs.base / "folders" / studio.folder_key(o)))
            _differ_line(o.variant, rec.get("differing"), studio.folder_key(o))
    stale = st.get("stale") or []
    if stale:
        _out(f"No longer generated (delete them in Bambu Studio): {', '.join(stale)}")
    else:
        _out("No longer generated: none")
    stale_orca = st.get("stale_orca") or []
    if stale_orca:
        _out(f"No longer generated in Orca Slicer (delete them in Orca Slicer): {', '.join(stale_orca)}")
    _out(f"Log:             {dirs.log_file}")
    return 0


def cmd_apply_updates(dirs: store.AppDirs, key: str, names: list[str] | None, dry_run: bool) -> int:
    dirs.ensure()
    try:
        with store.single_instance(dirs):
            return sync_io.apply_folder_updates(dirs, key, names, dry_run=dry_run, running=studio.running,
                                             now=time.time(), echo=_out)
    except store.AlreadyRunning:
        _out("A sync run is in progress; try again in a minute.")
        return 1


def cmd_unpair(dirs: store.AppDirs, yes: bool = False) -> int:
    if not yes and sys.stdin is not None and sys.stdin.isatty():
        ans = _ask("Unpair this PC from Spoolwarden? [y/N]:")
        if ans.lower() not in ("y", "yes"):
            _out("Cancelled.")
            return 0
    try:
        with store.single_instance(dirs):           # a run reads and writes the config and token: not under its feet
            try:
                cfg = store.load_config(dirs)
            except ValueError:
                cfg = {}
            store.win_long_path(dirs.token).unlink(missing_ok=True)
            store.clear_user_session(dirs)
            slicer_paths = cfg.get("slicer_paths")
            if slicer_paths:
                store.save_config(dirs, {"slicer_paths": slicer_paths})
                store.log(dirs, "unpaired this PC (token removed; slicer_paths preserved)")
            else:
                statexml.unlink(dirs.config)
                store.log(dirs, "unpaired this PC (token and config removed)")
            store.drop_pair_aside(dirs)
    except store.AlreadyRunning:
        _out("A sync run is in progress; try again in a minute.")
        return 1
    dev = _device_id(cfg.get("device"))  # an older config may hold it as sent
    _out("This PC is unpaired: its token is deleted.")
    _out(f"On Spoolwarden, also run 'sudo spoolwarden unpair {dev or '<id>'}' so another PC can become the sync PC.")
    return 0


def _self_exe() -> Path:
    """The program the timer should start: the frozen build itself, else this console script."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable)
    return Path(sys.argv[0]).resolve()


def _timer_places():
    """(systemctl, the user manager's HOME and XDG folders, its units folder); the shell's when it cannot be asked."""
    sc = timer.systemctl_user
    mgr = timer.manager_env(sc)
    where = os.environ if mgr is None else {"HOME": mgr.get("HOME") or os.environ.get("HOME", ""),
                                            **{v: mgr[v] for v in timer.XDG_VARS if mgr.get(v)}}
    return sc, where, timer.units_dir(where)


def cmd_timer(on: bool) -> int:
    """The units go where the user manager reads them and its stamp is where the manager writes it (the manager's
    XDG folders, which may differ from this shell's); the service gets this shell's XDG folders (timer.XDG_VARS)."""
    sc, where, units = _timer_places()
    if on:
        rc = timer.install(units, _self_exe(), env=os.environ, old_stamp=timer.stamp_file(where, timer.OLD_UNITS[0]),
                           systemctl=sc, echo=_out)
        if rc == 0:
            _retire_old_program()
        return rc
    return timer.uninstall(units, stamp=timer.stamp_file(where), systemctl=sc, echo=_out)


def _linux() -> bool:
    return sys.platform.startswith("linux")


def _macos() -> bool:
    return sys.platform == "darwin"


# --- entry ---------------------------------------------------------------------------------------

def _pkce_pair() -> tuple[str, str]:
    import base64
    import hashlib
    import secrets
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _loopback_browser_login(cfg: dict, cl: client.Client, timeout: float = 120.0) -> dict:
    import http.server
    import secrets
    import threading
    import urllib.parse
    import webbrowser

    verifier, challenge = _pkce_pair()
    expected_state = secrets.token_urlsafe(24)
    result_box: dict = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            cb_state = (qs.get("state") or [None])[0]
            if not cb_state or not secrets.compare_digest(cb_state, expected_state):
                result_box["error"] = "invalid_state"
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<h3>Sign-in failed (state mismatch). Return to the terminal.</h3>")
                done.set()
                return
            code = (qs.get("code") or [None])[0]
            err = (qs.get("error") or [None])[0]
            result_box["code"] = code
            result_box["error"] = err
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = ("<h3>Signed in to Spoolwarden. You may close this window.</h3>"
                   if code else "<h3>Sign-in failed. Return to the terminal.</h3>")
            self.wfile.write(msg.encode("utf-8"))
            done.set()

        def log_message(self, format, *args):  # noqa: A002
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    host = cfg["host"]
    hub_port = cfg.get("port", client.DEFAULT_PORT)
    auth_url = (f"https://{_at(host, hub_port)}/auth/client-login?"
                + urllib.parse.urlencode({"redirect_uri": redirect_uri,
                                          "code_challenge": challenge,
                                          "code_challenge_method": "S256",
                                          "state": expected_state,
                                          "client_type": "pc-sync"}))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        _out(f"Opening browser to sign in: {auth_url}")
        webbrowser.open(auth_url)
        if not done.wait(timeout):
            raise client.ApiError(408, "timeout", "Browser sign-in timed out")
    finally:
        srv.shutdown()
        srv.server_close()
    if result_box.get("error") or not result_box.get("code"):
        err_code = result_box.get("error") or ""
        if err_code == client.ENT_DB_UNAVAILABLE_CODE:
            raise client.ApiError(503, client.ENT_DB_UNAVAILABLE_CODE, client.ENT_DB_UNAVAILABLE_MSG)
        raise client.ApiError(401, "login_failed", err_code or "no authorization code received")
    return cl.exchange_pkce(result_box["code"], verifier, redirect_uri)   # the Hub requires the redirect it minted for


_loopback_sso_login = _loopback_browser_login


def cmd_login(dirs: store.AppDirs, username: str | None = None, sso: bool = False, browser: bool = False) -> int:
    import getpass
    dirs.ensure()
    cfg = store.load_config(dirs)
    if not cfg.get("host") or not cfg.get("fp"):
        _out(f"This PC is not paired with a Hub yet; run '{APP} pair' first.")
        return 1
    cl = client.Client(cfg, None)
    try:
        ent = cl.enterprise_info()
    except client.ApiError as e:
        if e.is_db_unavailable:
            _out(e.message or client.ENT_DB_UNAVAILABLE_MSG)
            return 1
        _out(f"Could not reach Hub: {e}")
        return 1
    except (client.Offline, client.CertChanged) as e:
        _out(f"Could not reach Hub: {e}")
        return 1
    if not ent.get("enabled"):
        _out("Enterprise authentication is not enabled on this Hub.")
        return 1
    methods = ent.get("methods") or []
    use_browser = browser or sso or (
        username is None and bool(methods) and "local" not in methods and "ldap" not in methods
    )
    try:
        if use_browser:
            res = _loopback_browser_login(cfg, cl)
        else:
            user = username or _ask("Username: ").strip()
            if not user:
                _out("Username is required.")
                return 1
            pw = getpass.getpass("Password: ")
            res = cl.login_password(user, pw)
    except (client.Offline, client.CertChanged) as e:
        _out(f"Could not reach Hub: {e}")
        return 1
    except client.ApiError as e:
        if e.is_db_unavailable:
            _out(e.message or client.ENT_DB_UNAVAILABLE_MSG)
            return 1
        if e.code == "admins_local_only":
            _out(e.message or "Administrator accounts must sign in with a local account.")
            return 1
        _out(f"Sign-in failed: {e}")
        return 1
    u = res.get("user") or {}
    uname = u.get("username") if isinstance(u, dict) else str(u or username or "")
    store.save_user_session(dirs, {
        "token": res["token"],
        "username": uname,
        "role": res.get("role"),
        "permissions": res.get("permissions") or [],
    })
    _out(f"Signed in as {uname} (role: {res.get('role') or 'user'}).")
    return 0


def cmd_exports(dirs: store.AppDirs, target: str | None, *, native=False, apply=False, status=False) -> int:
    """List negotiated export targets, or stage one for explicit native import."""
    from sw_sync.export_install import (NativeFolderMissing, ReceiptUnusable, SlicerOpen, install, local_status,
                                        negotiate, stage)
    from sw_sync.sync_slicers import native_adapters

    dirs.ensure()
    adapter = native_adapters().get(target)
    if (native or status) and adapter is None:
        _out("Choose a locally supported target for native installation.")
        return 1
    try:
        with store.single_instance(dirs):
            if status:
                try:
                    rows, stopped = local_status(adapter, dirs), None
                except ReceiptUnusable as exc:
                    rows, stopped = exc.rows, exc
                for name, state, build in rows:
                    _out(f"{state}: {name} (build {client.hub_text(build or 'unknown')})")
                if stopped:
                    _out(str(stopped))
                    return 1
                if not rows:
                    _out("No local receipts for this target.")
                return 0
            cfg, token = store.load_config(dirs), store.active_token(dirs)
            if not cfg.get("host") or not cfg.get("fp") or not token:
                _out("This PC is not paired.")
                return 1
            cl = _sync_client(dirs, cfg, token)
            stamp, targets = negotiate(cl.export_state())
            if target is None:
                for key, row in sorted(targets.items()):
                    _out(f"{key}: {row['format']} schema {row['schema_version']}, {row['files']} presets")
                if not targets:
                    _out("No additional slicer exports are available.")
                return 0
            row = targets.get(target)
            if row is None:
                _out("Requested export is not available.")
                return 1
            if native and (row["format"], row["schema_version"]) != (adapter.format, adapter.schema_version):
                raise ValueError("unsupported native schema")
            files = cl.export(stamp, target, format=row["format"], schema_version=row["schema_version"],
                              manifest_sha256=row["manifest_sha256"])
            if native:
                try:
                    plan = install(adapter, files, dirs.base / "native-installs", apply=apply)
                except OSError as exc:
                    _out(f"Could not prepare slicer export: the preset could not be written: {store.plain_text(exc)}")
                    return 1
                for name, action in plan.items():
                    _out(f"{action}: {name}")
                return int(any(action in ("conflict", "deleted_locally") for action in plan.values()))
            destination = stage(dirs, target, files, row, adapter.complete if adapter else None)
            _out(f"Validated export staged at {destination}. No live slicer presets were changed.")
            return 0
    except NativeFolderMissing as exc:
        _out(str(exc))
        return 1
    except ReceiptUnusable as exc:
        _out(f"Could not prepare slicer export: {exc}")
        return 1
    except SlicerOpen as exc:
        _out(f"Could not prepare slicer export: {exc}.")
        return 1
    except client.ApiError as exc:
        words = _sign_in_words(dirs, exc)
        if exc.status == 409 and exc.code == "other_pc":
            words = sync.other_pc_words(exc.message)
        _out(words or "Could not prepare slicer export. Check pairing, Hub availability and the export format.")
        return 1
    except store.AlreadyRunning:
        _out("Another sync run is in progress; try again in a moment.")
        return 1
    except (OSError, ValueError, client.Offline, client.CertChanged):
        _out("Could not prepare slicer export. Check pairing, Hub availability and the export format.")
        return 1


def cmd_recover(dirs, target, name, *, apply=False):
    """Recover local managed presets using the same lock as the installer."""
    from sw_sync.export_install import reconcile, restore_previous
    from sw_sync.sync_slicers import native_adapters

    adapter = native_adapters().get(target)
    if adapter is None:
        _out("This target has no local recovery adapter.")
        return 1
    try:
        dirs.ensure()
        with store.single_instance(dirs):
            state = dirs.base / "native-installs"
            note = []  # reconcile's sentence about its word
            if name is None:
                outcome = reconcile(adapter, state, apply=apply, say=note.append)
            else:
                outcome = restore_previous(adapter, state, name, apply=apply)
            _out(": ".join([outcome, *note]))
            return int(outcome == "conflict" and not (apply and name is None))
    except ValueError as exc:
        _out(f"Could not recover preset: {exc}")
    except (OSError, store.AlreadyRunning):
        _out("Could not access the preset or acquire the PC Sync lock.")
    return 1


def _read_submit_token(*, token_stdin: bool = False) -> str:
    """Read a companion submit token from stdin or hidden prompt; never from argv."""
    if token_stdin or sys.stdin is None or not sys.stdin.isatty():
        line = sys.stdin.readline() if sys.stdin is not None else ""
        return line.strip()
    try:
        return getpass.getpass("Submit service-account token (hidden): ").strip()
    except (EOFError, OSError):
        return ""


def _build_submit_client(dirs: store.AppDirs):
    from sw_sync import submit_client, submit_store

    sdirs = submit_store.SubmitDirs.from_base(dirs)
    cfg = submit_store.load_submit_config(sdirs)
    token = submit_store.load_submit_token(sdirs)
    if not cfg.get("host") or not token:
        return sdirs, None
    return sdirs, submit_client.SubmitClient(cfg, token)


def cmd_submit_enroll(
    dirs: store.AppDirs,
    *,
    address: str,
    ca_cert: str | None = None,
    fp: str | None = None,
    tls_mode: str = "strict_ca",
    token_stdin: bool = False,
) -> int:
    """Enroll a separate companion submit service-account token without touching preset sync."""
    from sw_sync import submit_store

    try:
        host, port = _parse_address(address, bare=client.DEFAULT_PORT)
    except ValueError as exc:
        _out(f"Invalid Hub address: {exc}")
        return 1
    token = _read_submit_token(token_stdin=token_stdin)
    if not token or not client._TOKEN.match(token):
        _out("A valid submit token is required via stdin or hidden prompt.")
        return 1
    sdirs = submit_store.SubmitDirs.from_base(dirs)
    cfg: dict[str, object] = {"host": host, "port": port, "tls_mode": tls_mode}
    if ca_cert:
        cfg["ca_cert"] = ca_cert
    if fp:
        cfg["fp"] = fp.lower()
    submit_store.save_submit_config(sdirs, cfg)
    submit_store.save_submit_token(sdirs, token)
    _out(f"Enrolled companion submit credential for {_at(host, port or client.DEFAULT_PORT)}.")
    return 0


def _hub_words(rec) -> str:
    """The Hub's words for a queued item's last refusal, ready to follow its status line."""
    words = client.hub_text(str(rec.last_error or "").partition(": ")[2])  # an older journal may hold it as sent
    return f" - {words}" if words else ""


def cmd_submit(
    dirs: store.AppDirs,
    *,
    file_path: str,
    project: str = "",
    pool: str | None = None,
    printer: str | None = None,
    queue_offline: bool = False,
) -> int:
    """Upload and submit a printable artifact, or enqueue it in the opt-in offline queue."""
    from sw_sync import submit_queue, submit_store

    sdirs, sc = _build_submit_client(dirs)
    if sc is None:
        _out(f"Companion submit is not enrolled; run '{APP} submit-enroll' first.")
        return 1
    path = Path(file_path)
    try:
        if queue_offline:
            rec = submit_queue.enqueue(sdirs, sc, path, project_id=project, pool_id=pool, printer_id=printer)
            rec = submit_queue.process_item(sdirs, sc, rec.queue_id)
            _out(f"{rec.queue_id}: {rec.status}{_hub_words(rec)}")
            return 0 if rec.status in ("submitted", "pending", "uploaded") else 1
        sha256, _size = submit_store.sha256_file(path)
        with submit_store.content_lock(sdirs, sc.account_key(), sha256, project):
            fin = sc.upload_file(path, sha256=sha256, project=project)
            artifact_id = str(fin.get("artifact_id") or "")
            ctx = sc.create_admission_context(artifact_id, project_id=project, pool_id=pool, printer_id=printer)
            res = sc.submit_job(
                artifact_id=artifact_id,
                admission_context_id=str(ctx.get("admission_context_id") or ctx.get("context_id") or ""),
                admission_epoch=str(ctx.get("admission_epoch") or ctx.get("epoch") or ""),
                idempotency_key=str(ctx.get("idempotency_key") or ""),
                project_id=project,
                pool_id=pool,
                printer_id=printer,
            )
        _out(f"Submitted job {client.hub_text(res.get('job_id', ''))} ({client.hub_text(res.get('outcome', 'ok'))}).")
        return 0
    except (FileNotFoundError, submit_store.QuotaExceeded, submit_queue.ConfirmationRequired, client.ApiError,
            client.Offline, client.CertChanged, submit_store.QueueTrouble, submit_store.AlreadySending) as exc:
        _out(f"Submit failed: {exc}")
        return 1


def _remove_queued(sdirs, queue_id: str, *, yes: bool) -> int:
    """`submit-queue remove`: needs no Hub, and never touches the file the item was made from."""
    from sw_sync import submit_queue, submit_store

    rec = submit_store.get_record(sdirs, queue_id)
    if rec is None:
        _out("There is no such item in the queue; 'submit-queue list' shows their ids.")
        return 1
    if rec.status != "submitted":
        question = f"Remove {rec.filename} from the queue? An order the Hub already has stays there. [y/N]"
        if not (yes or _ask(question).lower() in ("y", "yes")):
            _out("Nothing was removed.")
            return 1
        rec = submit_queue.remove(sdirs, queue_id)
    if rec.status == "submitted":
        _out(f"{rec.filename} was already sent, so it was not removed; cancel the job on the Hub.")
        return 1
    _out(f"Removed {rec.filename} from the queue. Your file was not touched. To send it after all, run "
         "'spoolwarden-sync submit FILE'.")
    return 0


def cmd_submit_queue(dirs: store.AppDirs, args) -> int:
    """Manage the opt-in companion offline submission queue."""
    from sw_sync import submit_queue, submit_store

    sdirs = submit_store.SubmitDirs.from_base(dirs)
    if args.queue_cmd == "list":
        records = submit_store.list_records(sdirs)
        for rec in records:
            _out(f"{rec.queue_id}  {rec.status}  {rec.filename}  {rec.destination}{_hub_words(rec)}")
        if not records:
            _out("Submit queue is empty.")
        return 0

    if args.queue_cmd == "remove":
        return _remove_queued(sdirs, args.queue_id, yes=args.yes)

    _, sc = _build_submit_client(dirs)
    if sc is None:
        _out(f"Companion submit is not enrolled; run '{APP} submit-enroll' first.")
        return 1
    if args.queue_cmd == "retry":
        results = submit_queue.retry_all(sdirs, sc)
        for rec in results:
            _out(f"{rec.queue_id}: {rec.status}{_hub_words(rec)}")
        return 0
    if args.queue_cmd == "reconcile":
        try:
            rows = submit_queue.reconcile(sdirs, sc, getattr(args, "queue_id", None))
        except (client.ApiError, client.Offline, client.CertChanged) as exc:
            # RTA-X0356: a Hub that is down or refuses must not end in a traceback.
            _out(f"Reconcile failed: {exc}")
            return 1
        for row in rows:
            _out(json.dumps(row))
        return 0
    if args.queue_cmd == "new-order":
        confirm = bool(args.yes) or (_ask("Create a new order for this held item? [y/N]").lower() in ("y", "yes"))
        try:
            rec = submit_queue.new_order(sdirs, sc, args.queue_id, confirm=confirm)
        except (KeyError, FileNotFoundError, submit_queue.ConfirmationRequired, client.ApiError, client.Offline) as exc:
            _out(f"New order failed: {exc}")
            return 1
        _out(f"Created new order {rec.queue_id} ({rec.status}).")
        return 0
    if args.queue_cmd == "watch":
        try:
            submit_queue.watch_folder(
                sdirs,
                sc,
                Path(args.folder),
                project_id=args.project or "",
                destination=args.destination or "hub",
                poll_interval=submit_queue.ONCE_ROUND_SECONDS if args.once else args.interval,
                max_ticks=2 if args.once else None,  # a file is queued at the second look, when it has settled
                say=_out,
            )
        except submit_queue.WatchNotStarted as exc:
            _out(str(exc))
            return 1
        except KeyboardInterrupt:  # how a watch is ended
            _out("Watch stopped.")
            return 0
        except (client.ApiError, client.CertChanged) as exc:  # stops every file
            _out(f"Watch stopped: {exc}")
            return 1
        return 0
    return 1


def _plainly(command: str, run) -> int:
    """Run a submit command so that it ends in a line, never a traceback or a class name."""
    from sw_sync import submit_store

    try:
        return run()
    except KeyboardInterrupt:
        _out("Stopped.")
        return 130
    except Exception as exc:  # noqa: BLE001 - whatever it is, the owner gets one line
        said = (OSError, ValueError, client.ApiError, client.Offline, client.CertChanged, submit_store.AlreadySending,
                submit_store.QuotaExceeded)
        why = client.hub_text(store.plain_text(exc)) if isinstance(exc, said) else "something unexpected went wrong"
        _out(f"{command} failed: {why}")
        return 1


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=APP, description="Sync Bambu Studio (and Orca Slicer) filament presets with Spoolwarden.")
    p.add_argument("--version", action="version", version=f"{APP} {__version__}")
    p.add_argument("--appdata", help=argparse.SUPPRESS)
    p.add_argument("--localappdata", help=argparse.SUPPRESS)
    cmds = ("pair,login,run,watch,status,retry-report,dismiss-report,unpair,config,apply-updates,exports,recover,"
            "submit-enroll,submit,submit-queue" + (",install-timer,uninstall-timer" if _linux() else ""))
    sub = p.add_subparsers(dest="cmd", required=True, metavar="{" + cmds + "}")
    pr = sub.add_parser("pair", help="pair this PC with the Hub (paste the link from 'sudo spoolwarden pair --slicer-sync')")
    pr.add_argument("--secondary", action="store_true", help="pair this PC as a secondary (pull-only) PC")
    lg = sub.add_parser("login", help="sign in with an Enterprise user account (password or browser)")
    lg.add_argument("--username", help="username for local/LDAP sign-in")
    lg.add_argument("--browser", action="store_true", help="sign in with browser (supports MFA, LDAP, SAML, and OIDC)")
    lg.add_argument("--sso", action="store_true", help="alias for --browser")
    r = sub.add_parser("run", help="run one sync now (the scheduled task runs this every 10 minutes)")
    r.add_argument("--quiet", action="store_true", help="print nothing (the log still gets every line)")
    r.add_argument("--secondary", action="store_true", help="run in secondary (pull-only) mode")
    w = sub.add_parser("watch", help="watch for a running slicer to close, then run one sync")
    w.add_argument("--interval", type=float, default=2.0, help="poll interval in seconds (default: 2.0)")
    w.add_argument("--once", action="store_true", help="exit after the first sync triggered by a slicer closing")
    w.add_argument("--secondary", action="store_true", help="run in secondary (pull-only) mode")
    w.add_argument("--quiet", action="store_true", help="print nothing (the log still gets every line)")
    sub.add_parser("retry-report", help="send an install report that the Hub refused again, now")
    dr = sub.add_parser("dismiss-report", help="give up a refused install report, so that uploads go on")
    dr.add_argument("-y", "--yes", action="store_true", help="dismiss without asking")
    sub.add_parser("status", help="show the Hub, the Bambu Studio folders (the one uploaded and the others it "
                                  "installs into) and Orca Slicer's, a wait for a slicer to close, the last run "
                                  "and the installed build")
    unp = sub.add_parser("unpair", help="forget Spoolwarden and delete this PC's token")
    unp.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    sub.add_parser("config", help="open Configure Slicer Sync to manage slicer folders")
    au = sub.add_parser("apply-updates", help="in one of the other Bambu Studio folders, replace presets listed as "
                                              "differing ('status': Kept, differ) with the build's copy")
    au.add_argument("--folder", required=True, help="the folder, as <variant>-<user id> (e.g. BambuStudioBeta-123)")
    which = au.add_mutually_exclusive_group(required=True)
    which.add_argument("--name", action="append", help="one listed preset (repeat for more)")
    which.add_argument("--all", action="store_true", help="every listed preset of that folder")
    au.add_argument("--dry-run", action="store_true", help="only show what would be written")
    recovery = sub.add_parser("recover", help="preview or apply local slicer preset recovery")
    from sw_sync.sync_slicers import native_adapters
    recovery.add_argument("--target", required=True, choices=sorted(native_adapters()))
    operation = recovery.add_mutually_exclusive_group(required=True)
    operation.add_argument("--reconcile", action="store_true", help="inspect the interrupted installation receipt")
    operation.add_argument("--restore", metavar="PRESET", help="restore the previous managed version of a preset")
    recovery.add_argument("--apply", action="store_true", help="apply the recovery after previewing it")
    ex = sub.add_parser("exports", help="list additional slicer exports or stage a validated download")
    ex.add_argument("--target", help="download the named export without installing it")
    native = ex.add_mutually_exclusive_group()
    native.add_argument("--status", action="store_true", help="inspect this PC's staged and native install receipts offline")
    native.add_argument("--plan", action="store_true", help="preview installation into the local slicer")
    native.add_argument("--install", action="store_true", help="install managed presets into the local slicer")
    se = sub.add_parser("submit-enroll", help="enroll a separate companion submit credential (reads token from stdin/prompt)")
    se.add_argument("--address", required=True, help="Hub host or host:port")
    se.add_argument("--ca-cert", help="path to Hub CA certificate PEM for strict TLS verification")
    se.add_argument("--fp", help="optional leaf certificate SHA-256 fingerprint pin")
    se.add_argument("--tls-mode", default="strict_ca", choices=["strict_ca", "pinned", "strict_ca_pinned"])
    se.add_argument("--token-stdin", action="store_true", help="read the submit token from stdin")
    sb = sub.add_parser("submit", help="upload and submit a printable artifact via companion submit")
    sb.add_argument("file", help="path to the printable artifact (.gcode, .bgcode, .3mf)")
    sb.add_argument("--project", default="", help="production project identifier")
    sb.add_argument("--pool", help="target printer pool ID")
    sb.add_argument("--printer", help="target printer ID")
    sb.add_argument("--queue", action="store_true", help="stage in the opt-in offline submission queue")
    sq = sub.add_parser("submit-queue", help="manage the opt-in offline submission queue")
    sq_sub = sq.add_subparsers(dest="queue_cmd", required=True)
    sq_sub.add_parser("list", help="list queued submission items")
    sq_sub.add_parser("retry", help="retry pending queued items with original context/key")
    sq_rec = sq_sub.add_parser("reconcile", help="query reconciliation status for held items")
    sq_rec.add_argument("--queue-id", help="optional specific queue_id to inspect")
    sq_new = sq_sub.add_parser("new-order", help="explicitly supersede a held item and create a new order")
    sq_new.add_argument("queue_id", help="queue_id of the held item")
    sq_new.add_argument("-y", "--yes", action="store_true", help="confirm creating a new order without prompting")
    sq_rm = sq_sub.add_parser("remove", help="take an item that was not sent out of the queue; your file stays")
    sq_rm.add_argument("queue_id", help="queue_id from 'submit-queue list'")
    sq_rm.add_argument("-y", "--yes", action="store_true", help="remove without asking")
    sq_w = sq_sub.add_parser("watch", help="watch an explicit export folder for completed artifacts")
    sq_w.add_argument("folder", help="folder to watch")
    sq_w.add_argument("--project", default="", help="production project identifier")
    sq_w.add_argument("--destination", default="hub", help="target pool/printer or 'hub'")
    sq_w.add_argument("--interval", type=float, default=0.5, help="poll interval in seconds")
    sq_w.add_argument("--once", action="store_true", help="queue the files that are in the folder now, then exit")
    if _linux():
        sub.add_parser("install-timer", help="run the sync every 10 minutes (a systemd user timer; no root)")
        sub.add_parser("uninstall-timer", help="stop and remove the systemd user timer")
    return p


def _old_program(exe_dir: Path | None) -> Path | None:
    """The program of a release from before the rename that was installed after this frozen build, if there is one.

    Installing such a release over this one (a rollback) puts its program and its scheduled task or timer back, but
    leaves this build and its task or timer in place: this build then stands aside, so that only the release the owner
    went back to runs. Installing this release again removes the old program (the Windows installer's [InstallDelete],
    linux/install.sh). Windows: the old exe beside this one. Linux: ~/.local/opt/filament-kit-sync beside this
    build's own folder."""
    if exe_dir is None:
        return None
    old = exe_dir / f"{OLD_APP}.exe" if sys.platform == "win32" else exe_dir.parent / OLD_APP / OLD_APP
    return old if store.win_long_path(old).is_file() else None


def _retire_old_program() -> None:
    """Once this build's timer is on, remove the program folder of a release from before the rename (Linux; kept
    until then so its timer goes on syncing) and point the old command's symlink at this build. This build takes
    over, so it no longer stands aside: store.ROLLED_BACK goes. All of it runs under ROLLED_BACK_LOCK, which a run
    of the timer just switched on also takes before it decides to stand aside (_stands_aside)."""
    exe_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else None
    if exe_dir is None:
        return
    with _rolled_back_lock(exe_dir):
        _retire_locked(exe_dir, store.linux_data_dir(os.environ))


def _retire_locked(exe_dir: Path, data_parent: Path) -> None:
    old = _old_program(exe_dir)
    if old is not None and sys.platform != "win32":
        gone = old.parent.with_name(f"{OLD_APP}.retired-{os.getpid()}")
        try:
            os.replace(old.parent, gone)
        except OSError:
            gone = old.parent
        link = Path(os.environ.get("HOME") or Path.home()) / ".local" / "bin" / OLD_APP
        if link.is_symlink() and Path(os.readlink(link)).parent == old.parent:
            link.unlink()
            link.symlink_to(_self_exe())
        shutil.rmtree(gone, ignore_errors=True)
    store.win_long_path(data_parent / store.DATA_NAME / store.ROLLED_BACK).unlink(missing_ok=True)


@contextlib.contextmanager
def _rolled_back_lock(exe_dir: Path):
    """Serialise a run deciding whether to stand aside with install-timer retiring the old program: the new timer
    fires at once when it is switched on, and its run must see either the old program and the mark, or neither.
    POSIX only (install-timer is Linux only); without a lock file (a read-only folder) it goes on unlocked."""
    try:
        import fcntl
        f = open(exe_dir / ROLLED_BACK_LOCK, "a")
    except (ImportError, OSError):
        yield
        return
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _drop_schedule() -> None:
    """Remove this build's scheduled task (Windows) or timer (Linux): it was left behind by the uninstall of the
    release it had been rolled back to. Installing this release again puts it back."""
    if sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([studio.system_tool("schtasks"), "/delete", "/tn", TASK_NAME, "/f"],
                           capture_output=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    elif _linux():
        sc, where, units = _timer_places()
        timer.uninstall(units, stamp=timer.stamp_file(where), systemctl=sc, echo=lambda line: None)


def _stands_aside(exe_dir: Path | None, data_parent: Path, *, quiet: bool) -> bool:
    """True when this frozen build must do nothing: a release from before the rename was installed over it (a
    rollback), or was and has been uninstalled since (store.ROLLED_BACK, left in the new-named data folder by the
    first case, says so). In the second case its data folder may have been deleted with it; then the new-named copy
    goes too, so that the data the owner deleted is not copied back (store.data_dirs), and this build's own task or
    timer, left behind, is removed. The mark is kept out of this build's folder, which the old release's uninstaller
    empties on Windows; installing this release again acts on it (the installer's ClearRolledBackMark, install.sh).
    Decided under ROLLED_BACK_LOCK, so install-timer retiring the old program (_retire_old_program) is never seen
    half done; without the lock, the mark is checked once more."""
    if exe_dir is None:
        return False
    with _rolled_back_lock(exe_dir):
        return _stands_aside_locked(exe_dir, data_parent, quiet=quiet)


def _stands_aside_locked(exe_dir: Path, data_parent: Path, *, quiet: bool) -> bool:
    mark = data_parent / store.DATA_NAME / store.ROLLED_BACK
    old = _old_program(exe_dir)
    if old is not None:
        if store.win_long_path(mark.parent).is_dir():                # no copy, nothing for a later uninstall to leave behind
            with contextlib.suppress(OSError):
                store.win_long_path(mark).touch()
        if _old_program(exe_dir) is None:       # install-timer retired the old program meanwhile: not rolled back
            store.win_long_path(mark).unlink(missing_ok=True)
        if not quiet:
            _out(f"An older Slicer Sync ({old}) is installed and is the one in use; this one does nothing.")
        return True
    if not store.win_long_path(mark).exists():
        return False
    if not store.win_long_path(data_parent / store.OLD_DATA_NAME).exists():
        shutil.rmtree(store.win_long_path(data_parent / store.DATA_NAME, tree=True), ignore_errors=True)
    _drop_schedule()
    if not quiet:
        _out("This Slicer Sync was replaced by an older release that has since been uninstalled; it does nothing, "
             "and its schedule is removed, until it is installed again.")
    return True


def main(argv: list[str] | None = None) -> int:
    _utf8_redirected()
    args = _parser().parse_args(argv)
    layout = None
    if _linux() and not args.appdata and not args.localappdata:
        layout = studio.LinuxLayout.from_env(os.environ)
        appdata, parent = None, store.linux_data_dir(os.environ)
    elif _macos() and not args.appdata and not args.localappdata:
        layout = studio.MacLayout.from_env(os.environ)
        appdata, parent = None, store.mac_data_dir(os.environ)
    else:
        appdata = Path(args.appdata or os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        parent = Path(args.localappdata or os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    exe_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else None
    # install-timer takes over from the old release, so it runs even while this build stands aside
    if args.cmd != "install-timer" and _stands_aside(exe_dir, parent, quiet=getattr(args, "quiet", False)):
        return 0
    if args.cmd in ("install-timer", "uninstall-timer"):
        return cmd_timer(args.cmd == "install-timer")
    dirs = store.data_dirs(parent)
    try:
        return _dispatch(args, dirs, appdata, layout)
    finally:
        store.mirror(dirs)


def _dispatch(args: argparse.Namespace, dirs: store.AppDirs, appdata: Path | None, layout) -> int:
    """Run the command `args` names against the sync's folders."""
    if args.cmd == "pair":
        dirs.ensure()
        return cmd_pair(dirs, appdata, layout, secondary=args.secondary)
    if args.cmd == "login":
        return cmd_login(dirs, username=args.username, sso=args.sso, browser=args.browser)
    if args.cmd == "run":
        return cmd_run(dirs, appdata, args.quiet, layout, secondary=args.secondary)
    if args.cmd == "watch":
        return cmd_watch(dirs, appdata, layout, interval=args.interval, once=args.once,
                         secondary=args.secondary, quiet=args.quiet)
    if args.cmd == "status":
        return cmd_status(dirs, appdata, layout)
    if args.cmd == "retry-report":
        return cmd_retry_report(dirs, appdata, layout)
    if args.cmd == "dismiss-report":
        return cmd_dismiss_report(dirs, yes=args.yes)
    if args.cmd == "recover":
        return cmd_recover(dirs, args.target, args.restore, apply=args.apply)
    if args.cmd == "exports":
        return cmd_exports(dirs, args.target, native=args.plan or args.install, apply=args.install, status=args.status)
    if args.cmd == "apply-updates":
        return cmd_apply_updates(dirs, args.folder, None if args.all else args.name, args.dry_run)
    if args.cmd == "submit-enroll":
        return _plainly(args.cmd, lambda: cmd_submit_enroll(
            dirs, address=args.address, ca_cert=args.ca_cert, fp=args.fp, tls_mode=args.tls_mode,
            token_stdin=args.token_stdin))
    if args.cmd == "submit":
        return _plainly(args.cmd, lambda: cmd_submit(
            dirs, file_path=args.file, project=args.project, pool=args.pool, printer=args.printer,
            queue_offline=args.queue))
    if args.cmd == "submit-queue":
        return _plainly(args.cmd, lambda: cmd_submit_queue(dirs, args))
    if args.cmd == "config":
        from sw_sync import config_gui
        gui_argv = []
        if args.appdata:
            gui_argv.extend(["--appdata", args.appdata])
        if args.localappdata:
            gui_argv.extend(["--localappdata", args.localappdata])
        return config_gui.main(gui_argv)
    return cmd_unpair(dirs, yes=args.yes)


if __name__ == "__main__":
    sys.exit(main())
