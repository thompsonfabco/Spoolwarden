"""The background jobs (helper.JOBS) as the page sees them.

    GET  job?from=N             the log with addresses and serials taken out, from character N of that redacted text, and
                                whether it finished
    POST job/log {code, from[, run]}   the same with its addresses and serials left in, from character N of that text; 409
                                `job_replaced` when the log is not that run's any more (`run` null: the log of a runner that
                                names none, so a log with an id is another one)
    POST job {code, name}       start a job (the root helper checks the code and the guards)
    GET  job/units              the job units whose log this caller may read in Service logs: those of the jobs they may start
    POST job/unit {code, unit, lines}  what there is to read about one of them, redacted (helper/ops_system.py, `_job_text`);
                                `journal_missing` when the system journal's part could not be read

A reply to a request that started a job has `job_run` {name, run}: the run the helper chose for it (setup_page guard). Until a
log with that `run` is there, the log on the Hub is an earlier job's, and the page says that it waits.

With the setup code the page shows addresses and serials (`redact.secrets` in place of `redact.text`), but no password, token, code or
private key: a person copies this log to ask for help. The redaction runs on whole lines of the whole log, and `from` indexes
its result. It must never run on a slice: its patterns need the start of what they hide, so a caller choosing where a slice
begins could read past them. A running job's unfinished last line waits until it has ended.

`run` names the run that wrote the log (the same program run twice gives two): the second line the job runner writes, which
is never part of the text or of an offset. A port change is named by its own job id. It is null for a log without one (an
older release's job runner), and a page must not join pieces of logs whose `run` differs.

The server restarts during apply, update and rollback; the log lives in /run, so the page comes back and reads on.
`version` tells it when the server it reloaded under is another release.

A counted job (steps.py) writes `==> step K of N <sentence>` when each step starts. `step` is {index, count, text} of the
newest complete one and `progress` is (K - 1) / N while step K runs (0 to 1, never full while work remains), so the page
can draw a determinate bar (the design N13); both are null when the job writes no step lines, which the page shows as
an indeterminate bar. A job that finished with exit 0 after writing step lines reports 1; a failed one keeps its
fraction. The sentence is redacted like the log.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time

import anyio

from .. import __version__, helper, redact

MAX_LOG = 64 * 1024
STALE_AFTER = 65 * 60       # past the unit's TimeoutStartSec: a job with no last line is not running any more
GONE_AFTER = 15.0           # seconds a log may stand with no unit behind it (the unit writes it, then ends)
GONE_MEMO = 2.0
_FINISHED = re.compile(rb"^==> finished \(exit (-?[0-9]+)\)\s*$", re.M)
_RUN = re.compile(rb"\A([^\n]*\n)==> run ([0-9a-f]{32})\r?\n")     # the runner's first two lines: the job, then its run
_STEP = re.compile(rb"^==> step ([0-9]{1,6}) of ([0-9]{1,6})\b *([^\n]*)\n", re.M)
# `reader setup` flashed the reader but the named station unit did not start again (cli/reader_usb.py)
_STATION_DOWN = re.compile(rb"^==> station not started ([a-z0-9-]{1,64}\.service)\r?$", re.M)
_FLASHED = re.compile(rb"^==> reader flashed\r?$", re.M)    # flashed, the station runs, yet the job fails
_memo_lock = threading.Lock()
_memo: dict[bool, tuple] = {}  # by `whole`: (the bytes it was made from, the redacted text), since a page polls once a second
_gone_memo: tuple | None = None  # (when it was asked, the answer)


def stamp():
    """Changes when a job has written (see Cached)."""
    try:
        return helper.job_log().stat().st_mtime
    except OSError:
        return None


def _redacted(data: bytes, whole: bool = False) -> str:
    """The whole of `data`, whole lines only, redacted; `whole` leaves addresses and serials in."""
    with _memo_lock:
        kept = _memo.get(whole)
        if kept is not None and kept[0] == data:
            return kept[1]
        log = data.decode("utf-8", "replace")
        text = redact.secrets(log) if whole else redact.text(log)
        if kept is None or not (data and kept[0].startswith(data)):
            _memo[whole] = (data, text)
        return text


def _unit_gone(age: float) -> bool:
    """A job with no last line whose unit has gone (killed hard, out of memory): nothing more will come. The check runs
    only while a log looks unfinished. Where it can't be told, the answer is no, and STALE_AFTER decides. Asking takes
    four systemctl runs and several places ask per poll, so an answer stands for GONE_MEMO seconds."""
    global _gone_memo
    if helper._no_systemd() or age < GONE_AFTER:
        return False
    now = time.monotonic()
    if _gone_memo is not None and now - _gone_memo[0] < GONE_MEMO:
        return _gone_memo[1]
    try:
        gone = not helper._applying()
    except (OSError, subprocess.SubprocessError):
        gone = False
    _gone_memo = (now, gone)
    return gone


def _progress(data: bytes, done: bool, exit_code: int | None) -> tuple[float | None, dict | None]:
    """(the fraction, the step) of the newest complete step line in `data`; (None, None) when there is none (or it says
    0 steps). The fraction is (K - 1) / N, and 1 for a job that ended with exit 0. Only lines with 1 <= K <= N count, and
    only those with the N of the job's first step line (the design, components: N is fixed before the first line and never changes)."""
    found = [m for m in _STEP.finditer(data) if 1 <= int(m.group(1)) <= int(m.group(2))]
    if found:
        first_n = found[0].group(2)
        found = [m for m in found if m.group(2) == first_n]
    if not found:
        return None, None
    k, n = int(found[-1].group(1)), int(found[-1].group(2))
    text = redact.text(found[-1].group(3).decode("utf-8", "replace").strip())
    step = {"index": k, "count": n, "text": text}
    if done and exit_code == 0:
        return 1.0, step
    return round(min(max((k - 1) / n, 0.0), 1.0), 3), step


