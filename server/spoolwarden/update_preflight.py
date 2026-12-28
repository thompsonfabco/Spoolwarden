"""Read-only update checks and atomic leases held across verified installation."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import zipfile
from contextlib import ExitStack, contextmanager

from . import datastore_mode, moved_store
from . import config, inventory_backends, operational_state, release, telemetry_history, telemetry_pages, work_admission
from .iso_time import parse_utc
from .inventory_identity import authority_id
from .backup import assurance, listing
from .backup.policy import BackupError, native_db, spoolman_db
from .bridge import registry
from .enterprise.store.errors import StoreError
from .enterprise.store.repos import operations_b

BACKUP_MAX_AGE = 86400  # A verified inventory recovery point must be within the last daily backup cycle.
RESERVE = 64 << 20  # Leave room for installation bookkeeping after extracting the signed package.
DATABASE_ROOM_MB = 256  # free room a schema migration needs when the release's schema.xml declares none
PIP_LIMIT = 15 * 60  # seconds for the scratch venv and the package download together
DRY_LIMIT = 120  # seconds for asking the installed venv, without the index, whether it already has every package
# what pip's log says when the index itself does not answer (a missing package gives none of these, or a 404)
_NO_INDEX = re.compile(r"connection error:|: timed out - skipping|confirming the ssl certificate|\b5\d\d Server Error"
                       r"|too many (?:429|5\d\d) error responses|\b(?:401|403|407|429) (?:Client )?Error|ProxyError")
_NO_PACKAGE = re.compile(r"No matching distribution found for ([A-Za-z0-9._\[\]<>=!~,-]+)")  # pip's name for what it lacks
_PIP_ERROR = re.compile(r"\bERROR: (.+)")  # an error line of pip's log; the last one is quoted in the refusal
_URL = re.compile(r"(?: for help visit)?\s*\S*https?://\S*")  # never quoted: the Updates tab shows the refusal


# said when the question about a newer database server itself fails
UNCHECKED_SERVER = "note: whether the database server is newer than this computer's pg_dump could not be checked; going on"


class Unready(release.ReleaseError):
    """The update cannot work here. Nothing was stopped or changed, so the release is not recorded as failed."""


def _allocated(folder) -> int:
    """The bytes `folder` takes on the disk."""
    total = 0
    for base, dirs, files in os.walk(folder):
        for name in dirs + files:
            try:
                st = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            blocks = getattr(st, "st_blocks", None)     # none on Windows
            total += blocks * 512 if blocks is not None else (st.st_size + 4095) // 4096 * 4096
    return total


def _program_space() -> None:
    """The disk of the installed program must hold two more copies of it: the one install.sh keeps until the new
    program is whole, and pip's old and new files side by side."""
    venv = config.paths().opt / "venv"
    if not venv.is_dir():
        return
    try:
        free = shutil.disk_usage(venv).free
    except OSError:
        print(f"the free space for the new program in {venv} could not be read; not checked")
        return
    need = 2 * _allocated(venv) + RESERVE
    if free < need:
        raise Unready(f"not enough free space for the new program on the disk of {venv}: {free >> 20} MB free, "
                      f"{(need + (1 << 20) - 1) >> 20} MB needed; free some space and try again; nothing was changed")


def _child(cmd, deadline) -> int:
    """Run `cmd` quietly in its own process group, which is killed with it when the time is up or this run ends."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    try:
        proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
        return proc.returncode
    finally:
        if proc.poll() is None:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:       # Windows dev PCs: tests only
                proc.kill()
            proc.communicate()


def _pins(wheel) -> list[str]:
    """The Enterprise lock's pins in the program wheel, as `program_pins` in install.sh reads them."""
    try:
        with zipfile.ZipFile(wheel) as z:
            name = next((n for n in z.namelist() if n.endswith("/enterprise-requirements.txt")), None)
            text = z.read(name).decode("utf-8") if name else ""
    except (OSError, ValueError, zipfile.BadZipFile):
        return []
    return re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*==[^\s;\\]+(?:\s*;[^\\\n]*)?)", text, re.M)


