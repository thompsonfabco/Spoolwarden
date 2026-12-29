"""The updater: module `updates` (off by default) and `spoolwarden update [--check|--rollback]` (spec R 2.5).

`update` finds the latest release, downloads and verifies it exactly as get.sh does (`release.fetch`: the
signature over SHA256SUMS, then the tarball's hash), keeps it in /opt/filament-kit/releases/<version>/, stops the
kit's services, runs the release's install.sh in upgrade mode (no questions; it ends with `modules apply`, which
starts them again) and keeps the version it replaced for `--rollback`. The module's timers are stopped too. If
install.sh fails, raises or the updater gets SIGTERM, the stopped units are started again; a failed install then
reinstalls the version that was running (from its kept copy) and the failed version is not retried by the timer
until a newer release appears (`update` by hand tries it again). Nothing is touched while a printer is
mapping or loading: the printers' mapping.lock files are held for the whole install. The timer
(filament-kit-update.timer, daily) runs `update --scheduled`, which does nothing unless the module is on and
`updates.schedule` (daily or weekly) says a check is due, and never reinstalls a version that was rolled back.

Hardware data feed: after the program check (up to date or updated), the latest release's
`bambu_hardware.xml` asset is verified the same way (the signature over SHA256SUMS, then the file's hash),
validated with `bridge.hardware.validate` and only then put in place of the override
/etc/filament-kit/bambu_hardware.xml (atomic replace while no printer is mapping or loading, else the next run
tries again; the feed's earlier file is kept as bambu_hardware.xml.previous). It is installed only when there is no
override or the override is the feed's own file (its sha256 is in state.json `hardware`): a hand-made or hand-edited
override is never replaced or moved. It is installed only when its root `version` is newer than both the kit's
bundled file and the feed's file in place, so an older feed never shadows a newer kit's own file; the feed's file is
moved aside to .previous once the kit's bundled file is as new. A file that fails any check is never installed and
the run returns 1.

Settings (config.json, all optional): "updates": {"schedule": "daily"|"weekly", "token_file": a root-only file
with a GitHub token for a private repo, "repo": "owner/name", "api": "https://api.github.com"}. The token can also
come from FK_GITHUB_TOKEN; it is never printed.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

try:
    import fcntl
except ImportError:  # Windows dev PCs: tests only
    fcntl = None

from . import __version__, config, datastore_mode, demo, envnames, event_sink, hostlayout, modules, output, release, steps
from .profiles import statexml
from . import rule_alerts, update_preflight
from .release import ReleaseError

SCHEDULES = {"daily": 20 * 3600, "weekly": 6.5 * 86400}   # seconds between automatic checks, by schedule name
STATE = "state.json"        # state.xml is read first; this one is written too, for one release, for a rollback
MODULE = "updates"                # the module name the automatic update is switched on under
QUESTIONS_SINCE = "0.9.0"  # the first release that shows the deductions waiting for the owner's answer
_NEW_TRIGGERS = ("usage.reported",)  # event kinds a rule can be set off by that no release before RULE_ALERT_SINCE has
RULE_ALERT_SINCE = "0.8.90"  # the first release that knows the rule action hub.send_alert
LOCK = ".lock"              # root-only file in releases/ that an install at work holds a shared lock on
LOCK_WAIT = 10.0            # seconds an update waits for that lock before it goes on without it
HW_ASSET = "bambu_hardware.xml"    # the Bambu hardware data file a release carries
NOTES_LIMIT = 32 * 1024         # characters of a release's notes kept for the setup console
BUSY_TEXT = "a printer is mapping or loading; try again when it is done"   # said when an update waits for a busy printer
SCHEMA_WHEEL_PREFIXES = ("filament_kit-", "spoolwarden-")        # release wheels that may carry the Enterprise schema.xml (the stub dist's, the program's)
SCHEMA_WHEEL_MEMBERS = ("filament_kit/enterprise/store/schema.xml",
                        "spoolwarden/enterprise/store/schema.xml")  # where that file sits inside such a wheel, old package name first
EXPORT_ACTION = ("`sudo spoolwarden datastore export-legacy <dir>` writes the data as files for a Hub without "
                 "PostgreSQL of this release or a later one, not of an older one.")    # the way out a mode refusal names
INSTALL_UNITS = (hostlayout.UPDATE_UNIT, *(hostlayout.setup_job_unit(job) for job in ("update", "rollback", "apply")))  # they run install.sh
# (release asset, module with BUNDLED/override_path/validate/file_version/MAX_BYTES, state.json key). The Bambu key
# stays "hardware" so existing installs keep recognising the file their feed installed.
HW_ASSETS = (("bambu_hardware.xml", "spoolwarden.bridge.hardware", "hardware"),
             ("klipper_hardware.xml", "spoolwarden.bridge.klipper.hardware", "hardware_klipper"))


class Busy(Exception):
    """A printer is mapping or loading."""


def settings(cfg: dict) -> dict:
    u = cfg.get("updates") if isinstance(cfg.get("updates"), dict) else {}
    s = {"schedule": u.get("schedule") or "daily", "token_file": u.get("token_file") or None,
         "repo": u.get("repo") or release.REPO, "api": u.get("api") or release.API}
    if s["schedule"] not in SCHEDULES:
        raise ReleaseError(f"updates.schedule must be one of {', '.join(SCHEDULES)}, not {s['schedule']!r}")
    return s


def on_nightly() -> bool:
    """The program in place is a nightly build from before nightlies were dropped (its NIGHTLY file): not a signed
    release, never a rollback target, and the next update replaces it with the latest signed release."""
    return version_text() != current_version()


def store() -> Path:
    return config.paths().opt / "releases"


def current_version() -> str:
    return __version__


def newest_published(cfg: dict, *, fetcher: release.Fetcher | None = None) -> str:
    """The number of the newest published release, asked of the release server: what a build from unstable takes where
    a published one takes its own. Raises ReleaseError."""
    return (fetcher or default_fetcher(cfg)).release(settings(cfg)["repo"])["version"]


# The newest published release when this build was made: a build from unstable judges by it until a check is stored.
LAST_PUBLISHED = "0.8.2"


def client_offer(hub: str) -> str:
    """The version a Weigh Station or a Slicer Sync PC is judged against: the Hub's own. A build from unstable publishes
    none, so there it is the newest published release the last check saw; LAST_PUBLISHED before any check."""
    if not release.VERSION_RE.fullmatch(hub) or not release.unpublished(hub):
        return hub
    seen = _read_state().get("latest")
    version = seen.get("version") if isinstance(seen, dict) else None
    return version if isinstance(version, str) and release.VERSION_RE.fullmatch(version) else LAST_PUBLISHED


def version_text() -> str:
    """The version to show: `current_version()`, or its -nightly.YYYYMMDD form on a nightly build (install.sh leaves the
    tarball's NIGHTLY file in resources/). Only for showing: the updater compares `current_version()`."""
    cur = current_version()
    try:
        text = (config.paths().opt / "resources" / "NIGHTLY").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return cur
    return text if re.fullmatch(re.escape(cur) + r"-nightly\.\d{8}", text) else cur


def _old_state(st: dict) -> bytes:
    """state.json as v0.6.2 wrote it: json.dumps(indent=2), no newline, ASCII-escaped."""
    return json.dumps(st, indent=2).encode("utf-8")


def _read_state() -> dict:
    # state.xml first; state.json when that is missing or cannot be read (noted, so the next write keeps it as
    # state.xml.unreadable); a state.json changed by an older release after this code wrote it wins once
    st = statexml.read(store() / STATE, mode=0o644, state_owned=False)
    return st if isinstance(st, dict) else {}


def _emit_updated(from_ver: str, to_ver: str, is_rollback: bool) -> None:
    event_sink.emit_stored("hub.updated", "hub", {"from": from_ver, "to": to_ver,
                                                "rollback": "true" if is_rollback else "false"})


def _write_state(**changes) -> None:
    st = _read_state()
    st.update(changes)
    # root's file in /opt, world-readable as it was; state.json too, in v0.6.2's shape, for one release: the release
    # `update --rollback` goes to reads only this form, and its update timer must see `held`, `failed`, `previous`,
    # `last_ok_at` and the `hardware` hashes kept here
    statexml.write(store() / STATE, st, 0o644, state_owned=False, old_format=_old_state)


def default_fetcher(cfg: dict) -> release.Fetcher:
    s = settings(cfg)
    return release.Fetcher(s["api"], release.read_token(s["token_file"]))


def _newer(a: str, b: str) -> bool:
    return release.parse_version(a) > release.parse_version(b)


def _kept(version: str) -> bool:
    try:
        release.verify_dir(store() / version, version)
        return True
    except (ReleaseError, OSError):
        return False


def _download(fetcher: release.Fetcher, repo: str, version: str) -> None:
    """Fetch and verify `version` into store/<version>/ (replacing a broken copy)."""
    tmp = store() / ".download"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        ver, _ = release.fetch(tmp, repo=repo, version=version, fetcher=fetcher)
        release.keep(ver, tmp, store())
    except OSError as e:
        raise ReleaseError(f"{version} could not be fetched to {store()} ({e.strerror or e}); nothing was changed") from e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _prune(keep: set[str]) -> None:
    for d in store().iterdir():
        if d.is_dir() and not d.name.startswith(".") and d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- printers

@contextmanager
def printers_idle():
    """Hold every printer's mapping.lock (LOCK_EX, not waiting) for the install: a mapping job holds it LOCK_EX
    and a load's write phase LOCK_SH, so either one makes this raise Busy, and neither can start meanwhile."""
    held = []
    try:
        root = config.paths().state / "printers"
        if fcntl is not None and root.is_dir():
            for lock in sorted(root.glob("*/mapping.lock")):
                fh = open(lock, "rb")   # a lock needs no write access: the root helper's filesystem is read-only
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    fh.close()
                    raise Busy(lock.parent.name) from None
                held.append(fh)
        yield
    finally:
        for fh in held:
            fh.close()


# ---------------------------------------------------------------- install

UNIT_DIR = "/etc/systemd/system"       # where the unit files live (the host layout)
PG_BY_SYSTEM_SINCE = (0, 8, 90)     # releases before this one install postgresql-16 whatever the system offers
OLD_PG_PACKAGE = "postgresql-16"    # the package they install
PROGRAM_CHECKED = "SPOOLWARDEN_PROGRAM_CHECKED"   # set for the installer the updater runs: it does not ask again


def _units(cfg: dict) -> tuple[list[str], list[str]]:
    """(services, timers and path units) of the modules that are on, and of those `apply` keeps for the database."""
    on = set(modules.enabled(cfg))
    if datastore_mode.postgres_bound():
        from .apply.plan import BOUND_MODULES

        on |= BOUND_MODULES
    units = [u for n, m in modules.MODULES.items() if n in on for u in m.units]
    return [u for u in units if u.endswith(".service")], [u for u in units if not u.endswith(".service")]


def _systemctl(run, verb: str, units: list[str]) -> None:
    if units and envnames.env_for_old("FK_NO_SYSTEMD") != "1":
        run(["systemctl", verb, *units])


class _InstallerCommand(list[str]):
    """A forwarding runner can pass this exact list to default_run once."""

    def __init__(self, script: Path, lock):
        self.argv = ("bash", str(script))
        super().__init__(self.argv)
        # A shallow copy must neither receive nor consume the original's handoff.
        self._pending = {id(self): lock}

    def take_lock(self):
        return self._pending.pop(id(self), None)


def default_run(cmd: list[str]) -> int:
    """Run `cmd`. While _install runs install.sh (a named root child) it gets the transition lock's
    descriptor and its variable; every other command gets neither (subprocess closes the descriptor). install.sh
    is also told that the packages and the space were checked (or, putting the old version back, must not be)."""
    checked = {}
    if isinstance(cmd, _InstallerCommand):
        checked = {PROGRAM_CHECKED: "1"}
        lock = cmd.take_lock()
        if lock is not None:
            if tuple(cmd) != cmd.argv:
                raise OSError("installer command changed before handoff")
            env, fds = lock.child_args()
            return subprocess.run(cmd.argv, stdin=subprocess.DEVNULL, check=False, env={**env, **checked},
                                  pass_fds=fds).returncode
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, check=False,
                          env={**os.environ, **checked} if checked else None).returncode


