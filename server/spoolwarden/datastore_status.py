"""One status of the database mode for all four interfaces (docs/architecture/datastore-mode.md, "Status for the
interfaces").

The conversion publishes its last durable checkpoint in `datastore-status.json` beside the mode record: root writes
it, every account reads it. `view` lays the live record and the Hub's readiness over that checkpoint. No reader opens a
store that has moved, or the root-only run file or journal. A file that is damaged or of another format reads as
unavailable, and "finished" is only ever what the conversion itself wrote."""
from __future__ import annotations

import asyncio
import calendar
import contextlib
import contextvars
import hashlib
import html
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from . import datastore_mode as dm, hostlayout

log = logging.getLogger(__name__)            # a status that could not be written or read
FORMAT = 1                                  # the format this code writes, and the only one it reads
FILE_NAME = "datastore-status.json"         # beside the mode record
MAX_BYTES = 4096                            # a larger file is not a status
ASK_SECONDS = 2.5                           # a Hub that answers takes at most its database's 2 s and the way
BUSY_ASK_SECONDS = 15.0                     # /api/info after a passed check: its reads each wait for a connection
LOOKUP_SECONDS = 2.0                        # a status request's sign-in lookup: the readiness check's own limit
WAIT_SECONDS = 2.2                          # a status request's whole wait: below the web unit's ASK_SECONDS
RUN_LOCK_NAME = "datastore-run.lock"        # root's own lock file (0600) by which the commands exclude each other
LOOKUPS_PER_SECOND = 4                      # a queue of lookups slower than this is a database too slow to wait for
PHASES = ("", "freeze", "snapshot", "import", "check", "seal", "activate", "archive", "finished",
          "abandoning", "abandoned")        # "" holds only the last backup's time: no run has published yet
COMPONENTS = ("inventory", "listener", "schema", "privileges")    # what stands behind /api/ready
STATES = ("ok", "failed", "unchecked")      # what a component may say
_PASSED = {                                 # readiness reason -> the components its check order proves (ok, failed)
    "schema_mismatch": ((), "schema"),
    "write_unavailable": (("schema",), ""),
    "privilege_missing": (("schema",), "privileges"),
    "listener_pending": (("schema", "privileges"), ""),    # the listener is waiting, not failed
    "inventory_unavailable": (("schema", "privileges", "listener"), "inventory"),
}
_KEYS = frozenset({"format", "run", "phase", "done", "total", "observed", "mode", "generation", "cutover", "reason",
                   "action", "backup_at", "components"})    # exactly what the file holds
_RUN = re.compile(r"[0-9a-f-]{0,36}")       # a run id
_CODE = re.compile(r"[a-z_.]{0,64}")        # a reason code or an action id
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")    # when a checkpoint was written
_CUTOVER = re.compile(r"[0-9a-f]{0,16}")    # the digest of a record's cutover id
_BARE = re.compile(r"sudo spoolwarden(?: (?:--)?[a-z][a-z-]*)+")    # a command a text writes without backticks
UNANSWERED = "hub_unanswered"               # a reason of the status alone: the Hub was asked and did not say
STOPPED = "conversion_stopped"              # a reason of the status alone: a run ended without finishing or abandoning
REASONS = {             # the reasons only this status gives -> one plain sentence
    UNANSWERED: "The Hub did not answer.",
    STOPPED: "The move to PostgreSQL stopped before it ended.",
}
ACTIONS = {             # their action ids -> the one action that helps
    UNANSWERED: "run `sudo spoolwarden status` on the Hub, start the Hub if it is stopped, then look again",
    STOPPED: "go on with `sudo spoolwarden datastore migrate --resume`, or end it with `--abandon`",
    f"{STOPPED}.resume": "go on with `sudo spoolwarden datastore migrate --resume`",
    f"{STOPPED}.abandon": "end it with `sudo spoolwarden datastore migrate --abandon`, then start a new one",
}
_RUN_FILE = "migration-run.xml"             # conversion_freeze.RUN_FILE: it is there while a run is unfinished
_ENDED = ("", "finished", "abandoned")      # the phases after which nothing of a run is left to do
_PASSING = (UNANSWERED, "listener_pending", "inventory_unavailable")    # what a move that runs makes of the Hub for a while
_STOPPABLE = ("", "migrating", *_PASSING)    # reasons a dead run replaces
_BLOCKING = (UNANSWERED, "database_unreachable", "database_binding_mismatch", "cutover_unreadable",
             "stale_dataset")               # readiness reasons with which no sign-in can be read
