"""Remote OTA update and restart control for the Weigh Station."""
from __future__ import annotations

import inspect
import logging
import os
import stat
import subprocess
import threading
import time

from . import state as st

log = logging.getLogger("intake-station")

_lock = threading.Lock()
_status: dict = {
    "state": "idle",
    "target_version": None,
    "started_at": None,
    "finished_at": None,
    "error": None,
    "last_result": None,
}
# The root service's answer (ota_apply.py) to an update request is shown when it is at least this new (time.time());
# 0.0 at start, since the update may have restarted the station while it ran; None when no request is waiting.
_answer_since: float | None = 0.0
RESULT_FILE = "result.xml"      # the root service's answer, beside the request (ota_apply.RESULT_FILE)
MAX_ANSWER = 4096               # an answer is a few lines; a larger file is not one
WORKING_LIMIT = 3900            # seconds: the root service may run 1 h (TimeoutStartSec), a "working" older is dead
PROC_STAT = "/proc/stat"        # Linux: its `btime` line is when the system booted (seconds, as time.time())


def _boot_time() -> float | None:
    """When the system booted, or None where that is not known (not Linux, unreadable)."""
    try:
        with open(PROC_STAT, encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _ota_dir():
    from .. import config
    return config.paths().state / "station-ota"


def _read_answer() -> dict | None:
    """The root service's answer in station-ota/result.xml, or None when there is none that can be read. A link is
    not followed."""
    from ..profiles import statexml
    try:
        fd = os.open(_ota_dir() / RESULT_FILE, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ANSWER:
            return None
        raw = os.read(fd, MAX_ANSWER + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        d = statexml.loads(raw, "result")
    except statexml.StateXmlError:
        return None
    return d if isinstance(d, dict) else None


def _forget_answer(shown: dict) -> None:
    """Remove the answer just shown from the station's own folder, so the next start does not show it again; one the
    root service replaced since it was read stays."""
    if _read_answer() != shown:
        return
    try:
        os.unlink(_ota_dir() / RESULT_FILE)
    except OSError:
        pass


def _take_answer() -> None:
    """With _lock held: show the root service's answer to the update request this station waits on (a restart's
    answer, or one older than the request, is not it; a refusal names no action)."""
    global _answer_since
    if _answer_since is None:
        return
    a = _read_answer()
    at = a.get("finished_at") if a else None
    if not a or a.get("action") not in ("update", None) or (a.get("action") is None and a.get("state") != "error") \
            or isinstance(at, bool) or not isinstance(at, (int, float)) or at < _answer_since:
        return
    state, error = a.get("state"), None
    if state == "working":
        boot = _boot_time()
        if boot is not None and at < boot:      # the root service is a oneshot: it did not outlive the restart
            state, error = "error", "the update was interrupted: the system restarted while it ran"
        elif time.time() - at < WORKING_LIMIT:
            _status["state"] = "updating"
            return
        else:
            state, error = "error", "the update did not finish (no answer from the root service)"
    elif state == "error":
        error = str(a.get("error") or "the update failed")[:300]
    elif state != "done":
        return
    _status["state"] = "idle" if state == "done" else "error"
    _status["finished_at"] = at
    _status["error"] = error
    _status["last_result"] = "ok" if state == "done" else "error"
    _answer_since = None
    _forget_answer(a)


def status() -> dict:
    """Thread-safe snapshot of the station's OTA state."""
    with _lock:
        _take_answer()
        return dict(_status)


def _invoke_runner(runner, target_version: str | None) -> None:
    try:
        sig = inspect.signature(runner)
        params = [p for p in sig.parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)]
    except (ValueError, TypeError):
        params = []
    if params:
        runner(target_version)
    else:
        runner()


def _is_unprivileged() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() != 0


def _write_request(action: str, target_version: str | None = None) -> None:
    """Write an atomic OTA/restart request trigger under state dir for a root helper, or raise if unprivileged."""
    from .. import config
    from ..profiles import statexml

    d = config.paths().state / "station-ota"
    payload = {"action": action, "target_version": target_version}
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = d / "request.xml.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(statexml.dumps("request", payload))
        os.replace(tmp, d / "request.xml")
    except OSError as e:
        raise RuntimeError(
            f"cannot perform station {action} as unprivileged user (no root helper available): {e}"
        ) from e


QUEUED = "queued"      # what a default runner answers when it only left a request file for a root helper


def _default_update_runner(target_version: str | None) -> str | None:
    from .. import config, updates
    if target_version is not None:
        raise RuntimeError(f"target_version pinning is not supported: {target_version}")
    if _is_unprivileged():
        _write_request("update", target_version)
        return QUEUED
    rc = updates.update(config.load())
    if rc != 0:
        raise RuntimeError(f"update exited with code {rc}")


def _default_restart_runner() -> None:
    if _is_unprivileged():
        _write_request("restart")
        return
    subprocess.run(["systemctl", "restart", "filament-kit-station"], check=True)


def trigger_update(target_version: str | None = None, runner=None) -> tuple[int, dict]:
    """Start a background OTA update unless disabled or already running."""
    if not st.settings.get("auto_ota", True):
        return 409, {
            "error": "auto_ota_disabled",
            "message": "Remote OTA updates are disabled on this Weigh Station.",
        }
    global _answer_since
    ver = str(target_version).strip()[:64] if isinstance(target_version, str) and target_version.strip() else None
    with _lock:
        _take_answer()
        if _status["state"] == "updating":
            return 409, {
                "error": "ota_in_progress",
                "message": "An update is already running.",
            }
        _answer_since = None
        _status["state"] = "updating"
        _status["target_version"] = ver
        _status["started_at"] = time.time()
        _status["finished_at"] = None
        _status["error"] = None
        snapshot = dict(_status)

    def _run() -> None:
        global _answer_since
        asked = time.time()
        try:
            if runner is not None:
                _invoke_runner(runner, ver)
                result = None
            else:
                result = _default_update_runner(ver)
        except Exception as e:  # noqa: BLE001
            log.exception("station ota update failed")
            with _lock:
                _status["state"] = "error"
                _status["finished_at"] = time.time()
                _status["error"] = str(e)
                _status["last_result"] = "error"
        else:
            with _lock:
                # a request file only waits for the root helper: it is not an update that happened
                _status["state"] = QUEUED if result == QUEUED else "idle"
                _status["finished_at"] = time.time()
                _status["error"] = None
                _status["last_result"] = QUEUED if result == QUEUED else "ok"
                if result == QUEUED:            # from now on the root service's answer is this request's
                    _answer_since = asked

    threading.Thread(target=_run, name="station-ota-update", daemon=True).start()
    return 200, {"ok": True, **snapshot}


def trigger_restart(runner=None) -> tuple[int, dict]:
    """Restart the Weigh Station service in a background daemon thread."""
    with _lock:
        _take_answer()
        if _status["state"] == "updating":
            return 409, {
                "error": "ota_in_progress",
                "message": "An update is already running.",
            }
        # an update request still waits for the root helper: it restarts the station anyway, so it is kept
        update_waits = _status["state"] == QUEUED and _answer_since is not None \
            and (_ota_dir() / "request.xml").is_file()

    if runner is None and _is_unprivileged():     # only a request file for the root helper: answer what is true, and say a failure to write it
        if update_waits:
            return 202, {"ok": True, "queued": True, "restarting": False}
        try:
            _write_request("restart")
        except RuntimeError as e:
            log.exception("station restart request failed")
            return 503, {"error": "restart_not_possible", "message": str(e)}
        return 202, {"ok": True, "queued": True, "restarting": False}

    def _run() -> None:
        try:
            if runner is not None:
                runner()
            else:
                _default_restart_runner()
        except Exception:  # noqa: BLE001
            log.exception("station restart failed")

    threading.Thread(target=_run, name="station-ota-restart", daemon=True).start()
    return 200, {"ok": True, "restarting": True}
