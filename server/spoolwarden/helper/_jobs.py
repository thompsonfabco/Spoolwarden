"""Systemd job runner and lock management for `helper.server`."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time

try:
    import fcntl
except ImportError:  # Windows dev PCs: tests only
    fcntl = None

from spoolwarden import config, demo, moved_store, progress, setup_code

from ..envnames import env_for_old, new_name
from .protocol import Refused
from .tx import _incomplete

log = logging.getLogger(__name__)

JOB_PREFIX = "filament-kit-setup-job@"
UPDATE_UNIT = "filament-kit-update.service"
ACTIVE = ("activating", "active", "deactivating", "reloading")
JOBS = {
    "apply": ("modules", "apply", "--no-pair"),
    "update": ("update", "--yes"),
    "rollback": ("update", "--rollback", "--yes"),
    "check": ("update", "--check"),
    "station_pair": ("station", "pair", "--local"),
    "library_update": ("library", "update"),
    "library_rollback": ("library", "rollback", "--yes"),
    "remote_issue": ("remote", "issue", "--yes"),
    "backup": ("backup", "create"),
    "inventory_import_url": ("inventory", "import", "--pending", "--yes"),
    # The same flags as the URL import in the other order, so that `job_name_of` tells the two jobs apart.
    "inventory_import_file": ("inventory", "import", "--yes", "--pending"),
    "klipper_compat": ("klipper-compat", "--pending", "--yes"),
    "inventory_old_data_remove": ("inventory", "old-data", "remove", "--yes"),
    "restore": ("restore", "--uploaded", "--yes"),
    "restore_host_files": ("restore", "--uploaded", "--yes", "--with-host-files"),
    "local_intake_plan": ("local-intake", "plan"),
    "local_intake_install": ("local-intake", "install", "--yes", "--planned"),
    "local_intake_remove": ("local-intake", "remove", "--yes"),
    "local_intake_share": ("local-intake", "share-corrections"),
    "corrections_send": ("label-reader", "corrections", "send", "--pending"),
    "reader_setup": ("reader", "setup", "--pending"),
    "port_change": ("port", "--yes"),
    "report": ("report",),
}
WRAPPER = "/usr/local/bin/spoolwarden"
FINISHED = "==> finished (exit"
JOURNAL_MAX = 64 * 1024
JOURNAL_LINES = 200
APPLYING = "the last change is still being applied; wait until it has finished"
BUSY = {
    "apply": APPLYING,
    "update": "an update is running; wait until it has finished",
    "rollback": "a rollback is running; wait until it has finished",
    "check": "the check for updates is running; try again in a moment",
    "station_pair": "the Weigh Station is being paired; wait until it has finished",
    "library_update": "the Filament Catalog is being updated; wait until it has finished",
    "library_rollback": "the Filament Catalog is going back; wait until it has finished",
    "remote_issue": "the certificate is being issued; wait until it has finished",
    "backup": "a backup is being written; wait until it has finished",
    "inventory_import_url": "an inventory import is running; wait until it has finished",
    "inventory_import_file": "an inventory import is running; wait until it has finished",
    "klipper_compat": "the Klipper compatibility listener is being changed; wait until it has finished",
    "inventory_old_data_remove": "old inventory data is being removed; wait until it has finished",
    "restore": "a restore is running; wait until it has finished",
    "restore_host_files": "a restore is running; wait until it has finished",
    "local_intake_plan": "the reader's release is being checked; try again in a moment",
    "local_intake_install": "the local label reader is being installed; wait until it has finished",
    "local_intake_remove": "the local label reader is being removed; wait until it has finished",
    "local_intake_share": "the Label Reader is being set for sharing corrections; wait until it has finished",
    "corrections_send": "the corrections are being sent; wait until it has finished",
    "reader_setup": "a Tag Reader is being set up; wait until it has finished",
    "port_change": "the Hub's port is being changed; wait until it has finished",
    "report": "a Hub report is being collected; wait until it has finished",
}
LOG_READ = 2 * JOURNAL_MAX      # how much of a job's log, from its end, is read and redacted for Service logs
KEEP_SECONDS = 1.5              # the longest time a new job waits while the log before it is put aside
HEADER_WORDS = ("spoolwarden", "filament-kit")


def run_dir() -> Path:
    return Path(env_for_old("FK_SETUP_RUN", "/run/filament-kit-setup"))


def job_log() -> Path:
    return run_dir() / "job.log"


def job_unit(name: str) -> str:
    return f"{JOB_PREFIX}{name}.service"


def job_of_unit(unit) -> str | None:
    """The job whose unit this is; None for any other unit or value."""
    return next((n for n in JOBS if unit == job_unit(n)), None)


def kept_log(name: str) -> Path:
    """What the job `name` logged before another job took its log's place: redacted, root only, gone with the next start of the Hub's computer."""
    return run_dir() / f"kept-{name}.log"


def whole_lines(text: str, most: int = JOURNAL_MAX) -> str:
    """The end of `text`, which is redacted already: at most `most` bytes, from the start of a line. One line longer than that
    is cut between two characters."""
    data = text.encode("utf-8")
    if len(data) <= most:
        return text
    tail = data[-most:]
    return (tail.partition(b"\n")[2] or tail).decode("utf-8", "ignore")


def redacted_log(known: list[str] | None = None) -> tuple[str | None, str, bool]:
    """(the job, its text, whether its start was left out) of the log that is there now, redacted as the page's job strip shows
    it (setup_console/jobs.py), without the line that names its run and without a last line that is still being written.
    Of a long log only the last LOG_READ bytes are read. The patterns need the start of what they hide, so what could belong
    to a secret whose start was cut off goes too. `known`: the values of `redact.known_values`, when the caller has them."""
    from spoolwarden import redact
    try:
        with open(job_log(), "rb") as fh:
            first = fh.readline(LOG_READ)
            start = max(0, os.fstat(fh.fileno()).st_size - LOG_READ)
            fh.seek(start)
            data = fh.read(LOG_READ)
    except OSError:
        return None, "", False
    if not first.endswith(b"\n"):
        return None, "", False
    text = data[:data.rfind(b"\n") + 1].decode("utf-8", "replace")
    if start:
        # The cut line goes before the redaction. After it go the lines that a secret which began there can still fill: one at
        # least, and no more once half of what was read is gone, so that the end of a log with very long lines stays.
        cut_line, _, text = text.partition("\n")
        text, at = redact.text(text, known), 0
        for _ in range(redact.SPAN):
            at = text.find("\n", at) + 1 or len(text)
            if len(cut_line) + at >= LOG_READ // 2:
                break
        text = text[at:]
    else:
        text = redact.text(re.sub(r"\A([^\n]*\n)==> run [0-9a-f]{32}\r?\n", r"\1", text), known)
    return job_name_of(first.decode("utf-8", "replace")), text, start > 0


class _TookTooLong(BaseException):
    """The time of `_at_most` is over. Not an Exception, so that no handler in between takes it for a failure of its own."""


@contextmanager
def _at_most(seconds: float):
    """Stop the work inside after `seconds`, also within one regular expression, which looks for signals while it runs. Only
    the main thread can be stopped like this; a job's runner runs there."""
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(*_):
        raise _TookTooLong
    begun = time.monotonic()
    before = signal.signal(signal.SIGALRM, stop)
    left, every = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before or signal.SIG_DFL)
        if left:        # somebody else's timer goes on
            signal.setitimer(signal.ITIMER_REAL, max(left - (time.monotonic() - begun), 0.001), every)


