"""`python -m spoolwarden.station.ota_apply`: the station OTA service (hostlayout.STATION_OTA_UNIT), root, started by its
path unit when the station has left an update or restart request (ota.py `_write_request`).

The request sits in a folder the station's service user owns, so it is read as pair_apply reads a pairing: the folder is
opened without following a link, and the file is opened and removed relative to that open folder; a plain file of at most
MAX_BYTES, read once and removed before anything else happens. Only two things are ever done: `update` (the same update
the command line runs) and `restart` (the station's unit); an update request with `restart_after` also restarts the
station's unit after the update, whatever its outcome, and only then writes the answer (a restart asked for while the
update waited). Nothing else the file says is used. The answer goes to
`result.xml` in the same folder (state `working`, then `done` or `error`), written through the open folder and never
through a link the station's user may have put there, for the station to show as the state of its request.
"""
from __future__ import annotations

import logging
import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from .. import config, hostlayout, logging_cfg
from ..profiles import statexml
from . import pair_apply

log = logging.getLogger("intake-station")      # the station's log name, as pair_apply uses it
MAX_BYTES = 4096                    # a request is a few lines; anything larger is not one
REQUEST_FILE = "request.xml"        # the name ota.py writes and the path unit watches
RESULT_FILE = "result.xml"          # the answer the station reads
ACTIONS = ("update", "restart")     # what a request may ask for


def ota_dir() -> Path:
    """`station-ota/` in the station's own state folder (systemd's StateDirectory, owned by its service user). systemd
    lists several folders with `:`, which is os.pathsep there; on Windows (the tests) `:` is part of a drive name."""
    return Path(os.environ.get("STATE_DIRECTORY", hostlayout.STATION_STATE).split(os.pathsep)[0]) / "station-ota"


def _run(cmd: list[str]) -> int:
    return subprocess.run(cmd, check=False).returncode


def _gone(name: str, dfd: int | None) -> bool:
    """Nothing is left at `name` (relative to the open folder `dfd`, or a whole path without one)."""
    try:
        os.stat(name, follow_symlinks=False, **({"dir_fd": dfd} if dfd is not None else {}))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def read_request(path: Path) -> dict:
    """The checked request: {"action": "update"|"restart", "restart_after": bool}. The file is removed in every case.
    Raises FileNotFoundError when there is none, pair_apply.DropError for one that is not a plain request or that could
    not be removed."""
    dfd = pair_apply._open_folder(path)
    name = path.name if dfd is not None else str(path)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                         **({"dir_fd": dfd} if dfd is not None else {}))
        except FileNotFoundError:
            raise
        except OSError as e:
            pair_apply._remove(name, dfd)
            raise pair_apply.DropError(f"cannot open the request safely ({type(e).__name__})") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > MAX_BYTES:
                raise pair_apply.DropError("the request is not a plain file of at most 4 KiB")
            raw = os.read(fd, MAX_BYTES + 1)
        finally:
            os.close(fd)
            pair_apply._remove(name, dfd)
        # the path unit starts this service again for as long as the file is there: a request that stays would be done
        # again on every start, so one that could not be removed is not done at all
        if not _gone(name, dfd):
            raise pair_apply.DropError("the request could not be removed, so it was not done")
    finally:
        if dfd is not None:
            os.close(dfd)
    try:
        d = statexml.loads(raw, "request")
    except statexml.StateXmlError:
        raise pair_apply.DropError("the request is not XML of the expected form") from None
    action = d.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise pair_apply.DropError("the request asks for something other than an update or a restart")
    if d.get("target_version") is not None:
        raise pair_apply.DropError("target_version pinning is not supported")
    return {"action": action, "restart_after": action == "update" and d.get("restart_after") is True}