def _take_transition_lock():
    """The updater holds the transition lock while it installs: taken without waiting, refused while a
    database migration has the installation (DatastoreRefused). None on the Windows Hub (no transitions there)."""
    from . import datastore_mode
    if datastore_mode.windows():
        return None
    return datastore_mode.apply_transition_lock()


def _held_words(refusal: Exception) -> str:
    """Why the transition lock was not given: the database move's own words only while the database is being moved."""
    from . import datastore_mode
    if isinstance(refusal, datastore_mode.DatastoreRefused) and datastore_mode.read_mode().mode != datastore_mode.MIGRATING:
        return "another update, rollback or change of the Hub is running; try again when it has ended"
    return str(refusal)


@contextmanager
def _releasing(lock):
    """Let the transition lock go (again, when _install already has) however the block ends."""
    try:
        yield
    finally:
        if lock is not None:
            lock.release()


@contextmanager
def _sigterm_exits():
    """SIGTERM (systemctl stop, shutdown) and SIGHUP (an SSH session that lost its terminal) raise SystemExit, so
    the `finally` that starts the kit again runs."""
    def _exit(signum, frame):
        raise SystemExit(128 + signum)
    old = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)       # no SIGHUP on Windows
        if sig is None:
            continue
        try:
            old[sig] = signal.signal(sig, _exit)
        except ValueError:              # not the main thread
            pass
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def _start_at(run: Callable[[list[str]], int], job, sentence: str) -> Callable[[list[str]], int]:
    """`run`, with the job's next step announced before its first command: _install has verified the release and
    unpacked it by then, and stops the units with the first command."""
    def started(cmd: list[str]) -> int:
        if job.index < job.count:
            job.next(sentence)
        return run(cmd)
    return started


def _start_again(run, services: list[str], timers: list[str]) -> None:
    """Best effort: a failure here must not hide the install's own error."""
    for group in (services, timers):
        try:
            _systemctl(run, "start", group)
        except Exception as e:          # noqa: BLE001 - keep going, say what failed
            print(f"error: could not start {', '.join(group)}: {e}", file=sys.stderr)