def _known_values(seconds: float) -> list[str]:
    """`redact.known_values`, or _TookTooLong after `seconds`. It takes the locks of the registry and of the settings, and a
    stop in the middle could leave one of them taken. So it runs in a thread of its own, which ends by itself."""
    from spoolwarden import redact
    found: list[list[str]] = []
    reader = threading.Thread(target=lambda: found.append(redact.known_values()), name="known-values", daemon=True)
    reader.start()
    reader.join(seconds)
    if not found:
        raise _TookTooLong
    return found[0]


def _keep_log() -> None:
    """Put the log that is there aside under its job's name. A job never fails over it, and waits KEEP_SECONDS at most for
    what can take long: the known values and the redaction."""
    ends = time.monotonic() + KEEP_SECONDS
    try:
        known = _known_values(KEEP_SECONDS)
        with _at_most(max(ends - time.monotonic(), 0.001)):       # nothing in here takes a lock
            name, text, _ = redacted_log(known)
        if name:
            setup_code._write(kept_log(name), whole_lines(text).encode("utf-8"), 0o600, None)
    except (Exception, _TookTooLong) as e:  # noqa: BLE001 - the new job matters more than the old log
        log.warning("setup: the log of the job before was not kept (%s)", type(e).__name__)


def header(name: str) -> str:
    return f"==> {HEADER_WORDS[0]} " + " ".join(JOBS[name])