def write_result(folder: Path, action: str | None, state: str, error: str | None = None) -> None:
    """Put the answer in `folder`/result.xml, replacing any file there (a link too, which is not followed). A folder
    that cannot be opened safely gets none."""
    data = statexml.dumps("result", {"action": action, "state": state, "error": error, "finished_at": time.time()})
    try:
        dfd = pair_apply._open_folder(folder / RESULT_FILE)
    except (OSError, pair_apply.DropError):
        log.error("station ota: the answer could not be written (the folder is not safe)")
        return
    tmp = RESULT_FILE + ".tmp"
    try:
        if dfd is None:                     # no directory descriptors (the tests on Windows): plain paths
            (folder / tmp).write_bytes(data)
            os.replace(folder / tmp, folder / RESULT_FILE)
            return
        pair_apply._remove(tmp, dfd)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dfd)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.rename(tmp, RESULT_FILE, src_dir_fd=dfd, dst_dir_fd=dfd)       # a link in the way is replaced, not followed
    except OSError as e:
        log.error("station ota: the answer could not be written (%s)", type(e).__name__)
    finally:
        if dfd is not None:
            os.close(dfd)


def _do(action: str) -> str | None:
    """Do what was asked; None when it went well, else why not."""
    if action == "restart":
        rc = _run(["systemctl", "restart", hostlayout.STATION_UNIT])
        return None if rc == 0 else f"systemctl restart exited with code {rc}"
    from .. import datastore_mode, update_preflight, updates
    try:
        rc = updates.update(config.load())
    except datastore_mode.DatastoreRefused as exc:
        return update_preflight.refusal_text(exc)
    return None if rc == 0 else f"update exited with code {rc}"


@contextmanager
def _stops():
    """A SIGTERM or SIGHUP (`systemctl stop`, the unit's time limit) at any point of the run: the first one while the
    request is being done ends it with SystemExit, so the answer is still written and a requested restart still done;
    any later one, and every one while the restart and the answer are done (`stopping.done`), is only logged, so each
    is done once and nothing loops. systemd's kill after its stop timeout still ends a stuck run; SIGKILL cannot be
    handled (ExecStopPost starts the units again then). The update's install puts its own handler in for its step and
    this one back after it. The old handlers are put back at the end."""
    stopping = SimpleNamespace(done=False)

    def _stop(signum, frame):
        if stopping.done:
            log.warning("station ota: signal %s while finishing; the restart and the answer are done first", signum)
            return
        stopping.done = True
        raise SystemExit(128 + signum)
    old = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)       # no SIGHUP on Windows
        if sig is None:
            continue
        try:
            old[sig] = signal.signal(sig, _stop)
        except ValueError:              # not the main thread
            pass
    try:
        yield stopping
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def main() -> int:
    try:
        cfg = config.load()
    except (OSError, ValueError):
        cfg = {}
    logging_cfg.configure(cfg, logger_name="intake-station")
    folder = ota_dir()
    try:
        req = read_request(folder / REQUEST_FILE)
    except FileNotFoundError:
        return 0
    except pair_apply.DropError as e:
        log.error("station ota request not done: %s", e)
        write_result(folder, None, "error", str(e))
        return 1
    except OSError as e:
        log.error("station ota request not done: the folder could not be read (%s)", type(e).__name__)
        return 1
    action = req["action"]
    with _stops() as stopping:
        try:
            try:
                write_result(folder, action, "working")
                why = _do(action)
            except Exception as e:  # noqa: BLE001 - what the update raised is the answer, never a crash
                log.exception("station ota %s failed", action)
                why = f"{type(e).__name__}: {e}"[:300]
            finally:
                stopping.done = True        # from here a stop is only logged
        except SystemExit as e:     # a stop, through this handler or the install's own
            stopping.done = True
            why = f"the {action} was stopped (exit {e.code})"
        if req.get("restart_after"):    # before the answer: a station the install restarted meanwhile reads "working"
            try:
                restart_why = _do("restart")
            except Exception as e:  # noqa: BLE001 - the answer says it, never a crash
                restart_why = f"{type(e).__name__}: {e}"
            if restart_why is not None:
                log.error("station ota restart after the %s failed: %s", action, restart_why)
                why = f"{why or 'the update was done'}; the restart failed: {restart_why}"[:300]
        if why is not None:
            log.error("station ota %s failed: %s", action, why)
            write_result(folder, action, "error", why)
        else:
            log.info("station ota %s done", action)
            write_result(folder, action, "done")
    return 0 if why is None else 1


if __name__ == "__main__":
    sys.exit(main())