@contextmanager
def _unpacked(version: str, refused: Callable[[], None] | None = None):
    """The kept release `version`, verified, unpacked and checked for its room and packages, before anything is held or
    stopped: the check downloads, and the printers and the inventory stay usable meanwhile. Gives the folder.
    `refused` is called when the release itself is refused."""
    event_sink.load_writer()        # before the files are swapped: the event of this install is written after it
    work = store() / ".work"
    try:
        try:
            tarball = release.verify_dir(store() / version, version)
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(mode=0o700, parents=True)
            with _sigterm_exits():
                root = release.extract(tarball, version, work)
                update_preflight.program_ready(root, work)
        except OSError as e:
            raise update_preflight.Unready(f"the release could not be unpacked in {work} ({e.strerror or e}); "
                                           "nothing was changed") from e
        except update_preflight.Unready:
            raise
        except ReleaseError:
            if refused:
                refused()
            raise
        yield root
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _install(cfg: dict, version: str, run: Callable[[list[str]], int], *, put_back: bool = False,
             lock=None, ready: Path | None = None, last_check: Callable[[], None] | None = None) -> bool:
    """Re-verify the kept release, unpack it, stop the module timers and services, run its install.sh (whose
    `modules apply` starts them again). Unless install.sh succeeded, whatever happened (a failure, an exception,
    SIGTERM), the stopped units are started again before this returns or raises. `lock`: the transition lock the
    caller already holds; this lets it go. `ready`: the folder `_unpacked` gave, so nothing is unpacked again.
    `last_check`: asked right before the units are stopped; it raises to refuse."""
    work = store() / ".work"
    if ready is None:
        event_sink.load_writer()    # before the files are swapped: the event of this install is written after it
        tarball = release.verify_dir(store() / version, version)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(mode=0o700, parents=True)
    ok = False
    services, timers = _units(cfg)
    stopped: tuple[list[str], list[str]] = ([], [])
    from . import datastore_mode
    try:
        lock = lock or _take_transition_lock()
    except (datastore_mode.DatastoreRefused, datastore_mode.RecordWriteError) as e:
        print(f"error: Spoolwarden {version} was not installed: {_held_words(e)}", file=sys.stderr)
        shutil.rmtree(work, ignore_errors=True)
        return False
    try:
        # again under the lock: a conversion may have ended meanwhile. Not when the old version is put back after a
        # failed install: the database may be stopped or half migrated, and the Hub would stay half installed
        problem = None if put_back else _mode_unfit_text(version)
        if problem:
            raise ReleaseError(problem)
        with _sigterm_exits():
            root = ready or release.extract(tarball, version, work)
            # not when the old version goes back: it must not depend on the package index
            if ready is None and not put_back:
                update_preflight.program_ready(root, work)
            if last_check:
                try:
                    last_check()
                except (SystemExit, KeyboardInterrupt) as e:
                    e.nothing_changed = True    # nothing is stopped yet, so the release is not noted as failed
                    raise
            print(f"stopping {', '.join(timers + services) or 'nothing'}; installing Spoolwarden {version}")
            stopped = (services, timers)
            _systemctl(run, "stop", timers)
            _systemctl(run, "stop", services)
            cmd = _InstallerCommand(root / "install.sh", lock)
            try:
                rc = run(cmd)
            except OSError as e:
                print(f"error: cannot run install.sh of {version}: {e}", file=sys.stderr)
                rc = -1
            finally:
                cmd.take_lock()  # Expire an unused handoff even if the runner retained the list.
            ok = rc == 0
            if not ok:
                print(f"error: install.sh of {version} failed (exit {rc})", file=sys.stderr)
            return ok
    finally:
        if not ok and (stopped[0] or stopped[1]):
            print("starting the kit's services again", file=sys.stderr)
            _start_again(run, *stopped)
        if lock is not None:
            lock.release()
        shutil.rmtree(work, ignore_errors=True)


def _shipped_units() -> set[str]:
    """The unit files of the version in place, as install.sh left them in resources/systemd."""
    try:
        return {p.name for p in (config.paths().opt / "resources" / "systemd").iterdir() if p.is_file()}
    except OSError:
        return set()


def _remove_units_left_behind(before: set[str], version: str, run: Callable[[list[str]], int]) -> None:
    """After going back to `version`: remove the unit files the version it replaced shipped and this one does not. The
    older version's own apply and uninstall do not know them, so nothing else ever would. Best effort: the version is
    in place by now and a file left here is unused, so a failure only warns.

    A template (`name@.service`) is only disabled and its file removed, never stopped: the setup page's rollback runs
    inside filament-kit-setup-job@rollback.service, and removing the file does not end an instance that is running."""
    after = _shipped_units()
    if envnames.env_for_old("FK_NO_SYSTEMD") == "1" or not after:     # no list: nothing says what `version` ships
        return
    removed = []
    for unit in sorted(u for u in before - after
                       if u.startswith(("filament-kit", "spoolwarden-"))):
        try:
            run(["systemctl", "disable", unit] if unit.endswith("@.service")
                else ["systemctl", "disable", "--now", unit])
            (Path(UNIT_DIR) / unit).unlink(missing_ok=True)
            removed.append(unit)
        except OSError as e:
            print(f"warning: could not remove {UNIT_DIR}/{unit}, which Spoolwarden {version} does not use: {e}",
                  file=sys.stderr)
    if removed:
        try:
            run(["systemctl", "daemon-reload"])
        except OSError as e:
            output.err(f"warning: systemctl daemon-reload: {e}")
        print(f"Removed {', '.join(removed)}: Spoolwarden {version} does not have them.")


def _close_hub() -> None:
    """Remove the Hub's any-address drop-in; the saved setting stays, so the next apply that knows it opens again."""
    from .apply.systemd_units import remove_hub_open_dropin
    path = Path(UNIT_DIR) / f"{hostlayout.HUB_UNIT}.d" / hostlayout.HUB_OPEN_DROPIN_NAME
    try:
        remove_hub_open_dropin(path)
    except OSError as e:
        raise ReleaseError(f"could not remove {path}, which would leave the Hub open to any address: {e}") from None


def _install_older(cfg: dict, version: str, run: Callable[[list[str]], int], *, put_back: bool = False,
                   lock=None, ready: Path | None = None, last_check: Callable[[], None] | None = None) -> bool:
    """`_install` going back to `version`, then the unit files only the version it replaced had are removed. The Hub
    is closed (`security.private_only`) once nothing can refuse any more: an older version does not know the drop-in and
    would leave it."""
    def closing() -> None:
        if last_check:
            last_check()
        _close_hub()

    before = _shipped_units()
    ok = _install(cfg, version, run, put_back=put_back, lock=lock, ready=ready, last_check=closing)
    if ok:
        _remove_units_left_behind(before, version, run)
    return ok


def cut_short() -> bool:
    """The install of the version in place never ended (the updater was stopped in it): `failed` is written before
    anything changes and cleared on success, and a failed install puts the earlier version back."""
    return _read_state().get("failed") == current_version()