def _already_installed(wheel, stub, pins) -> bool:
    """True when the installed venv can take the new program without the index: install.sh keeps that venv (it was
    made by this system Python) and a dry run of the install, which changes nothing, finds every package in it."""
    opt = config.paths().opt
    py = opt / "venv" / "bin" / "python"
    try:
        made_by = (opt / ".fk-installed").read_text(encoding="utf-8", errors="replace").splitlines()
        system = subprocess.run(["python3", "--version"], capture_output=True, text=True, timeout=DRY_LIMIT)
        if (system.stdout + system.stderr).strip() not in made_by or not py.is_file():
            return False
        return not _child([str(py), "-m", "pip", "install", "--dry-run", "--no-index", "--upgrade", "-q", "--no-input",
                           "--disable-pip-version-check", "-c", str(pins), f"{wheel}[station,web]",
                           *([str(stub)] if stub else [])], time.monotonic() + DRY_LIMIT)
    except (OSError, subprocess.TimeoutExpired):
        return False


def _download_packages(wheel, stub, scratch) -> None:
    """`pip download` of what install.sh installs, with a scratch venv: the installed one is not touched. A download
    that fails is no refusal when the installed venv already has every package."""
    deadline = time.monotonic() + PIP_LIMIT
    pins, log, venv = scratch / "pins", scratch / "pip.log", scratch / "venv"
    pins.write_text("\n".join(_pins(wheel)) + "\n", encoding="utf-8")
    try:
        if _child(["python3", "-m", "venv", str(venv)], deadline):
            raise Unready("no scratch venv could be made to check the update's packages; nothing was changed")
        rc = _child([str(venv / "bin" / "python"), "-m", "pip", "download", "-q", "--no-input",
                     "--disable-pip-version-check", "--log", str(log), "-d", str(scratch / "files"), "-c", str(pins),
                     f"{wheel}[station,web]", *([str(stub)] if stub else [])], deadline)
    except subprocess.TimeoutExpired:
        rc = None
    if rc == 0:
        return
    if _already_installed(wheel, stub, pins):
        print("the packages could not be downloaded, and every one of them is already installed; going on")
        return
    if rc is None:
        raise Unready(f"the package index did not answer within {PIP_LIMIT // 60} minutes; nothing was changed")
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    refused = _NO_INDEX.search(text)
    missing = None if refused else _NO_PACKAGE.search(text)
    if missing:
        raise Unready(f"the update needs the package {missing[1]}, which the package index does not offer; "
                      "nothing was changed")
    if "No space left on device" in text:
        raise Unready(f"the disk filled up while the update's packages were downloaded to {scratch.parent}; "
                      "nothing was changed")
    if refused:
        raise Unready("the package index did not answer or refused the request, so the update's packages could not be "
                      "downloaded (is the network up?); nothing was changed")
    errors = _PIP_ERROR.findall(text)
    said = _URL.sub("", errors[-1]).strip() if errors else "nothing"
    raise Unready(f"the update's packages could not be downloaded; pip's last error: {said}; nothing was changed")


def program_ready(root, work) -> None:
    """Before anything is stopped: the unpacked release `root` has room for its program and every package it needs can
    be downloaded. Unready otherwise. `work` is the updater's work folder."""
    from . import updates
    stubs, wheels = (sorted(root.glob(f"{prefix}*.whl")) for prefix in updates.SCHEMA_WHEEL_PREFIXES)
    wheel = (wheels or stubs or [None])[-1]
    if wheel is None:
        return
    scratch = work / ".ready"
    try:
        _program_space()
        print("checking that the update's packages can be downloaded")
        scratch.mkdir(mode=0o700)
        _download_packages(wheel, stubs[-1] if wheels and stubs else None, scratch)
    except OSError as exc:
        raise Unready(f"the update's packages could not be checked ({exc.strerror or type(exc).__name__}); "
                      "nothing was changed") from exc
    except (SystemExit, KeyboardInterrupt) as exc:
        exc.nothing_changed = True      # read by `updates._update`: a release is not failed for a stop during a check
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)