def run_line(run: str) -> str:
    """The second line of a job's log: which run wrote it. The page's job routes take it out and hand it over as `run`."""
    return f"==> run {run}\n"


def job_name_of(first_line: str) -> str | None:
    line = first_line.strip()
    return next((n for n in JOBS if any(line == f"==> {w} " + " ".join(JOBS[n]) for w in HEADER_WORDS)), None)


def _no_systemd() -> bool:
    return (env_for_old("FK_NO_SYSTEMD") or os.environ.get("FK_NO_SYSTEMD")) == "1"


class CannotTell(subprocess.SubprocessError):
    """systemctl gave no answer (it can fail during a daemon-reload)."""


def _asked(*args: str) -> str:
    r = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=30, check=False)
    if r.returncode != 0:
        raise CannotTell(f"systemctl {args[0]} exited {r.returncode}")
    return r.stdout


def _running_jobs() -> list[str]:
    names: list[str] = []
    pattern = JOB_PREFIX + "*"
    units = _asked("list-units", "--all", "--plain", "--no-legend", pattern)
    queued = _asked("list-jobs", "--plain", "--no-legend", pattern)
    for line in units.splitlines():
        f = line.split()
        if len(f) >= 3 and f[0].startswith(JOB_PREFIX) and f[2] in ACTIVE:
            names.append(f[0][len(JOB_PREFIX):].removesuffix(".service"))
    for line in queued.splitlines():
        unit = next((w for w in line.split() if w.startswith(JOB_PREFIX)), None)
        if unit:
            names.append(unit[len(JOB_PREFIX):].removesuffix(".service"))
    return names


def _other_units() -> list[str]:
    if _asked("show", "--property=ActiveState", "--value", UPDATE_UNIT).strip() in ACTIVE:
        return [UPDATE_UNIT]
    return []


def _applying() -> bool:
    if _no_systemd():
        return False
    return bool(_running_jobs()) or bool(_other_units())


def _busy_text() -> str:
    if not _no_systemd():
        try:
            names = _running_jobs()
            if names:
                return BUSY.get(names[0], APPLYING)
            if UPDATE_UNIT in _other_units():
                return BUSY["update"]
        except CannotTell:
            pass
    try:
        with open(job_log(), encoding="utf-8", errors="replace") as fh:
            return BUSY.get(job_name_of(fh.readline()), APPLYING)
    except OSError:
        return APPLYING