@contextlib.contextmanager
def _marked_under_way():
    """Say that this process is installing or finishing a release for as long as the block runs: a shared lock on a
    root-only file in the kept releases' folder, which `under_way` can ask about and which a killed process or a reset
    drops. Root-only, so that no other account can take the lock and hold an update up."""
    fd = None
    if fcntl is not None:
        with contextlib.suppress(OSError):    # no folder yet: nothing has been installed that could be cut
            fd = os.open(store() / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
            _share_lock(fd)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def _share_lock(fd: int) -> None:
    """The shared lock on `fd`, waited for LOCK_WAIT seconds at most: the mark is not worth an update that never runs."""
    end = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= end:
                output.err(f"warning: another program holds {store() / LOCK}, so `status` cannot tell that this run "
                           "is at work; going on. To see which program: sudo lslocks")
                return
            time.sleep(0.1)


def _lock_listed(path: Path) -> bool:
    """True when the kernel lists a flock on `path`: how an account that may not open the file asks."""
    try:
        st = os.stat(path)
        locks = Path("/proc/locks").read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return False
    file_id = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    return any(f[1] == "FLOCK" and f[5] == file_id for f in map(str.split, locks.splitlines()) if len(f) > 5)


def _installer_runs() -> bool:
    """True while install.sh or a unit that runs it is at work (also an updater too old to take the lock above): an
    update that has not ended yet is then not a cut one."""
    from .cli import _no_systemd

    if _no_systemd():
        return False
    try:
        units = subprocess.run(["systemctl", "is-active", *INSTALL_UNITS], capture_output=True, text=True, timeout=15)
        if {"active", "activating"} & set(units.stdout.split()):    # a one-shot unit at work says activating
            return True
        return subprocess.run(["pgrep", "-f", r"(^|/)install\.sh"], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def under_way() -> bool:
    """True while an install or an update is running on this machine. A `status` that the run itself starts is told by
    the environment: in a container /proc/locks does not list the installer's lock (the program that took it has
    ended), and at that point of an update by command no unit runs and no command line may name install.sh."""
    # exported by install.sh over an installed Hub and set by `finish`; no service and no later command has it
    return os.environ.get("SPOOLWARDEN_UPDATE") == "1" or install_lock_held() or _installer_runs()


def install_lock_held() -> bool:
    """True while an install or an update holds its lock. Starts no program, so `status` may ask it freely."""
    if fcntl is not None:
        try:
            fd = os.open(store() / LOCK, os.O_RDONLY)
        except PermissionError:
            if _lock_listed(store() / LOCK):
                return True
        except OSError:
            pass
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            finally:
                os.close(fd)
    return False


@contextlib.contextmanager
def _never_asking():
    """For the block, the apply knows that a release is being put over an installed Hub and asks nothing: a database
    left older by a restore is not recorded as a cut update."""
    name = "SPOOLWARDEN_UPDATE"    # what install.sh exports over an installed Hub
    before = os.environ.get(name)
    os.environ[name] = "1"
    try:
        yield
    finally:
        if before is None:
            del os.environ[name]
        else:
            os.environ[name] = before


def finish(apply: Callable[[], int]) -> int:
    """`update` after an update that was cut once this program was in place, or with a database older than this
    program needs: `apply` (`modules apply`) migrates the database, sets up and starts the Hub. No release server is asked."""
    demo.stop()
    if not _require_root():
        return output.NEEDS_SUDO
    held = datastore_mode.restore_held_text()
    if held:
        print(f"error: {held}", file=sys.stderr)
        return 1
    output.out(f"The update to {current_version()} did not finish: finishing it now." if cut_short() else
               f"The database is older than Spoolwarden {current_version()} needs: updating it now.")
    with _marked_under_way(), _never_asking():
        rc = apply()
    if rc != 0:
        return rc
    if cut_short():
        _write_state(failed=None, last_ok_at=time.time())
    output.out_lines(output.status_row("done", f"Installed {current_version()}. The Hub is back."))
    return 0


def _require_root() -> bool:
    if envnames.env_for_old("FK_NO_SYSTEMD") != "1" and hasattr(os, "geteuid") and os.geteuid() != 0:
        from .cli import _sudo_command
        output.need_sudo(_sudo_command("sudo spoolwarden update"))
        return False
    return True


def _installed() -> bool:
    etc = config.paths().etc
    return (etc / "config.xml").is_file() or (etc / "config.json").is_file()


def due(cfg: dict, now: float) -> bool:
    last = _read_state().get("last_ok_at")
    return not isinstance(last, (int, float)) or now - last >= SCHEDULES[settings(cfg)["schedule"]]


# ---------------------------------------------------------------- commands

def going_back(notes: str) -> str:
    """The "Going back ..." section of a release's notes (what a rollback from that release means), or "". It ends at
    the next heading of the same or a higher level: the headings below it are part of it."""
    out: list[str] = []
    level = 0    # the "#" count of the section's own heading; 0: it is no heading, so any heading ends it
    for line in notes.splitlines():
        marks = len(line) - len(line.lstrip("#"))
        if not out:
            if line.lstrip("#* ").lower().startswith("going back"):
                out.append(line)
                level = marks
        elif marks and (not level or marks <= level):
            break
        else:
            out.append(line)
    return "\n".join(out).strip()


def _remember(latest: str, notes: str, back: str, now: float) -> None:
    """What the last check found, for the setup console (the server may not reach GitHub itself; the page reads this
    file). Best effort: `update --check` works for anyone, and only root can write here."""
    try:
        _write_state(latest={"version": latest, "notes": notes[:NOTES_LIMIT], "going_back": back[:NOTES_LIMIT],
                             "at": now})
    except OSError:
        pass


def _note_release(fetcher: release.Fetcher, repo: str, rel: dict, now: float) -> tuple[str, str]:
    """Save what `rel` says for the console; (its notes, what a rollback from the installed version means)."""
    latest, cur = rel["version"], current_version()
    notes = rel.get("notes") or ""
    try:        # a rollback leaves the installed version: what it says about that (a build from unstable has none)
        mine = notes if latest == cur else "" if release.unpublished(cur) else fetcher.release(repo, cur).get("notes") or ""
    except ReleaseError:
        mine = ""
    back = going_back(mine)
    _remember(latest, notes, back, now)
    return notes, back


def check_info(cfg: dict, *, fetcher: release.Fetcher | None = None, now: float | None = None) -> dict:
    """{installed, latest, newer, held, notes, going_back}: the latest release, what it says, and what a rollback
    from the installed version means. Raises ReleaseError when the latest release cannot be read."""
    s = settings(cfg)
    fetcher = fetcher or default_fetcher(cfg)
    rel = fetcher.release(s["repo"])
    latest, cur = rel["version"], current_version()
    newer = _newer(latest, cur) or (on_nightly() and not _newer(cur, latest))
    notes, back = _note_release(fetcher, s["repo"], rel, time.time() if now is None else now)
    return {"installed": version_text(), "latest": latest, "newer": newer, "held": _read_state().get("held"),
            "notes": notes, "going_back": back}


def _schedule_words(cfg: dict) -> str:
    """The line about the Automatic updates feature (the design, command line, the Hub page's words)."""
    if MODULE not in modules.enabled(cfg):
        return "Not checked by itself: the Automatic updates feature is off."
    return f"Checked by itself {settings(cfg)['schedule']} (the Automatic updates feature)."


def check(cfg: dict, *, fetcher: release.Fetcher | None = None) -> int:
    """`update --check`: the installed version, the latest release, what the Hub page says of held and failed."""
    try:
        with output.wait("Checking for updates…"):
            info = check_info(cfg, fetcher=fetcher)
    except ReleaseError as e:
        output.error(str(e))
        return output.FAILED
    cur, latest = info["installed"], info["latest"]
    output.out(f"Installed: {cur}.")
    output.out(f"Latest release: {latest}." if info["newer"] else f"Latest release: {latest} (up to date).")
    st = _read_state()
    if info["held"] == latest:
        output.out(f"{latest} was rolled back. Automatic updates skip it; sudo spoolwarden update installs it.")
    if isinstance(st.get("failed"), str) and st["failed"]:
        output.out(f"Installing {st['failed']} failed before. Automatic updates wait for a newer release; "
                   "sudo spoolwarden update tries it again.")
    repair = half_install()
    if repair:
        how = config.FROM_FOLDER if repair == config.FOLDER_COMMAND else f"run: {repair}"
        output.out_lines(output.status_row("needs a look", "The last install or update stopped halfway.",
                                           f"to repair it, {how}"))
    output.out(_schedule_words(cfg))
    return 0


def half_install() -> str | None:
    """The one command that repairs an install stopped halfway (the same line the `filament-kit` wrapper prints), or
    None. install.sh removes the marker before it replaces the program and writes it once that is done. For a build
    from unstable it is config.FOLDER_COMMAND, to be run in the folder that build was unpacked in."""
    opt = config.paths().opt
    if (opt / ".fk-installed").exists() or not (opt / "venv").is_dir():
        return None
    if (opt / "program-before.marker").is_file():    # the program that ran before is kept: put back without a download
        return "sudo spoolwarden update"
    try:    # the release that is half in place (install.sh writes it down and removes it once whole)
        earlier = (opt / "installing-release").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        earlier = ""
    if not release.VERSION_RE.fullmatch(earlier):
        earlier = _read_state().get("previous")
    ok = isinstance(earlier, str) and release.VERSION_RE.fullmatch(earlier)
    if ok and release.unpublished(earlier):
        return config.FOLDER_COMMAND
    return config.GET_COMMAND + (f" --version {earlier}" if ok else "")


def summary() -> dict:
    """{installed, latest, newer, checked_at, half_install, half_install_from_folder} from what the last check saved
    (no network)."""
    st = _read_state()
    cur = current_version()
    seen = st.get("latest") if isinstance(st.get("latest"), dict) else {}
    latest = seen.get("version") if isinstance(seen.get("version"), str) else None
    try:       # a nightly from before they were dropped: the latest signed release replaces it, even an older one
        newer = bool(latest) and (_newer(latest, cur) or (on_nightly() and not _newer(cur, latest)))
    except ReleaseError:
        latest, newer = None, False
    repair = half_install()
    return {"installed": cur, "latest": latest, "newer": newer, "checked_at": seen.get("at"),
            "half_install": repair, "half_install_from_folder": repair == config.FOLDER_COMMAND}


def view(cfg: dict) -> dict:
    """The setup console's Updates tab, from local files only: the installed version, what the last check found, and
    whether an update or a rollback would be refused now (the same words the commands use). Never touches the
    network: the kit server may not reach GitHub, so "Check now" is a job that runs `check_info` as root."""
    st = _read_state()
    seen = st.get("latest") if isinstance(st.get("latest"), dict) else {}
    target = st.get("previous") if isinstance(st.get("previous"), str) else None
    if target and not _kept(target):
        target = None
    try:
        schedule = settings(cfg)["schedule"]
    except ReleaseError:
        schedule = None
    return {**summary(), "installed_text": version_text(),
            "notes": seen.get("notes") or "", "going_back": seen.get("going_back") or "",
            "held": st.get("held"), "failed": st.get("failed"), "previous": target,
            "module_on": MODULE in modules.enabled(cfg), "schedule": schedule,
            "update_refused": job_refusal("update"), "rollback_refused": job_refusal("rollback", verified=target)}


def idle_problem() -> str | None:
    """Why an update may not start now, in the words of the command; names no printer (the console shows this without
    the setup code). A look only: a lock held for an instant, as the install itself takes it."""
    try:
        with printers_idle():
            return None
    except Busy:
        return BUSY_TEXT
    except OSError:     # a lock this process cannot open: the job itself decides
        return None


MIGRATED = "migrated_from"  # the updater's state key the update to 0.8.0 sets: the version it moved this Hub from


def job_refusal(name: str, *, verified: str | None = None) -> str | None:
    """Why the setup console's job `name` (update, rollback) would be refused now, or None; the job checks again, and
    the commands' own guards are the ones that hold. `verified`: the rollback target, already checked by `_kept` (the
    root helper has no use for the signature code, and the job checks it anyway)."""
    from . import datastore_mode
    try:
        return _job_refusal(name, verified)
    except datastore_mode.DatastoreRefused as exc:
        return update_preflight.refusal_text(exc)


def _job_refusal(name: str, verified: str | None) -> str | None:
    from . import datastore_mode

    problem = datastore_mode.restore_held_text() or idle_problem()
    if problem:
        return problem
    if name != "rollback":
        seen = _read_state().get("latest")
        latest = seen.get("version") if isinstance(seen, dict) else None
        try:  # a nightly goes back to an older release, which the saved rules may not allow
            if isinstance(latest, str) and on_nightly() and _newer(current_version(), latest):
                problem = _rules_unfit(latest)
        except (OSError, ValueError, ReleaseError) as e:
            return f"cannot check the settings' rules for the update: {e}"
        return problem or update_preflight.site(config.load(), live=False)
    target = verified or _read_state().get("previous")
    if not isinstance(target, str):
        return "no verified earlier version is kept; nothing to roll back to"
    problem = _mode_unfit_text(target)
    if problem:
        return problem
    try:
        on = _modules_unfit(target)
    except (OSError, ValueError, ReleaseError) as e:
        return f"cannot check the settings' modules for the rollback: {e}"
    if on:
        return _unfit_text(target, on)
    try:
        problem = _rules_unfit(target)
    except (OSError, ValueError, ReleaseError) as e:
        return f"cannot check the settings' rules for the rollback: {e}"
    if problem:
        return problem
    return _schema_unfit_text(target) or update_preflight.site(config.load(), older=True, target=target, live=False)


def update(cfg: dict, *, scheduled: bool = False, fetcher: release.Fetcher | None = None,
           run: Callable[[list[str]], int] = default_run, now: float | None = None) -> int:
    """`update`; the timer's `update --scheduled` is an automatic job, so what it records is done by `hub`,
    not by the command line it runs through."""
    demo.stop()                  # no download, no install and no restart in the demo
    with _marked_under_way():
        if not scheduled:
            return _update(cfg, scheduled=False, fetcher=fetcher, run=run, now=now)
        with event_sink.acting("hub"):
            return _update(cfg, scheduled=True, fetcher=fetcher, run=run, now=now)


def _update(cfg: dict, *, scheduled: bool, fetcher: release.Fetcher | None,
            run: Callable[[list[str]], int], now: float | None) -> int:
    now = time.time() if now is None else now
    if scheduled and MODULE not in modules.enabled(cfg):
        print("the updates module is off; nothing to do")
        return 0
    if not _require_root():
        return output.NEEDS_SUDO
    if not _installed():
        print("error: Spoolwarden is not installed here (no settings file); install it with get.sh",
              file=sys.stderr)
        return 1
    from . import datastore_mode
    held = datastore_mode.restore_held_text()     # before anything is asked of the release server
    if held:
        print(f"error: {held}", file=sys.stderr)
        return 1
    try:
        s = settings(cfg)
        if scheduled and not due(cfg, now):
            print("update check not due yet")
            return 0
        fetcher = fetcher or default_fetcher(cfg)
        rel = fetcher.release(s["repo"])
        latest = rel["version"]
        cur = current_version()
        nightly_now = on_nightly()
        _note_release(fetcher, s["repo"], rel, now)     # the console shows it, and the timer keeps it fresh
        # a nightly from before they were dropped: the latest signed release always replaces it, even an older one
        # (keeping the unsigned build would leave the owner believing they are back on releases)
        downgrade = nightly_now and _newer(cur, latest)
        if not _newer(latest, cur) and not nightly_now:
            _write_state(last_ok_at=now)
            output.out(f"No updates available: {cur} is the latest.")
            return _feed(fetcher, rel)
        st = _read_state()
        if scheduled and st.get("held") == latest:
            _write_state(last_ok_at=now)
            output.out(f"{latest} was rolled back; the timer leaves it "
                       f"(sudo spoolwarden update installs it)")
            return _feed(fetcher, rel)
        if scheduled and st.get("failed") == latest:
            _write_state(last_ok_at=now)
            output.out(f"installing {latest} failed before; the timer waits for a newer release "
                       f"(sudo spoolwarden update tries it again)")
            return _feed(fetcher, rel)
        if not _kept(cur) and not nightly_now and not release.unpublished(cur):
            try:
                _download(fetcher, s["repo"], cur)
            except ReleaseError as e:
                print(f"warning: no verified copy of the installed {cur} for a rollback: {e}", file=sys.stderr)
        update_preflight.ask_first(cfg, latest)
        job = steps.Steps(3)
        job.next(f"Downloading {latest}")
        _download(fetcher, s["repo"], latest)
        if not _schema_fits(latest):
            return 1
        if downgrade and not _rules_fit(latest):
            return 1
        if downgrade and not _modules_fit(latest):     # after the database check: this one rewrites the settings
            return 1
        # before the idle check and before anything is written down: an update that starts while a `features apply`
        # has the installation is refused, not a failed one
        try:
            lock = _take_transition_lock()
        except (datastore_mode.DatastoreRefused, datastore_mode.RecordWriteError) as e:
            print(f"error: Spoolwarden {latest} was not installed: {_held_words(e)}", file=sys.stderr)
            return 1
        def release_refused():      # the release itself: a later check of the timer leaves it
            _write_state(failed=latest, last_ok_at=now)

        with _releasing(lock), _unpacked(latest, release_refused) as ready, printers_idle(), \
                update_preflight.admission(cfg, latest, older=downgrade) as still_held:
            kept = _kept(cur) and not nightly_now       # a nightly in place is never a rollback target
            old_previous = st.get("previous")
            # Before anything changes: a half-done install (killed, timed out, an exception) can still roll back,
            # and the timer does not retry it tomorrow. Success clears `failed`.
            _write_state(failed=latest, last_ok_at=now, **({"previous": cur} if kept else {}))
            if downgrade:
                print(f"going back to the signed release {latest} (older than this nightly's {cur})")
            try:
                job.next("Checking its signature")
                with output.wait(f"Updating to {latest}…", programs=True):
                    ok = (_install_older if downgrade else _install)(cfg, latest, _start_at(run, job, "Installing"),
                                                                     lock=lock, ready=ready,
                                                                     last_check=still_held)
            except update_preflight.Unready:      # nothing was stopped: the timer tries this release again
                _write_state(previous=old_previous, failed=st.get("failed"))
                raise
            except (SystemExit, KeyboardInterrupt) as e:
                if getattr(e, "nothing_changed", False):
                    _write_state(previous=old_previous, failed=st.get("failed"))
                raise
            except ReleaseError:        # re-verify or unpack refused it: nothing was stopped or changed
                _write_state(previous=old_previous)
                raise
            if not ok:
                output.out_lines(output.status_row("failed", f"Updating to {latest} failed.",
                                                   "see the whole log: sudo spoolwarden logs"))
                return _restore(cfg, cur, kept, old_previous, run)
    except Busy as e:
        print(f"{'skipped' if scheduled else 'error'}: printer {e} is mapping or loading; "
              f"{'the next check tries again' if scheduled else 'try again when it is done'}",
              file=sys.stderr if not scheduled else sys.stdout)
        return 0 if scheduled else 1
    except ReleaseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    previous = cur if _kept(cur) and not nightly_now else old_previous if isinstance(old_previous, str) else None
    _write_state(last_ok_at=now, previous=previous, held=None, failed=None)
    _prune({latest, cur} | ({previous} if previous else set()))
    _emit_updated(cur, latest, False)
    output.out_lines(output.status_row("done", f"Installed {latest}. The Hub is back."
                                       + ("" if previous else " No rollback copy is kept.")))
    return _feed_after_install(cfg, fetcher, rel, run)


# ---------------------------------------------------------------- hardware data feed

def _vtext(v: tuple[int, int]) -> str:
    return f"{v[0]}.{v[1]}"


def _feed(fetcher: release.Fetcher, rel: dict) -> int:
    """Every hardware data asset (HW_ASSETS); one that fails does not stop the others."""
    rc = 0
    for asset in HW_ASSETS:
        name = asset[0]
        try:
            hardware_feed(fetcher, rel, asset)
        except ReleaseError as e:
            print(f"error: hardware data: {e}", file=sys.stderr)
            rc = 1
        except OSError as e:
            print(f"error: hardware data: cannot install {name}: {e}", file=sys.stderr)
            rc = 1
    return rc


def feed_now(cfg: dict, *, fetcher: release.Fetcher | None = None) -> int:
    """`update --feed` (internal): the hardware data for the latest release, in this process."""
    demo.stop()                  # no download in the demo
    try:
        s = settings(cfg)
        fetcher = fetcher or default_fetcher(cfg)
        return _feed(fetcher, fetcher.release(s["repo"]))
    except ReleaseError as e:
        print(f"error: hardware data: {e}", file=sys.stderr)
        return 1


def _feed_after_install(cfg: dict, fetcher: release.Fetcher, rel: dict, run: Callable[[list[str]], int]) -> int:
    """After an install this process is the old program over the new one's files: the feed imports the hardware modules
    lazily, so a changed name or a new Python version would end a good update in a traceback. The new program does it."""
    exe = config.paths().opt / "venv" / "bin" / "filament-kit"
    if not exe.is_file():       # a checkout or a test: there is no new program
        return _feed(fetcher, rel)
    try:
        return 0 if run([str(exe), "update", "--feed"]) == 0 else 1
    except OSError as e:
        print(f"error: hardware data: cannot run the new program: {e}", file=sys.stderr)
        return 1


def _fsync_dir(d: Path) -> None:
    """Make a rename in `d` durable (POSIX; Windows has no directory fsync)."""
    if os.name != "posix":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write `path` as a whole: a temporary file, fsync, os.replace, then the folder fsync."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def _feed_owned(ov: Path, key: str = "hardware") -> bool | None:
    """None: no override file; True: the override is the file the feed installed (its sha256 is in state.json);
    False: a hand-made (or hand-edited) override, which the feed never touches."""
    if not ov.is_file():
        return None
    mine = (_read_state().get(key) or {}).get("sha256")
    return bool(mine) and hmac.compare_digest(release.file_sha256(ov), mine)


def _busy_note(e: Busy, name: str = HW_ASSET) -> None:
    print(f"hardware data: printer {e} is mapping or loading; {name} is left as it is, the next run tries again")


def _retire_feed_file(ov: Path, bundled_v: tuple[int, int] | None, hardware=None, key: str = "hardware",
                      name: str = HW_ASSET) -> None:
    """The override this feed installed, once the kit's bundled file is as new: move it to .previous (it would win
    per element over the newer bundled data). A hand-made override is never touched."""
    if hardware is None:
        from .bridge import hardware
    if bundled_v is None or not _feed_owned(ov, key):
        return
    have = hardware.file_version(ov.read_bytes())
    if have is None or have > bundled_v:
        return
    try:
        with printers_idle():
            os.replace(ov, ov.with_name(ov.name + ".previous"))
            _fsync_dir(ov.parent)
    except Busy as e:
        _busy_note(e, name)
        return
    _write_state(**{key: None})
    print(f"hardware data: the kit's own file (version {_vtext(bundled_v)}) is as new as the one the feed "
          f"installed ({_vtext(have)}); that one is moved aside to {ov.name}.previous")


def hardware_feed(fetcher: release.Fetcher, rel: dict, asset: tuple = HW_ASSETS[0]) -> None:
    """Install the release's hardware data file `asset` (an HW_ASSETS entry; bambu_hardware.xml by default) as the
    override when it is verified, valid and newer (module doc). Raises ReleaseError when a file fails a check
    (nothing is installed then)."""
    import importlib
    HW_ASSET, module, key = asset
    hardware = importlib.import_module(module)
    ov = hardware.override_path()
    bundled_v = hardware.file_version(hardware.BUNDLED.read_bytes())
    _retire_feed_file(ov, bundled_v, hardware, key, HW_ASSET)
    url = rel["assets"].get(HW_ASSET)
    if url is None:
        return
    if _feed_owned(ov, key) is False:
        print(f"hardware data: hand-made override in place; hardware feed not installed ({ov} is left as it is)")
        have = hardware.file_version(ov.read_bytes())
        if bundled_v is not None and (have is None or have <= bundled_v):
            print(f"hardware data: {ov} (version {_vtext(have) if have else 'none'}) is not newer than the kit's "
                  f"own (version {_vtext(bundled_v)}), so it is ignored; give it a higher version, or remove it "
                  f"to let the feed install release data")
        return
    for need in (release.SUMS, release.SIG):
        if need not in rel["assets"]:
            raise ReleaseError(f"release {rel['version']} has no {need}; {HW_ASSET} not installed")
    sums = fetcher.get(rel["assets"][release.SUMS], release.LIMIT_SUMS)
    sig = fetcher.get(rel["assets"][release.SIG], release.LIMIT_SIG)
    try:
        table = release.verify_sums(sums, sig)
    except ReleaseError as e:
        raise ReleaseError(f"{e}; {HW_ASSET} not installed") from None
    want = table.get(HW_ASSET)
    if want is None:
        raise ReleaseError(f"the signed {release.SUMS} does not list {HW_ASSET}; not installed")
    data = fetcher.get(url, hardware.MAX_BYTES)
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), want):
        raise ReleaseError(f"{HW_ASSET} does not match its hash in the signed {release.SUMS}; not installed")
    where = f"release {rel['version']} {HW_ASSET}"
    errors = hardware.validate(data, where)
    if errors:
        raise ReleaseError(f"{errors[0]}" + (f" (and {len(errors) - 1} more)" if len(errors) > 1 else "")
                           + "; not installed")
    new_v = hardware.file_version(data)
    if new_v is None:
        raise ReleaseError(f"{where} has no version; not installed")
    if bundled_v is not None and new_v <= bundled_v:
        print(f"hardware data: the kit's own file (version {_vtext(bundled_v)}) is as new as release "
              f"{rel['version']}'s ({_vtext(new_v)}); nothing to install")
        return
    try:
        with printers_idle():
            if _feed_owned(ov, key) is False:     # changed by hand while this ran
                print("hardware data: hand-made override in place; hardware feed not installed")
                return
            old = ov.read_bytes() if ov.is_file() else None      # the feed's own earlier file
            if old is not None:
                have = hardware.file_version(old)
                if old == data or (have is not None and have >= new_v):
                    return
            ov.parent.mkdir(parents=True, exist_ok=True)
            if old is not None:
                _atomic_write(ov.with_name(ov.name + ".previous"), old)
            _atomic_write(ov, data)
    except Busy as e:
        _busy_note(e, HW_ASSET)
        return
    _write_state(**{key: {"version": _vtext(new_v), "sha256": want, "release": rel["version"]}})
    print(f"hardware data: installed {HW_ASSET} version {_vtext(new_v)} from release {rel['version']} as {ov}")