def migrated_refusal(cfg, target):
    """Why `target` cannot be installed over the built-in inventory that the update to 0.8.0 moved this Hub to, or None:
    a version older than 0.8.0 cannot read it, and the way back is the going-back page (no undo after the settings were
    saved). The mark is the updater's own record (`updates.MIGRATED`) set by that update, not an import report: a Hub that
    was native on 0.7.x and imports through the console has none and may go back."""
    from . import updates

    if release.parse_version(target) >= (0, 8, 0) or inventory_backends.names_spoolman(cfg):
        return None
    if not isinstance(updates._read_state().get(updates.MIGRATED), str):
        return None
    return (f"Spoolwarden {target} cannot read the built-in inventory this Hub moved to when it was updated to 0.8.0, "
            "so it is not installed. To go back to Spoolman, follow docs/going-back-to-spoolman.md "
            "(the 0.7.7 get.sh line, then restore the pre-update backup).")


def _stored_history_refusal(older, legacy) -> str | None:
    """The rollback refusals of the telemetry history, asked of the database."""
    with moved_store.read() as tx:
        observed = bool(operations_b.CURSORS.rows(tx, limit=1) or operations_b.DAYS.rows(tx, limit=1))
        sampled = bool(operations_b.SAMPLES.rows(tx, limit=1))
    if older and observed:
        return "The rollback target has no verified compatibility declaration for retained sensor observations."
    if legacy and sampled:
        return "The rollback target predates this site's inventory or telemetry format."
    return None


def refusal_text(exc: datastore_mode.DatastoreRefused) -> str:
    """The Updates tab is visible without a setup code. Keep store paths out of it."""
    fields = datastore_mode.refusal_fields(exc)
    return f"{fields['message']} (reason {fields['reason']}). {fields['action']}"


def site(cfg, *, older=False, target=None, live=True):
    try:
        inventory_backends.validate_selection(cfg)
        if older and target:      # every older install (rollback, the console, a nightly's way back) passes here
            why = migrated_refusal(cfg, target)
            if why:
                return why
        if not older:     # an own database server newer than the Hub's pg_dump: the backup before the migration fails
            from . import updates
            from .enterprise.store.restore import models
            try:
                due = updates._target_schema_requirement(target) if target else None
                why = models.newer_server_refusal(due[0] if due else None)
            except Exception:  # noqa: BLE001 - said, and the update's own steps go on to find what is wrong
                print(UNCHECKED_SERVER, file=sys.stderr)
                why = ""
            if why:
                return why
        printers = registry.peek()
        if older and any(p.family not in ("bambu", "klipper") for p in printers.values()):
            return "The rollback target has no verified compatibility declaration for these contributed printer families."
        # The published 0.7.6 package does not ship the same-port Moonraker listener.
        if older and target and cfg.get("native_moonraker") and release.parse_version(target) <= (0, 7, 6):
            return "The rollback target predates the configured Moonraker compatibility listener."
        legacy = older and target and release.parse_version(target) < (0, 7, 5)
        if legacy and cfg.get("inventory_backend") == "native":
            return "The rollback target predates the configured native inventory backend."
        path = config.paths().state / telemetry_history.FILE
        stored = moved_store.in_database("O07")
        if stored:
            why = _stored_history_refusal(older, legacy)
            if why:
                return why
        else:
            datastore_mode.guard_store("O07", path)
        if not stored and path.exists():
            with telemetry_history.snapshot_lock(path):
                datastore_mode.guard_store("O07", path)
                snapshot = operational_state.read(path, {})
                pages, _ = telemetry_pages.unpack(snapshot)
                for ref in pages:
                    telemetry_pages.read_page(path, ref)
                # 0.8.2 reads, keeps and extends these records; nothing is declared for an older version.
                if older and (snapshot.get("observation_cursors") or snapshot.get("observation_days")) \
                        and (not target or release.parse_version(target) < (0, 8, 2)):
                    return "The rollback target has no verified compatibility declaration for retained sensor observations."
                if legacy and pages:
                    return "The rollback target predates this site's inventory or telemetry format."
        if live:
            work_admission.check_idle(printers)
    except datastore_mode.DatastoreRefused as exc:
        return refusal_text(exc)
    except work_admission.WorkBusy as exc:
        return str(exc)
    except (ValueError, OSError, StoreError, registry.RegistryError):
        return "The configured inventory, printer or telemetry state could not be verified."
    return None