_holding: set[str] = set()                  # the folders whose run lock this process holds
_unmarked: dict[str, int] = {}              # folder -> the open sign of a run here whose lock is not yet had
_dropped: set = set()                       # status answers past their limit, held until they end
_busy = contextvars.ContextVar("datastore_busy", default=False)    # this request's sign-in was told "database busy"


def path(record: Path | None = None) -> Path:
    return Path(record or dm.record_path()).with_name(FILE_NAME)


def action_id(state: dm.ModeState) -> str:
    """The name of the one allowed way on for this state: the key of its text in every interface's catalogue."""
    if not state.reason:
        return ""
    if state.reason == "migration_interrupted":
        for way, text in dm.WAY_OUT_ACTIONS.items():
            if state.record_action == text:
                return f"{state.reason}.{way}"
    if dm.unasked_hold(state.record):    # `datastore verify` names the way: revalidate, or a restore's word
        return "recovery_required"
    if state.reason in ("sealed_source", "stale_dataset") and state.record_action:
        return f"record.{state.reason}"
    return state.reason


def _mode(record: Path | None) -> dm.ModeState:
    return dm.read_mode() if record is None else dm.read_mode(record)


def told(record: Path | None = None) -> dm.ModeState:
    """The mode as /api/ready tells it: a file mode with a seal beside its stores is a Hub that has moved."""
    from . import readiness

    state = _mode(record)
    if record is None and state.ok and state.mode in dm.FILE_MODES and readiness._sealed():
        return dm.ModeState(dm.RECOVERY_REQUIRED, "sealed_source", record=state.record,
                            record_action=dm.RECORD_ACTIONS["sealed_source"])
    return state


def code_html(text: str) -> str:
    """A reason or an action as HTML of a page without scripts: each command in its own <code>, to select and copy, and
    no backtick on the page."""
    out = []
    for index, piece in enumerate(text.split("`")):
        if index % 2:
            out.append(f"<code>{html.escape(piece)}</code>")
        else:
            out.append(_BARE.sub(r"<code>\g<0></code>", html.escape(piece)))
    return "".join(out)


# ---- the file ----

def _digest(record: dm.Record | None) -> str:
    """A short name for the record's cutover, "" without one: a file of another installation is told apart by it."""
    ident = record.cutover_id if record else ""
    return hashlib.sha256(ident.encode()).hexdigest()[:16] if ident else ""


def _count(value: object) -> bool:
    return value is None or (type(value) is int and 0 <= value < 10 ** 12)


def _valid(data: object) -> bool:
    if not isinstance(data, dict) or set(data) != _KEYS or data["format"] != FORMAT or type(data["format"]) is not int:
        return False
    parts = data["components"]
    return (isinstance(data["run"], str) and bool(_RUN.fullmatch(data["run"]))
            and data["phase"] in PHASES and data["mode"] in dm.MODES
            and all(_count(data[key]) for key in ("done", "total", "backup_at"))
            and (data["done"] is None or data["total"] is None or data["done"] <= data["total"])
            and type(data["generation"]) is int and data["generation"] >= 0
            and isinstance(data["cutover"], str) and bool(_CUTOVER.fullmatch(data["cutover"]))
            and all(isinstance(data[key], str) and _CODE.fullmatch(data[key]) for key in ("reason", "action"))
            and isinstance(data["observed"], str) and bool(_TIME.fullmatch(data["observed"]))
            and isinstance(parts, dict) and set(parts) == set(COMPONENTS)
            and all(value in STATES for value in parts.values()))


def load(record: Path | None = None) -> tuple[str, dict | None]:
    """("none", None) without a file, ("unavailable", None) for one that cannot be trusted, else ("ok", its content).
    A file that reads as unavailable is read once more: a writer may have replaced it meanwhile."""
    first = _load(record)
    return _load(record) if first[0] == "unavailable" else first