def _restore(cfg: dict, cur: str, kept: bool, old_previous, run) -> int:
    """After a failed install: reinstall `cur` from its kept copy. Always returns 1 (the update failed)."""
    if not kept:
        repair = half_install() if release.unpublished(cur) else None      # the one `status` names
        how = (f"it was never published; to repair the Hub, run: {repair}" if repair and repair != config.FOLDER_COMMAND
               else f"it was never published; {config.FROM_FOLDER}" if release.unpublished(cur)
               else f"reinstall it by hand: curl -fsSL <get.sh url> | sudo bash -s -- --version {cur}")
        output.err(f"error: no kept copy of {cur} to go back to; {how}")
        return 1
    print(f"reinstalling Spoolwarden {cur}", file=sys.stderr)
    try:
        restored = _install_older(cfg, cur, run, put_back=True)
    except ReleaseError as e:
        print(f"error: {e}", file=sys.stderr)
        restored = False
    if restored:
        _write_state(previous=old_previous)
        print(f"Spoolwarden {cur} is back in place; the update failed", file=sys.stderr)
    else:
        output.err(f"error: reinstalling {cur} failed too; try again with: "
                   + "sudo spoolwarden update --rollback")
    return 1


def _unknown_to(target: str) -> tuple[dict, list[str]]:
    """(the settings as they are, the modules it names that `target` does not know)."""
    raw = config.load_raw()                         # config.xml, else config.json
    old = release.parse_version(target)
    mods = raw.get("modules") if isinstance(raw, dict) else None
    if not isinstance(mods, dict):
        return raw, []
    return raw, [n for n, since in modules.NEWER.items() if old < since and n in mods]