@contextmanager
def _job_lock():
    if _no_systemd():
        yield
        return
    fd = os.open(config.paths().etc / "job.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _not_applying() -> None:
    try:
        busy = _applying()
    except CannotTell:
        log.warning("setup helper: systemctl gave no answer on what is running")
        raise Refused(503, "The Hub can't tell whether a job is running just now. Try again in a moment.") from None
    if busy:
        raise Refused(409, _busy_text())


def _not_applying_but(name: str) -> bool:
    """`_not_applying`, except that the job `name` itself running is no reason to refuse (it picks up what is queued).
    Whether it runs, or waits to start."""
    if _no_systemd():
        return False
    try:
        jobs = _running_jobs()
        busy = [n for n in jobs if n != name] or _other_units()
    except CannotTell:
        raise Refused(503, "The Hub can't tell whether a job is running just now. Try again in a moment.") from None
    if busy:
        raise Refused(409, _busy_text())
    return name in jobs


KICK_AFTER_S = 8        # seconds until the second start of a queue-draining job


def _kick_later(name: str, queue: Path) -> None:
    """Start the job `name` once more in a few seconds, held by systemd (it outlives this process), but only if the file
    `queue` (or its `.work` batch, which a job that failed or was killed leaves) is still there then. A job that was already
    ending when it was started a moment ago would otherwise leave a change queued after its last read; when the first run
    applied the queue, nothing starts and the unit ends with exit 0
    (`--collect` frees the unit; each kick has its own name, because a timer that has run can stay loaded a moment and
    refuse the same name again: seen with a real systemd-run, kicks 3 s apart)."""
    if _no_systemd():
        return
    script = 'if [ -e "$1" -o -e "$1.work" ]; then exec systemctl start --no-block "$2"; fi'
    if moved_store.in_database("I18"):     # the queue is a table: the job is started and finds it empty or not
        script = 'exec systemctl start --no-block "$2"'
    try:
        unit = f"spoolwarden-follow-kick-{secrets.token_hex(16)}"
        r = subprocess.run(["systemd-run", "--collect", f"--on-active={KICK_AFTER_S}s", f"--unit={unit}", "/bin/sh",
                            "-c", script, "sh", str(queue), job_unit(name)],
                           capture_output=True, text=True, timeout=60, check=False)
        if r.returncode != 0:
            log.warning("setup helper: the second start of %s was refused: %s", name, r.stderr.strip()[:200])
    except (subprocess.TimeoutExpired, OSError):
        log.warning("setup helper: could not schedule a second start of %s", name)


_STARTED: list[dict] = []       # the job the request in hand started, for its reply: {"name"[, "run"]} (the last one of several)


def _named_run_path() -> Path:
    return config.paths().etc / "job_run"


def _name_run(name: str) -> dict:
    """Choose the id of the run about to start and leave it for the job runner, so the page can tell this run's log from the
    one that is there until the runner opens its own. Without an id on disk the job still starts, and its reply names no run.
    A port change is named by its own job id."""
    if name == "port_change":
        return {"name": name}
    run = secrets.token_hex(16)
    try:
        setup_code._write(_named_run_path(), f"{name} {run}\n".encode("ascii"), 0o600, None)
    except OSError as e:
        log.warning("setup helper: the run of %s could not be named (%s)", name, type(e).__name__)
        return {"name": name}
    return {"name": name, "run": run}


def _take_run(name: str) -> str:
    """The id `_name_run` left for this job, used once; a new one when the job was started by something else."""
    path = _named_run_path()
    try:
        found = re.fullmatch(r"([a-z_]+) ([0-9a-f]{32})\n", path.read_text(encoding="ascii"))
        if found and found.group(1) == name:
            path.unlink(missing_ok=True)
            return found.group(2)
    except (OSError, UnicodeDecodeError):
        pass
    return secrets.token_hex(16)


SAVED_NOT_APPLIED = "saved_not_applied"   # the error code of a change that was saved but whose job did not start


def _start_job(name: str, why: str = "", checked: bool = False, running: bool = False) -> None:
    """Start the job's unit. `running`: the job was seen running or starting, so systemd starts no new run. The id on disk
    then belongs to the run before, whose runner may not have read it yet: it stays, and the reply names no run."""
    if name not in JOBS:
        raise Refused(400, "no such job")
    if _no_systemd():
        return
    if not checked:
        _not_applying()
    unit = job_unit(name)
    started = None if running else _name_run(name)
    try:
        r = subprocess.run(["systemctl", "start", "--no-block", unit], capture_output=True, text=True,
                           timeout=60, check=False)
        failed, err = r.returncode != 0, r.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as e:
        failed, err = True, type(e).__name__
    if failed:
        log.error("setup helper: cannot start %s: %s", unit, err)
        text = why or f"the job did not start; at the Hub: sudo spoolwarden {' '.join(JOBS[name])}"
        _incomplete(f"{name}: {text}")
        raise Refused(500, text, code=SAVED_NOT_APPLIED)   # the change is kept; only the job did not start
    if started:
        _STARTED[:] = [started]


def _start_apply(checked: bool = False) -> None:
    _start_job("apply", "saved, but the apply did not start; run at the Hub: sudo spoolwarden features apply", checked)


def _sweep_stale_reader_pending() -> None:
    from spoolwarden import reader_flash
    etc = reader_flash.pending_path().parent
    if not (reader_flash.pending_path().exists() or (etc / reader_flash.OLD_PENDING).exists()
            or any(etc.glob(reader_flash.pending_path().stem + ".*"))):
        return
    with _job_lock():
        if not _no_systemd():
            try:
                if "reader_setup" in _running_jobs():
                    return
            except CannotTell:
                return
        try:
            reader_flash.drop_pending()
        except OSError:
            pass


def _exec_job_cmd(name: str, cmd: list[str], fh) -> int:
    old = None
    try:
        old = signal.signal(signal.SIGTERM, lambda *a: None)
    except ValueError:
        pass
    try:
        job_env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        if name in ("backup", "restore", "update", "rollback"):
            job_env["FILAMENT_KIT_ACTOR"] = "page"      # the old name: an older program run as the job reads it
            job_env[new_name("FILAMENT_KIT_ACTOR")] = "page"
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, check=False, env=job_env)
        return r.returncode
    except OSError as e:
        fh.write(f"error: {e}\n")
        return 1
    finally:
        if old is not None:
            signal.signal(signal.SIGTERM, old)
        if name == "reader_setup":
            from spoolwarden import reader_flash
            try:
                reader_flash.drop_pending()
            except OSError:
                pass