def _load(record: Path | None) -> tuple[str, dict | None]:
    try:
        raw = dm._record_bytes(path(record))
        if len(raw) > MAX_BYTES:
            return "unavailable", None
        data = json.loads(raw.decode("ascii"))
        return ("ok", data) if _valid(data) else ("unavailable", None)
    except FileNotFoundError:
        return "none", None
    except (OSError, ValueError, TypeError, RecursionError):    # ValueError: RecordDamaged, bad JSON or bytes
        return "unavailable", None


def _write(target: Path, data: dict) -> None:
    """Atomically, for every account to read and only its writer to change."""
    from . import safe_fs

    raw = json.dumps(data, sort_keys=True).encode("ascii")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), dm.RECORD_MODE)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, dm.RECORD_MODE)
            view = memoryview(raw)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    safe_fs.fsync_dir(target.parent)


def publish(phase: str, *, run: str = "", done: int | None = None, total: int | None = None,
            backup_at: float | None = None, record: Path | None = None) -> None:
    """The conversion's checkpoint, after each durable step. The counts and the backup's time of the last one are kept
    when this one gives none. A failure is logged and never stops the conversion: readers then see the step before."""
    if dm.windows():
        return
    _mark(str(path(record).parent))
    try:
        state = _mode(record)
        _status, last = load(record)
        if last is not None:
            if backup_at is None:
                backup_at = last["backup_at"]
            if done is None and total is None and (last["run"], last["phase"]) == (run, phase):
                done, total = last["done"], last["total"]
        data = {
            "format": FORMAT, "run": run, "phase": phase, "done": done, "total": total, "observed": dm._now(),
            "mode": state.mode, "generation": state.record.generation if state.record else 0,
            "cutover": _digest(state.record), "reason": state.reason, "action": action_id(state),
            "backup_at": None if backup_at is None else int(backup_at),
            "components": dict.fromkeys(COMPONENTS, "unchecked")}
        if not _valid(data):        # no reader would take it, and the last good one would be lost
            log.warning("the conversion's status was not published: the phase %r cannot be read back", phase)
            return
        _write(path(record), data)
    except Exception as e:  # noqa: BLE001 - a status is never a reason to stop a conversion
        log.warning("the conversion's status was not published: %s: %s", type(e).__name__, e)


def settle(record: Path | None = None, *, abandon: bool = False) -> None:
    """For an answer that says no run is left: write the end that a kill or a full disk kept from the file. An
    abandon can end only an abandoned run or one of a file mode: "finished" is for the step that finishes."""
    _status, last = load(record)
    if last is None or last["phase"] in _ENDED:
        return
    mode = _mode(record).mode
    if abandon and last["phase"] != "abandoning" and mode not in dm.FILE_MODES:
        return
    end = "abandoned" if last["phase"] == "abandoning" else "finished" if mode == dm.ENTERPRISE_PG else ""
    publish(end, run=last["run"] if end else "", record=record)