def _modules_unfit(target: str) -> list[str]:
    """The modules that are on and that `target` does not have."""
    raw, unknown = _unknown_to(target)
    return [n for n in unknown if raw["modules"][n]]


def _unfit_text(target: str, on: list[str]) -> str:
    return (f"Spoolwarden {target} has no {', '.join(on)} module; run "
            + " and ".join(f"`sudo spoolwarden modules disable {n}`" for n in on) + " first")


def _rules_unfit(target: str) -> str | None:
    """Why the saved rules keep `target` from being installed, or None: it refuses every setting over an action it does
    not know, and its install would fail half way."""
    if release.parse_version(target) >= release.parse_version(RULE_ALERT_SINCE):
        return None
    saved = config.load().get("operational_rules")
    rules = [r for r in (saved if isinstance(saved, list) else ()) if isinstance(r, dict)]
    actions = [r for r in rules if r.get("action") == rule_alerts.KEY]
    triggers = [r for r in rules if r.get("trigger") in _NEW_TRIGGERS]
    names = [str(r.get("key")) for r in rules if r in actions or r in triggers]
    if not names:
        return None
    what = [f"the action {rule_alerts.KEY}"] if actions else []
    what += [f"the trigger {name}" for name in sorted({r["trigger"] for r in triggers})]
    return (f"Spoolwarden {target} does not know {' and '.join(what)} of the saved rules: {', '.join(names)}. "
            "Remove them with `sudo spoolwarden config set operational_rules '<the list without them>'` first")