def view(start: int, *, with_text: bool = True, whole: bool = False) -> dict:
    empty = {"seen": False, "name": None, "run": None, "running": False, "exit": None, "lost": False, "text": "", "next": 0,
             "version": __version__, "redacted": not whole, "progress": None,
             "step": None}
    path = helper.job_log()
    try:
        data, age = path.read_bytes(), time.time() - path.stat().st_mtime
    except OSError:
        return empty
    # from the same read as the text, so an id never labels another run's bytes
    marked = _RUN.match(data)
    if marked:
        data = marked.group(1) + data[marked.end():]
    ends = list(_FINISHED.finditer(data))
    done = bool(ends)
    lost = not done and (age > STALE_AFTER or _unit_gone(age))
    exit_code = int(ends[-1].group(1)) if done else None
    out = {"seen": True, "name": helper.job_name_of(data.split(b"\n", 1)[0].decode("utf-8", "replace")),
           "run": marked.group(2).decode("ascii") if marked else None,
           "running": not done and not lost, "exit": exit_code, "lost": lost,
           "version": __version__, "redacted": not whole, "text": "", "next": 0,
           "progress": None, "step": None}
    if out["name"] == "port_change":
        # Only the runner's second line and matching terminal record count. Ignore command output.
        lines = data.replace(b"\r\n", b"\n")
        record = re.match(rb"^[^\n]*\n==> port job ([0-9a-f]{32}) ([0-9]{1,5})\n", lines)
        if record:
            job_id, port = record.groups()
            out["job_id"] = out["run"] = job_id.decode("ascii")
            verified = b"\n==> port ready " + job_id + b" " + port + b"\n==> finished (exit 0)\n"
            if exit_code == 0 and lines.endswith(verified):
                out["ready_port"] = int(port)
    if out["name"] == "reader_setup" and (down := _STATION_DOWN.search(data)):
        out["station_down"] = down.group(1).decode("ascii")
    if out["name"] == "reader_setup" and _FLASHED.search(data):
        out["flashed"] = True
    out["progress"], out["step"] = _progress(data, done, exit_code)
    if not with_text:
        return out
    # an unfinished last line stays back until it has its end; a job that has ended has no more coming
    complete = data if done or lost else data[:data.rfind(b"\n") + 1]
    text = _redacted(complete, whole)
    start = max(0, min(start, len(text)))
    chunk = text[start:start + MAX_LOG]
    return {**out, "text": chunk, "next": start + len(chunk)}


def _from(value) -> int:
    from ..setup_page import Refused
    try:
        return int(value)
    except (TypeError, ValueError):
        raise Refused(400, "from must be a number") from None


async def read(page, request, body):
    job_id = request.query_params.get("job_id")
    if job_id is not None:
        status = await anyio.to_thread.run_sync(lambda: view(0, with_text=False))
        if status.get("name") != "port_change" or status.get("job_id") != job_id:
            return {"seen": False}
        fields = ("name", "job_id", "running", "exit", "lost", "ready_port")
        return {key: status[key] for key in fields if key in status}
    return await anyio.to_thread.run_sync(view, _from(request.query_params.get("from", "0")))


_JOB_PERMISSIONS: dict[str, str] = {   # job name -> the Enterprise function key its role needs
    "backup": "system.backups",
    "restore": "system.backups",
    "restore_host_files": "system.backups",
    "update": "system.updates",
    "rollback": "system.updates",
    "report": "system.logs",
    "remote_issue": "system.logs",
    "station_pair": "devices.stations",
    "local_intake_install": "devices.paired",
    "library_update": "spools.inventory",
    "inventory_import_url": "system.features",
    "inventory_import_file": "system.features",
    "inventory_old_data_remove": "system.backups",
    "klipper_compat": "system.features",
}
# The request fields each inventory job takes besides `op`, `code` and `name` (INTERFACES-wave1.md, NI-5 helper jobs); the
# helper checks the values and refuses the ones it does not know.
_JOB_FIELDS: dict[str, tuple[str, ...]] = {
    "inventory_import_url": ("url", "confirm", "trust_cert", "import_anyway"),
    "inventory_import_file": ("confirm",),
    "klipper_compat": ("action", "printers", "write_printer_config"),
    "inventory_old_data_remove": ("confirm",),
}


