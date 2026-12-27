"""Read-only update checks and atomic leases held across verified installation."""
from __future__ import annotations

import shutil
import sys
import tarfile
import time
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
    raise release.ReleaseError("A verified backup made within 24 hours for the current database generation is required before updating")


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
        except datastore_mode.DatastoreRefused as exc:
            raise release.ReleaseError(refusal_text(exc)) from exc
        except work_admission.WorkBusy as exc:
            raise release.ReleaseError("Active managed work prevents updating") from exc
        except (OSError, ValueError, tarfile.TarError, BackupError, StoreError) as exc:
            if getattr(exc, "reason", None) == "maintenance":
                raise release.ReleaseError(_IN_MAINTENANCE) from exc
            raise release.ReleaseError("Could not verify the site's update prerequisites") from exc

        def still_held():
            try:
                if check is not None:
                    check()
            except (StoreError, moved_store.Unreachable) as exc:
                raise release.ReleaseError(_IN_MAINTENANCE) from exc

        yield still_held