async def _setup_available(port: int, context: ssl.SSLContext, pin: bytes) -> bool:
    """Probe only the loopback setup shell, without inheriting environment proxies or credentials."""
    import httpx

    async with httpx.AsyncClient(verify=context, trust_env=False, follow_redirects=False, timeout=2.0) as client:
        async with client.stream("GET", f"https://127.0.0.1:{port}/setup",
                                 headers={"Accept-Encoding": "identity"}) as response:
            stream = response.extensions.get("network_stream")
            tls = stream.get_extra_info("ssl_object") if stream is not None else None
            leaf = tls.getpeercert(binary_form=True) if tls is not None else None
            if not leaf or not secrets.compare_digest(hashlib.sha256(leaf).digest(), pin):
                return False
            if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0].lower() != "text/html":
                return False
            # The setup stylesheet is in the head, before the large inline sprite.
            head = bytearray()
            async for part in response.aiter_raw(chunk_size=4096):
                head.extend(part)
                if b"/setup/setup.css" in head:
                    return True
                if len(head) >= 16384:
                    break
    return False


async def _wait_for_port(port: int, context: ssl.SSLContext, pin: bytes) -> bool:
    import httpx

    # Bound the entire wait, including a listener that keeps sending individual bytes.
    async with asyncio.timeout(15):
        for attempt in range(12):
            if attempt:
                await asyncio.sleep(0.5)
            try:
                async with asyncio.timeout(2):
                    if await _setup_available(port, context, pin):
                        return True
            except (httpx.HTTPError, OSError):
                continue
    return False


def _probe_mtls(cfg: dict) -> bool:
    """Match the Hub's effective network policy, including its outage fallback."""
    from spoolwarden import datastore_mode, modules

    if not datastore_mode.enterprise_auth_forced() and "enterprise" not in modules.enabled(cfg):
        return False

    from spoolwarden import enterprise
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    try:
        required = enterprise.policy.get_toggles().get("mtls_enabled")
    except (StoreUnavailable, datastore_mode.DatastoreRefused):
        from spoolwarden.enterprise.store import network_lkg

        required = network_lkg.fallback().get("mtls_enabled")
    if not isinstance(required, bool):
        raise ValueError("Unresolved client certificate policy")
    return required