def _startable(request) -> list[str]:
    """The jobs this caller may start. Without multi-user login the setup code decides, as it does for every log."""
    user = getattr(request.state, "enterprise_user", None)
    if user is None:
        return list(helper.JOBS)
    from ..enterprise import rbac
    held = rbac.effective_permissions(str(user.get("role") or ""))
    return [n for n in helper.JOBS if helper.may_start(n, str(user.get("role") or ""), lambda _role, fn, level: held.get(fn, rbac.NA) >= level)]


async def _step_up(request, name: str) -> dict | None:
    """The stronger sign-in that the policy asks for before this caller may read the log of the job `name`, if it asks for one."""
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "type", None) not in ("user", "service", "service_account"):
        return None
    from ..enterprise import policy
    from ..enterprise.auth import signin
    from ..helper._access_floors import job_starters
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    asked = None
    for need in job_starters(name):
        found = [signin.step_up_requirement(fn, level, principal, pol) for fn, level in need]
        asked = next((s for s in found if s is not None), None)
        if asked is None:
            return None
    return signin.step_up_body(asked)


def routes(page) -> list[tuple]:
    from ..setup_page import Refused

    async def units(request, body):
        names = await anyio.to_thread.run_sync(_startable, request)
        return {"units": [helper.job_unit(n) for n in names]}

    async def read_unit(request, body):
        name = helper._jobs.job_of_unit(body.get("unit"))
        if name is None:
            raise Refused(400, "unit must be a background job's")
        if name not in await anyio.to_thread.run_sync(_startable, request):
            # recorded as the refusal of the services' logs is (setup_page/app.py)
            user = request.state.enterprise_user
            who = user.get("username") or ""
            actor = {"type": "user", "id": who, "name": user.get("display_name") or who}
            await anyio.to_thread.run_sync(page._emit_auth_denied, request.scope["path"], request.method, actor)
            raise Refused(403, "insufficient permission")
        step_up = await _step_up(request, name)
        if step_up is not None:
            raise Refused(403, step_up.pop("error"), **step_up)
        r = await page._helper({"op": "journal", "code": body.get("code", ""), "unit": body["unit"], "lines": body.get("lines", 100)})
        page.audit(request, f"log of {r['unit']} read")
        return {"unit": r["unit"], "text": r["text"], "truncated": r["truncated"], "journal_missing": r["journal_missing"]}

    async def read_whole(request, body):
        start, run = _from(body.get("from", 0)), body.get("run")
        if run is not None and not isinstance(run, str):
            raise Refused(400, "run must be text")
        # an Enterprise user (multi-user login) gets the log redacted like GET job: the role check is not the code
        whole = getattr(request.state, "enterprise_user", None) is None
        out = await anyio.to_thread.run_sync(lambda: view(start, whole=whole))
        # another run's log, or one shorter than what was read: none of its text belongs to what the caller holds
        if ("run" in body and out["run"] != run) or out["next"] < start:
            raise Refused(409, "Another job has started since, so this log is no longer kept.", code="job_replaced")
        return out

    async def start(request, body):
        name = body.get("name")
        if not isinstance(name, str) or name not in helper.JOBS:
            raise Refused(400, "job must be one of: " + ", ".join(helper.JOBS))
        user = getattr(request.state, "enterprise_user", None)
        principal = getattr(request.state, "principal", None)
        if user is not None:
            from .. import enterprise
            from ..enterprise import policy, rbac

            if enterprise.auth_enabled():
                toggles = await anyio.to_thread.run_sync(policy.get_toggles)
                fn_key = _JOB_PERMISSIONS.get(name, "system.features")
                if toggles.get("multiuser_login"):
                    role = str(user.get("role") or "")
                    if not await anyio.to_thread.run_sync(rbac.allows, role, fn_key, rbac.RW):
                        raise Refused(403, "insufficient permission")
                if toggles.get("multiuser_login") and principal is not None and getattr(principal, "type", None) in (
                    "user", "service", "service_account"
                ):
                    from ..enterprise.auth import signin
                    pol = await anyio.to_thread.run_sync(policy.load_policy)
                    step_up = await anyio.to_thread.run_sync(signin.step_up_requirement, fn_key, rbac.RW, principal, pol)
                    if step_up is not None:
                        su_body = signin.step_up_body(step_up)
                        raise Refused(403, su_body.pop("error"), **su_body)
        req = {"op": "job", "code": body.get("code", ""), "name": name}
        if name == "restore":           # the typed word and the hash shown, checked by the helper
            req["confirm"] = body.get("confirm")
            req["sha256"] = body.get("sha256")
        for field in _JOB_FIELDS.get(name, ()):
            if field in body:
                req[field] = body[field]
        await page._helper(req)
        page.audit(request, f"job {name} started")
        return {"ok": True, "name": name}

    return [("/job", page.guard(lambda request, body: read(page, request, body)), "GET"),
            ("/job", page.guard(start, write="helper"), "POST"),
            ("/job/log", page.guard(read_whole, write=True), "POST"),
            ("/job/units", page.guard(units), "GET"),
            ("/job/unit", page.guard(read_unit, write="helper"), "POST")]