def _rules_fit(target: str) -> bool:
    """Before installing `target`: refuse while a saved rule has an action it does not know. False on refusal."""
    try:
        problem = _rules_unfit(target)
    except (OSError, ValueError, ReleaseError) as e:
        problem = f"cannot check the settings' rules for the rollback: {e}"
    if problem:
        output.err(f"error: {problem}")
        return False
    return True


def _modules_fit(target: str) -> bool:
    """Before installing `target`: refuse when a module it does not know is on, and drop such a module's false
    entry from the settings (the newer release wrote it when it was switched off). False on refusal."""
    with config.editing():
        try:
            raw, unknown = _unknown_to(target)
        except (OSError, ValueError, ReleaseError) as e:
            print(f"error: cannot check the settings' modules for the rollback: {e}", file=sys.stderr)
            return False
        mods = raw.get("modules") if isinstance(raw, dict) else None
        on = [n for n in unknown if mods[n]]
        if on:
            output.err(f"error: {_unfit_text(target, on)}")
            return False
        if unknown:
            for n in unknown:
                del mods[n]
            config.save(raw)
            print(f"Removed {', '.join(unknown)} (off) from the settings' modules: Spoolwarden {target} does not know it.")
    return True


def _target_schema_requirement(target: str) -> tuple[int, int] | None:
    """Read `(version, compatible_from)` from the kept release `target`'s `schema.xml`, or None if absent."""
    from .enterprise.store import migrate

    data = _target_schema_xml(target)
    return None if data is None else migrate.parse_schema_xml(data)


def _target_schema_xml(target: str) -> bytes | None:
    """The `schema.xml` of the kept release `target`, from its verified tarball, or None if absent."""
    tarball = release.verify_dir(store() / target, target)
    max_xml = 64 * 1024
    max_whl = 64 * 1024 * 1024
    with tarfile.open(tarball, "r:gz") as tf:
        members = tf.getmembers()
        first = members[0].name.split("/", 1)[0] if members else ""
        top = first if first in (f"spoolwarden-{target}", f"filament-kit-{target}") else f"spoolwarden-{target}"
        for m in members:
            if not release._member_ok(m, top) or not m.isfile():
                continue
            rel_name = m.name[len(top) + 1:]
            if rel_name.startswith(SCHEMA_WHEEL_PREFIXES) and rel_name.endswith(".whl") and "/" not in rel_name:
                if m.size > max_whl:
                    raise ReleaseError(f"{rel_name} in release {target} is too large to inspect")
                fh = tf.extractfile(m)
                if fh is None:
                    continue
                with zipfile.ZipFile(io.BytesIO(fh.read())) as zf:
                    info = next((zf.getinfo(n) for n in SCHEMA_WHEEL_MEMBERS if n in zf.namelist()), None)
                    if info is None:
                        continue
                    if info.file_size > max_xml:
                        raise ReleaseError(f"schema.xml in {target} is too large")
                    return zf.read(info)
        for m in members:
            if not release._member_ok(m, top) or not m.isfile():
                continue
            if m.name.endswith("/enterprise/store/schema.xml") or m.name == f"{top}/schema.xml":
                if m.size > max_xml:
                    raise ReleaseError(f"schema.xml in {target} is too large")
                fh = tf.extractfile(m)
                if fh is not None:
                    return fh.read()
    return None