def package_space(tarball, version, staging):
    total = 0
    with tarfile.open(tarball, "r:gz") as archive:
        for i, member in enumerate(archive):
            if i >= 100000 or not any(release._member_ok(member, name+"-"+version) for name in ("spoolwarden","filament-kit")):
                raise release.ReleaseError("Unexpected entry in the signed release archive")
            if member.isfile():
                total += ((member.size+4095)//4096)*4096
    if shutil.disk_usage(staging).free < total + RESERVE:
        raise release.ReleaseError("Insufficient staging space for the verified update package")


def require_backup(cfg, target):
    from . import modules, updates
    backend = cfg.get("inventory_backend", "spoolman")
    local = backend == "native" or (backend == "spoolman" and modules._not_a_remote_url(cfg.get("spoolman_url") or ""))
    database = native_db() if backend == "native" else spoolman_db()
    in_database = backend == "native" and moved_store.in_database("I01")    # the inventory is in the database dump
    if backend == "native" and not in_database:
        datastore_mode.guard_store("I01", database)
    need_inventory = not in_database and local and (database.exists() or backend == "native")
    need_enterprise = in_database
    if datastore_mode.database_authoritative():
        from .enterprise.store import migrate
        current = migrate.read_schema_state()
        required = updates._target_schema_requirement(target)
        if current and required:
            if required[1] > current[0]:
                raise release.ReleaseError("The target migration would prevent rollback to the installed database schema")
            need_enterprise = in_database or required[0] > current[0]
    if not (need_inventory or need_enterprise):
        return
    expected = authority_id(cfg) if need_inventory else None
    state = datastore_mode.read_mode()
    bound = need_enterprise and state.mode == datastore_mode.ENTERPRISE_PG    # the dump must be of this cutover
    cutover = state.record.cutover_id if state.record is not None else ""
    now = time.time()
    for candidate in listing():
        try:
            evidence = assurance.inspect_retained(candidate.name)
        except (BackupError, OSError, ValueError):
            continue
        created = parse_utc(evidence.get("created"))
        if (not created or not 0 <= now-created.timestamp() <= BACKUP_MAX_AGE or not (evidence.get("source") == "made"
                or str(evidence.get("source", "")).startswith("daily captured "))):
            continue
        if (evidence.get("integrity") == "verified" and (not need_inventory or (
                evidence.get("inventory") == backend and evidence.get("generation") == expected))
                and (not need_enterprise or (evidence.get("enterprise") or {}).get("integrity") == "verified")
                and (not bound or (cutover and evidence["enterprise"].get("cutover_id") == cutover))):
            return
    from . import __version__
    doing = "going back" if release.parse_version(target) < release.parse_version(__version__) else "updating"
    raise release.ReleaseError("A verified backup made within 24 hours for the current database generation is required "
                               f"before {doing}: sudo spoolwarden backup create")


def database_space(target) -> None:
    """A local database has room for the migration to `target`'s newer schema, or Unready. Unknown free space (a
    database on another machine, a cluster folder that cannot be asked) is said, never refused."""
    from . import updates
    if not datastore_mode.database_authoritative():
        return
    from .enterprise.store import migrate
    current = migrate.read_schema_state()
    required = updates._target_schema_requirement(target) if current else None
    if not required or required[0] <= current[0]:
        return
    need = migrate.parse_working_space_mb(updates._target_schema_xml(target)) or DATABASE_ROOM_MB
    from .enterprise.store.repos import capacity
    try:
        free = capacity.snapshot()["pg_free"]
    except Exception:  # noqa: BLE001 - whatever stops the question, the answer is "unknown"
        free = None
    if free is None:
        print("the free space of the database could not be read (another machine, or its folder cannot be asked); "
              "not checked")
    elif free < need << 20:
        raise Unready(f"not enough free space for the database migration: {free >> 20} MB free on the database's disk, "
                      f"{need} MB needed; free some space and try again; nothing was changed")


@contextmanager
def _window():
    """The inventory's maintenance window for the block; gives its `check`. A window found lost after the block ran to
    its end only warns: the install is done, and failing now would leave it recorded as failed."""
    from .enterprise.store.inventory_repo import window

    done = False        # the block ran to its end
    try:
        with window.maintenance("update") as check:
            yield check
            done = True
    except (StoreError, moved_store.Unreachable) as exc:
        if not done:
            raise
        print(f"warning: the inventory's maintenance window ended early ({type(exc).__name__})", file=sys.stderr)


_IN_MAINTENANCE = "The inventory is in maintenance. Try again in a minute."     # another holder, or the window was lost


def ask_first(cfg, version) -> None:
    """What would refuse the update after minutes of download, asked before it with nothing held: a printer at work, a
    missing backup, no room for the program. Whatever cannot be answered here is left to `admission`."""
    try:
        work_admission.refresh(registry.peek())
        require_backup(cfg, version)
        _program_space()
    except release.ReleaseError:
        raise
    except work_admission.PrinterBusy as exc:
        raise Unready(str(exc)) from exc
    except Exception:  # noqa: BLE001 - asked again under the holds
        return


@contextmanager
def admission(cfg, version, *, older=False):
    """Gives `still_held()`, to call just before anything is stopped: ReleaseError when the writers are no longer held
    back."""
    from . import updates
    check = None        # the maintenance window's check, where the inventory is in the database
    with ExitStack() as held:
        try:
            held.enter_context(work_admission.lease(work_admission.printer_lock(), exclusive=True))
            if cfg.get("inventory_backend") == "native" and moved_store.in_database("I01"):
                check = held.enter_context(_window())    # writers finish first, then none until the end
            elif cfg.get("inventory_backend") == "native":
                database = native_db()
                datastore_mode.guard_store("I01", database)
                if not database.is_file():
                    raise release.ReleaseError("The configured native inventory database is missing")
                held.enter_context(work_admission.lease(work_admission.inventory_lock(database), exclusive=True))
                datastore_mode.guard_store("I01", database)
            work_admission.refresh(registry.peek())
            problem = site(cfg, older=older, target=version)
            if problem:
                raise release.ReleaseError(problem)
            tarball = release.verify_dir(updates.store()/version, version)
            package_space(tarball, version, updates.store())
            require_backup(cfg, version)
            database_space(version)
        except datastore_mode.DatastoreRefused as exc:
            raise release.ReleaseError(refusal_text(exc)) from exc
        except work_admission.PrinterBusy as exc:
            raise release.ReleaseError(str(exc)) from exc
        except work_admission.WorkBusy as exc:
            raise release.ReleaseError("Active managed work prevents updating") from exc
        except (OSError, ValueError, tarfile.TarError, BackupError, StoreError) as exc:
            if getattr(exc, "reason", None) == "maintenance":
                raise release.ReleaseError(_IN_MAINTENANCE) from exc
            raise release.ReleaseError("Could not verify the site's update prerequisites") from exc

        def still_held():
            # D1108: a print may have started since the holds were taken, so the printers are asked again
            try:
                printers = registry.peek()
                work_admission.refresh(printers)
                work_admission.check_idle(printers)
                if check is not None:
                    check()
            except (StoreError, moved_store.Unreachable) as exc:
                raise Unready(_IN_MAINTENANCE) from exc
            except datastore_mode.DatastoreRefused as exc:
                raise Unready(refusal_text(exc)) from exc
            except work_admission.WorkBusy as exc:
                raise Unready(str(exc)) from exc
            except (OSError, ValueError, registry.RegistryError) as exc:
                raise Unready("Could not verify that no printer is at work; nothing was changed") from exc

        yield still_held