def _port_ready(port: int) -> bool:
    """The job unit survives a Hub restart. Trust only the configured Hub leaf."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding

        etc = config.paths().etc
        pem = (etc / "cert.pem").read_bytes()
        leaf = x509.load_pem_x509_certificate(pem).public_bytes(Encoding.DER)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False  # the certificate names the Hub, not its loopback address
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        context.load_verify_locations(cadata=leaf)
        if _probe_mtls(config.load()):
            directory = etc / "enterprise"
            if not (directory / "mtls_ca.pem").is_file():
                return False
            key = directory / "mtls_client.key"
            try:
                key.lstat()
            except FileNotFoundError:
                keyfile = None  # A combined PEM is supported only without a separate key.
            else:
                keyfile = str(key)
            context.load_cert_chain(
                str(directory / "mtls_client.pem"), keyfile=keyfile, password=lambda: b""
            )
        return asyncio.run(_wait_for_port(port, context, hashlib.sha256(leaf).digest()))
    except Exception as exc:
        # Readiness is optional evidence. A failed probe must not hide the job's exit.
        log.warning("setup helper: port readiness unavailable (%s)", type(exc).__name__)
        return False


def run_job(name: str, cmd: list[str] | None = None) -> int:
    from .ops_system import _consume_pending_port, _port_job_id
    deadline = time.monotonic() + 90
    demo.stop()
    d = run_dir()
    d.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chmod(d, 0o750)
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    if root:
        shutil.chown(d, user="root", group=setup_code.GROUP)
    _keep_log()
    fd = os.open(job_log(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        if root:
            os.fchmod(fh.fileno(), 0o640)
            os.fchown(fh.fileno(), 0, setup_code._gid(setup_code.GROUP))
        port_job = None
        if cmd is None and name == "port_change":
            fh.write(header(name) + "\n")
            fh.flush()
            try:
                port_job = _port_job_id()
                port = _consume_pending_port()
                fh.write(f"==> port job {port_job} {port}\n")
                fh.flush()
            except (OSError, UnicodeDecodeError, ValueError) as e:
                fh.write(f"error: {e}\n\n{FINISHED} 1)\n")
                log.info("setup: job %s failed before start (%s)", name, e)
                return 1
            from spoolwarden import hubport, port_handoff

            # Leave the old socket free until the wrapper has completed any rollback.
            try:
                old_port = hubport.parse_port(config.load_bootstrap().get("port"))
            except (OSError, ValueError, TypeError):
                old_port = None
            if old_port == port or (old_port is not None and old_port < 1024 and old_port != 443):
                old_port = None
            cmd = [WRAPPER, "port", str(port), "--yes"]
        else:
            cmd = cmd or [WRAPPER, *JOBS[name]]
            # One write, so a reader never finds the first line of this run without its id. A port change names its own run.
            fh.write(header(name) + "\n" + ("" if name == "port_change" else run_line(_take_run(name))))
            fh.flush()
        # the unit's limit ends a job that stands still, not one that is long; the log's time says it still works
        with progress.while_working(lambda: os.utime(fh.name)):
            code = _exec_job_cmd(name, cmd, fh)
        if port_job is not None and code == 0:
            with port_handoff.supervise(old_port, port, port_job, deadline) as publish:
                ready = _port_ready(port)
                if ready:
                    fh.write(f"\n==> port ready {port_job} {port}")
                else:
                    fh.write("\nThe new Hub address could not be verified.")
                fh.write(f"\n{FINISHED} {code})\n")
                fh.flush()
                publish(ready)
        else:
            fh.write(f"\n{FINISHED} {code})\n")
    log.info("setup: job %s finished (exit %s)", name, code)
    return code


def job_run(name: str) -> int:
    if name not in JOBS:
        print("not a job", file=sys.stderr)
        return 2
    return run_job(name)