def _mode_unfit_text(target: str) -> str | None:
    """Why the kept release `target` cannot take over a Hub whose record keeps database protection (ENTERPRISE_PG,
    MIGRATING, RECOVERY_REQUIRED), or None. Anything that cannot be verified refuses."""
    held = datastore_mode.restore_held_text()
    if held:
        return held
    mode = datastore_mode.read_mode().mode
    if mode not in datastore_mode.AUTH_MODES:
        return None
    from .enterprise.store import migrate

    try:
        data = _target_schema_xml(target)
        if data is None or datastore_mode.ENTERPRISE_PG not in migrate.parse_datastore_modes(data):
            return f"Spoolwarden {target} does not declare that it understands ENTERPRISE_PG. {EXPORT_ACTION}"
        try:
            minimum = migrate.read_minimum_release() if mode == datastore_mode.ENTERPRISE_PG else None
        except Exception as e:  # noqa: BLE001 - not shown to fit: refuse
            return (f"cannot verify that Spoolwarden {target} fits this Hub's database: {e}. "
                    "Start the database, then try again.")
        if minimum and release.parse_version(target) < release.parse_version(minimum):
            return (f"Spoolwarden {target} is older than {minimum}, the oldest release this database allows. "
                    f"{EXPORT_ACTION}")
    except Exception as e:  # noqa: BLE001 - not shown to fit: refuse
        return f"cannot verify that the kept Spoolwarden {target} can be read: {e}"
    return None


def _packages_unfit_text(target: str) -> str | None:
    """Why this system cannot give `target` the PostgreSQL package its Enterprise plugin installs by name, or None
    (D1108 point 4). None too when the system cannot be asked."""
    if release.parse_version(target) >= PG_BY_SYSTEM_SINCE or "enterprise" not in modules.enabled(config.load()):
        return None
    try:
        have = subprocess.run(["dpkg-query", "-W", "-f=${Status}", OLD_PG_PACKAGE], capture_output=True, text=True,
                              timeout=60, check=False)
        if have.stdout.strip().endswith(" installed"):
            return None
        offer = subprocess.run(["apt-cache", "policy", OLD_PG_PACKAGE], capture_output=True, text=True, timeout=60,
                               check=False, env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if offer.returncode or re.search(r"^\s*Candidate: (?!\(none\))\S", offer.stdout, re.M):
        return None
    return (f"Spoolwarden {target} needs the package {OLD_PG_PACKAGE}, which is not installed and which this Ubuntu does "
            "not offer, so nothing was changed. Stay on this version, or add the PostgreSQL project's package "
            "repository (apt.postgresql.org), run `sudo apt-get update` and go back again")


def _schema_unfit_text(target: str) -> str | None:
    """Why `target` cannot run on the current Enterprise database schema, or None when it fits (or Enterprise is off)."""
    problem = _mode_unfit_text(target) or _packages_unfit_text(target)
    if problem:
        return problem
    if not datastore_mode.database_authoritative():
        return None
    from .enterprise.store import errors as store_errors, migrate

    try:
        db_state = migrate.read_schema_state()
    except (store_errors.StoreError, datastore_mode.DatastoreRefused, OSError, ValueError) as e:
        return f"cannot check the Enterprise database schema for Spoolwarden {target}: {e}"
    if db_state is None:
        return None
    db_version, db_compat = db_state
    try:
        target_req = _target_schema_requirement(target)
    except (OSError, ValueError, ReleaseError, zipfile.BadZipFile, tarfile.TarError) as e:
        return f"cannot read schema.xml from Spoolwarden {target}: {e}"
    if target_req is None:
        return (
            f"Spoolwarden {target} has no Enterprise database schema version "
            f"(the database requires schema {db_compat} or newer; restore a pre-migrate backup first)"
        )
    target_version, _target_compat = target_req
    if target_version < db_compat:
        return (
            f"Spoolwarden {target} requires schema {target_version}, but the Enterprise database is at "
            f"schema {db_version} (compatible from {db_compat}); restore a pre-migrate backup first"
        )
    return None


def _schema_fits(target: str) -> bool:
    """Before installing `target`: refuse when Enterprise is enabled and the release's schema.xml cannot run
    against the database's `ops.schema_state`. Untouched (returns True) when Enterprise is off."""
    problem = _schema_unfit_text(target)
    if problem:
        output.err(f"error: {problem}")
        return False
    return True


def _name_questions(target: str) -> None:
    """Before going back to a release that does not show them: the deductions that wait for the owner's answer."""
    if release.parse_version(target) >= release.parse_version(QUESTIONS_SINCE):
        return
    from .bridge import settlement
    from .station.page import catalogue_text
    try:
        asked = settlement.open_questions()
    except Exception as exc:  # noqa: BLE001 - going back is not stopped by a list that cannot be read
        output.out(catalogue_text("update_rollback_questions_unread", "The deductions that wait for your answer could not be read ({reason}). {version} does not show them: check your spools' weights.", reason=type(exc).__name__, version=target))
        return
    if not asked:
        return
    output.out(catalogue_text("update_rollback_questions", "These deductions wait for your answer, and {version} does not show them:", version=target))
    for entry in asked:
        grams = entry.get("grams")
        output.out(f"  {entry.get('printer_name')}: {entry.get('job')}" + (f", {grams:g} g" if isinstance(grams, (int, float)) else ""))
    output.out(catalogue_text("update_rollback_questions_do", "They come back when you update again; answer them then, or weigh those spools now. Until then they may show more filament than they hold."))


def rollback(cfg: dict, *, run: Callable[[list[str]], int] = default_run) -> int:
    demo.stop()                  # no install and no restart in the demo
    if not _require_root():
        return output.NEEDS_SUDO
    job = steps.Steps(2)
    job.next("Finding the kept version")
    cur = current_version()
    st = _read_state()
    target = st.get("previous")
    if not isinstance(target, str) or not _kept(target):
        output.error("no earlier version is kept, so there is nothing to roll back to.")
        return output.FAILED
    if not _schema_fits(target):     # first: a refused rollback changes nothing, and _modules_fit rewrites the settings
        return 1
    if not _rules_fit(target):
        return 1
    if not _modules_fit(target):
        return 1
    _name_questions(target)
    job.next(f"Installing {target}")
    from . import datastore_mode
    try:
        lock = _take_transition_lock()
    except (datastore_mode.DatastoreRefused, datastore_mode.RecordWriteError) as e:
        print(f"error: Spoolwarden {target} was not installed: {_held_words(e)}", file=sys.stderr)
        return 1
    try:
        with _releasing(lock), _unpacked(target) as ready, printers_idle(), \
                update_preflight.admission(cfg, target, older=True) as still_held:
            with output.wait(f"Rolling back to {target}…", programs=True):
                ok = _install_older(cfg, target, run, lock=lock, ready=ready, last_check=still_held)
            if not ok:
                output.out_lines(output.status_row("failed", f"Rolling back to {target} failed.",
                                                   "see the whole log: sudo spoolwarden logs"))
                return output.FAILED
    except Busy as e:
        print(f"error: printer {e} is mapping or loading; try again when it is done", file=sys.stderr)
        return 1
    except ReleaseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    held = cur if cur != target else st.get("held")    # after a half-done update this process may say `target`
    _write_state(previous=None, held=held)
    _emit_updated(cur, target, True)
    output.out_lines(output.status_row("done", f"Rolled back to {target}. The Hub is back."))
    if held:
        output.out(f"Automatic updates will not install {held} again; sudo spoolwarden update does.")
    return 0