@contextlib.contextmanager
def running(record: Path | None = None):
    """Held by the process that is carrying a run on. Two locks, both dropped by the kernel with the process. The
    commands exclude each other with a lock file that only root can open: a second one is refused (FreezeRefused
    "running"). A lock on the record's folder is the readers' sign that the run is alive. Any account can take that
    one, so it never refuses a command; where it cannot be had, readers only see a stopped run."""
    folder, own, sign = str(path(record).parent), -1, -1
    if os.name != "posix" or folder in _holding:
        yield
        return
    import fcntl

    try:
        own = dm._open_lock_file(Path(folder) / RUN_LOCK_NAME)
        for _ in range(20):         # one that is about to end is waited for
            try:
                fcntl.flock(own, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        else:
            from .enterprise.store.conversion_freeze import FreezeRefused

            os.close(own)
            raise FreezeRefused("running", "another command is carrying the move to PostgreSQL on: wait for it to "
                                "end, then look at `sudo spoolwarden datastore show`")
        _holding.add(folder)
        sign = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        _unmarked[folder] = sign
        for _ in range(20):         # a reader holds its shared lock for an instant
            if _mark(folder):
                break
            time.sleep(0.05)
        else:
            log.warning("the run could not be marked as running: another process holds the folder's lock")
    except OSError as e:
        log.warning("the run could not be marked as running: %s", type(e).__name__)
    try:
        yield
    finally:
        _holding.discard(folder)
        _unmarked.pop(folder, None)
        for fd in (sign, own):
            if fd >= 0:
                os.close(fd)


def _mark(folder: str) -> bool:
    """Try once for the sign of a run of this process that does not have it yet; False while another holds the
    folder's lock. Each checkpoint tries again."""
    sign = _unmarked.get(folder)
    if sign is None:
        return True
    import fcntl

    try:
        fcntl.flock(sign, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    del _unmarked[folder]
    return True


def _alive(record: Path | None = None) -> bool:
    if os.name != "posix":
        return False
    import fcntl

    try:
        fd = os.open(path(record).parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def follow(record: Path) -> None:
    """After a record write: the checkpoint takes the record's new mode and generation, so a reader can tell it from
    one that an earlier record left behind. Nothing to do without a file."""
    try:
        _status, last = load(record)
        if last is None:
            return
        state = dm.read_mode(record)
        # only the file of the record just before this one: an older one, or another installation's, stays unavailable
        if state.record is None or last["generation"] != state.record.generation - 1 \
                or last["cutover"] not in ("", _digest(state.record)):
            return
        _write(path(record), {**last, "mode": state.mode, "generation": state.record.generation,
                              "cutover": _digest(state.record),
                              "reason": state.reason, "action": action_id(state)})
    except Exception as e:  # noqa: BLE001 - nor to fail a record write
        log.warning("the conversion's status did not follow the record: %s: %s", type(e).__name__, e)


def forget(record: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path(record))


# ---- the sign-in lookup of a status request ----

class Lookups:
    """One sign-in lookup at a time, so that a silent database holds one worker and not all of them. A route calls
    `request.state.rights_read()` once its lookup is done: the next one may start, and False says that this caller has
    been answered already. All of it runs on the server's event loop."""

    def __init__(self) -> None:
        self.since: float | None = None     # monotonic start of the lookup that is running, None without one
        self.done = 0                       # lookups that have ended
        self.failed = 0.0                   # monotonic time of the last one that could not read the rights
        self.busy = False                   # that one failed because the database is busy
        self._tasks: set = set()            # the lookups still running, some of them past their limit

    async def look(self, request, lookup) -> tuple[str, object]:
        """("answer", what `lookup` gave); ("silent", None) when the database did not answer within the limit;
        ("busy", None) when this request's turn is not worth waiting for."""
        asked, first = time.monotonic(), self.done
        while self.since is not None:
            now = time.monotonic()
            if now - self.since >= LOOKUP_SECONDS:
                return "silent", None
            waited = now - asked
            if waited >= LOOKUP_SECONDS and self.done - first < waited * LOOKUPS_PER_SECOND:
                return "busy", None
            await asyncio.sleep(0.01)
        if self.failed >= asked:            # it failed while this request waited for it
            _busy.set(self.busy)
            return "busy", None
        self.since = time.monotonic()
        read, held, late = asyncio.Event(), [True], []

        def release() -> None:
            if held:
                held.clear()
                self.since = None
                self.done += 1

        def rights_read() -> bool:
            release()
            read.set()
            return not late and not getattr(request.state, "status_late", False)

        def ended(task) -> None:
            release()
            self._tasks.discard(task)
            if not task.cancelled():
                task.exception()            # a late one's error has no caller left

        request.state.rights_read = rights_read
        task = asyncio.ensure_future(lookup(request))
        self._tasks.add(task)
        task.add_done_callback(ended)
        waiter = asyncio.ensure_future(read.wait())
        try:
            await asyncio.wait({task, waiter}, timeout=LOOKUP_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        if task.done() or read.is_set():
            try:
                response = await task
            except Exception as e:
                self._note_busy(e)
                raise
            self._note_busy(response)
            return "answer", response
        late.append(True)                   # it goes on alone and keeps the others out until it ends
        return "silent", None

    def _note_busy(self, said: object) -> None:
        """Keep whether a sign-in's error or 503 answer says the database answers but is busy."""
        from .enterprise.store import errors

        if getattr(said, "status_code", None) == 503:
            try:
                self.busy = json.loads(said.body).get("reason") in errors.BUSY_REASONS
            except (AttributeError, ValueError):
                self.busy = False
        else:
            self.busy = errors.busy_reason(said) is not None
        _busy.set(self.busy)


def silent(*, wait: bool = True) -> dict:
    """What a late lookup is told: the running readiness check's refusal (waited for when `wait`), else the last
    one's; where neither refuses, only that the Hub did not answer in time. No check is started for it."""
    from . import readiness

    from .enterprise.store import pool

    if pool.used_up():    # the lookup is late because it waits for a connection: the Hub is busy, not silent
        _busy.set(True)
    known = readiness.probe() if wait and readiness.checking() else readiness.last()
    return known if known and not known.get("ready") else {"ready": False, "reason": UNANSWERED}


def _drop(task) -> None:
    _dropped.discard(task)
    if not task.cancelled():
        task.exception()                # a late one's error has no caller left


async def limited(request, answer, late: Callable[[], object], *, seconds: float | None = None):
    """What `answer` gives within `seconds` (WAIT_SECONDS); after that `late()`, which must not block, and `answer` is
    dropped."""
    task = asyncio.ensure_future(answer)
    done, _pending = await asyncio.wait({task}, timeout=WAIT_SECONDS if seconds is None else max(0.0, seconds))
    if done:
        return task.result()
    request.state.status_late = True
    _dropped.add(task)
    task.add_done_callback(_drop)
    task.cancel()
    return late()


# ---- the projection ----

def components(mode: str, ready: dict | None) -> dict[str, str]:
    """The parts behind /api/ready from its answer. Only ENTERPRISE_PG has them; a part the check did not reach is
    "unchecked"."""
    out = dict.fromkeys(COMPONENTS, "unchecked")
    if mode != dm.ENTERPRISE_PG or ready is None:
        return out
    if ready.get("ready"):
        from . import config

        out = dict.fromkeys(COMPONENTS, "ok")
        if config.load_files_raw().get("inventory_backend") != "native":
            out["inventory"] = "unchecked"      # the check never asks an external inventory
        return out
    passed, failed = _PASSED.get(ready.get("reason", ""), ((), ""))
    out.update(dict.fromkeys(passed, "ok"))
    if failed:
        out[failed] = "failed"
    return out


def ask_hub() -> dict | None:
    """What this host's Hub answers on /api/ready, for a reader that is not the Hub: {"ready"[, "reason"]}, or None
    when it does not say. The Hub does the checking: the reader opens no database."""
    from . import config, readiness
    from .apply import executor

    from .enterprise.store import errors

    try:
        port = config.load_files_raw().get("port") or config.DEFAULTS["port"]
        base = f"https://127.0.0.1:{int(port)}/api/"
        why = executor.https_local_refusal(base + "ready", timeout=ASK_SECONDS)
        reason = why.rsplit(" ", 1)[-1]
        known = reason in readiness.READY_ACTIONS or reason in dm.ACTIONS
        answer = {"ready": True} if not why else {"ready": False, "reason": reason} if known else None
        # the check has a connection of its own: a Hub whose others are all taken says so only elsewhere
        if answer is None or answer["ready"]:
            wait = BUSY_ASK_SECONDS if answer else ASK_SECONDS    # a Hub that passed its check is there: hear it out
            said = executor.https_local_refusal(base + "info", timeout=wait)
            word = said.rsplit(" ", 1)[-1]
            if word in errors.BUSY_REASONS:
                answer = {**(answer or {"ready": False, "reason": UNANSWERED}), "busy": True}
            elif answer and (" answered 503" in said or " does not answer (" in said):    # the check passed, the Hub did not
                known = word in readiness.READY_ACTIONS or word in dm.ACTIONS
                answer = {"ready": False, "reason": word if known else UNANSWERED}
    except (OSError, ValueError, TypeError):
        return None
    return answer


def _mine(state: dm.ModeState, last: dict | None) -> dict | None:
    """The checkpoint when the record that holds now wrote it, else None."""
    held = (state.record.generation if state.record else 0, _digest(state.record))
    return last if last is not None and (last["generation"], last["cutover"]) == held else None


def is_running(record: Path | None = None) -> bool:
    """True while a process of this host is carrying a move on."""
    return _alive(record)


def _as_of_now(state: dm.ModeState, reason: str, action: str, ident: str, last: dict | None,
               record: Path | None) -> tuple[str, str, str]:
    """(reason, action, action id) with the run's own say over them: while a move runs, what it does to the Hub is told
    as the move (wait, no command); once it has stopped without ending, the command that ends it."""
    if (reason in _PASSING and state.mode != dm.RECOVERY_REQUIRED and _alive(record)
            and (state.mode == dm.MIGRATING or (last is not None and last["phase"] not in _ENDED))):
        return "migrating", dm.ACTIONS["migrating"], "migrating"
    stopped = _stopped(state, reason, last, record)
    return (STOPPED, ACTIONS[stopped], stopped) if stopped else (reason, action, ident)


def stopped_action_id(reason: str) -> str:
    """The action id of a move that has stopped although the refusal says it is under way, else empty."""
    if reason != "migrating":
        return ""
    state = told()
    return _stopped(state, reason, _mine(state, load()[1]), None) or ""


def stopped_move(reason: str) -> tuple[str, str] | None:
    """(sentence, action) for a refusal that says the database is being moved although the move has stopped, else
    None: the refusal's own words then stand."""
    ident = stopped_action_id(reason)
    return (REASONS[STOPPED], ACTIONS[ident]) if ident else None


def refusal_fields(exc: dm.DatastoreRefused) -> dict[str, str]:
    """dm.refusal_fields for the command line and its status rows: a move that has stopped is told with the command
    that ends it, as on the web pages. The reason code stays."""
    fields = dm.refusal_fields(exc)
    said = stopped_move(exc.reason)
    if said:
        fields["message"], fields["action"] = said
    return fields


def _live(state: dm.ModeState, ready: Callable[[], dict | None] | None) -> tuple[str, str, str, dict | None]:
    """(reason, action, action id, the readiness answer): the record's, and in ENTERPRISE_PG the Hub's over it."""
    from . import readiness

    reason, action, ident, answer = state.reason, state.action, action_id(state), None
    if dm.unasked_hold(state.record):    # the words go with the id
        action = dm.ACTIONS[ident]
    if ready is not None and state.ok and state.mode == dm.ENTERPRISE_PG:
        answer = ready()
        if answer is None:
            answer = {"ready": False, "reason": UNANSWERED}
        code = answer.get("reason", "")
        if not answer.get("ready"):
            told = {**dm.ACTIONS, **readiness.READY_ACTIONS, **ACTIONS}
            if code in told:
                ident = readiness.unreachable_id() if code == "database_unreachable" else code
                reason, action = code, told[ident]
    return reason, action, ident, answer


def _unit(reason: str) -> dict[str, str]:
    """The field that fills `{unit}` in the text of an action that names one."""
    return {"unit": hostlayout.INVENTORY_UNIT} if reason == "inventory_unavailable" else {}


def withheld(ready: Callable[[], dict | None] | None = None) -> dict:
    """What a caller gets whose rights to the Checks are not there or cannot be read: what /api/ready tells anyone,
    and nothing more."""
    state = told()
    reason, action, ident, _answer = _live(state, ready)
    reason, action, ident = _as_of_now(state, reason, action, ident, _mine(state, load()[1]), None)
    return {"format": FORMAT, "available": False, "mode": state.mode, "reason": reason, "action": action,
            "action_id": ident, **_unit(reason), **({"busy": True} if _busy.get() else {})}


def blocked(ready: Callable[[], dict | None]) -> dict | None:
    """The public answer when no sign-in can be read now, so that no caller waits for one; None when one can."""
    out = withheld(ready)
    return out if not told().ok or out["reason"] in _BLOCKING else None


def unanswered() -> dict:
    """The public answer of a web unit whose Hub did not answer."""
    state = told()
    reason, action, ident = _as_of_now(state, UNANSWERED, ACTIONS[UNANSWERED], UNANSWERED,
                                       _mine(state, load()[1]), None)
    return {"format": FORMAT, "available": False, "mode": state.mode, "reason": reason, "action": action,
            "action_id": ident}


def _stopped(state: dm.ModeState, reason: str, last: dict | None, record: Path | None) -> str:
    """The action id of a run that ended without finishing or abandoning; "" when there is none."""
    if reason not in _STOPPABLE or state.mode == dm.RECOVERY_REQUIRED:
        return ""
    phase = last["phase"] if last else ""
    if phase in _ENDED and not os.path.lexists(path(record).with_name(_RUN_FILE)):
        return ""
    if _alive(record):
        return ""
    if phase in ("abandoning", "abandoned") or state.mode in dm.FILE_MODES:
        return f"{STOPPED}.abandon"
    return f"{STOPPED}.resume" if state.mode == dm.ENTERPRISE_PG else STOPPED


def _age(observed: str) -> int:
    return max(0, int(time.time()) - calendar.timegm(time.strptime(observed, "%Y-%m-%dT%H:%M:%SZ")))


def view(*, ready: Callable[[], dict | None] | None = None, last_backup: Callable[[], str | None] | None = None,
         record: Path | None = None) -> dict:
    """The status every interface shows. `ready` answers as /api/ready does and is asked only in ENTERPRISE_PG;
    `last_backup` gives the time of the newest backup where the caller may read it, else the conversion's is used."""
    from . import readiness

    state = told(record)
    mode = state.mode
    generation = state.record.generation if state.record else 0
    status, last = load(record)
    reason, action, ident, answer = _live(state, ready)
    mine = _mine(state, last) is not None
    progress, run = "none", {}
    if status == "unavailable" or (last is not None and not mine):
        progress = "unavailable"
    elif last is not None and last["phase"] and not (mode in dm.FILE_MODES and last["phase"] == "finished"):
        progress = "available"
        run = {key: last[key] for key in ("run", "phase", "done", "total", "observed")}
        run["observed_age_s"] = _age(last["observed"])
    reason, action, ident = _as_of_now(state, reason, action, ident, _mine(state, last), record)
    backup_at = last["backup_at"] if last is not None else None
    if last_backup is not None and state.ok and (answer is None or answer.get("ready")):    # not of an unready Hub
        try:
            live = last_backup()        # ISO 8601 with its offset
            backup_at = int(datetime.fromisoformat(live).timestamp()) if live else backup_at
        except Exception as e:  # noqa: BLE001 - an event store away: the conversion's time still stands
            log.warning("the last backup's time could not be read: %s", type(e).__name__)
    return {"format": FORMAT, "available": True, "mode": mode, "generation": generation, "reason": reason,
            "message": {**dm.REASONS, **readiness.READY_REASONS, **REASONS}.get(reason, ""), "action": action,
            "action_id": ident, "progress": progress, **run,
            "backup_age_s": None if backup_at is None else max(0, int(time.time()) - backup_at),
            "components": components(mode, answer), **_unit(reason),
            **({"busy": True} if answer and answer.get("busy") else {})}


def detail_lines(data: dict) -> list[str]:
    """What `datastore show` and `status` add to the mode and the reason."""
    out = []
    if data["progress"] == "unavailable":
        out.append("conversion: status unavailable")
    elif data["progress"] == "available":
        count = f", {data['done']} of {data['total']}" if data["total"] else ""
        out.append(f"conversion: {data['phase']}{count}, seen {data['observed']}")
    if data["backup_age_s"] is not None:
        out.append(f"last backup: {data['backup_age_s'] // 3600} hours ago")
    from . import readiness
    asked = data["mode"] == dm.ENTERPRISE_PG and data["reason"] in readiness.READY_ACTIONS
    if data.get("busy") and data["reason"] in ("", UNANSWERED):    # it answered: busy is not silent, nor all well
        from .station.page import catalogue_text

        out += [f"busy: {catalogue_text('ent_db_busy', 'Enterprise database is busy. Try again.')}",
                f"fix: {catalogue_text('datastore_app_action_busy', 'try again in a moment')}"]
    elif asked or data["reason"] in readiness.READY_REASONS or data["reason"] in REASONS:    # over the record's own
        out += [f"not ready: {data['reason']}: {data['message']}", f"fix: {data['action']}"]
    if set(data["components"].values()) != {"unchecked"}:
        waiting = {"listener": "waiting"} if data["reason"] == "listener_pending" else {}
        out.append("readiness: " + ", ".join(f"{name} {state}" for name, state in {**data["components"], **waiting}.items()))
    return out
