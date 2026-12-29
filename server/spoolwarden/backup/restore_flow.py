"""Backup restore orchestration, host-file carry-over, and pending upload state machine."""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import logging
import re
import secrets
import stat
import time
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

from .. import (backup_crypt, backup_io as bio, config, datastore_mode, datastore_status, demo, events, modules, output,
                moved_store, safe_fs)
from ..core.hooks import get_providers
from ..inventory_database import SIDECARS, verify_snapshot
from ..hub_ready import COMMAND as HUB_READY
from ..rule_journal import FILE as RULE_JOURNAL
from .archive import create, from_daily
from .policy import (
    BASE_HOST_FILES,
    DAMAGED,
    WEBHOOK_DB,
    BREAK_GLASS,
    CONFIRMED,
    ENTERPRISE_DB_DIR,
    HOST_FILES,
    HOST_FILES_GLOB,
    HOST_SPOOLS,
    JOB_UPLOAD,
    KEY_MODE,
    META_MEMBER,
    PENDING_REPORT,
    MASTER_KEY,
    MAX_PASSWORD_LEN,
    NEW,
    OLD,
    PENDING,
    PENDING_PASSWORD,
    PRE_RESTORE,
    ROOT_MFA,
    ROOT_MFA_FILES,
    UPLOAD,
    WRAPPER,
    BackupError,
    InDemo,
    NeedsPassword,
    PresentData,
    Unfit,
    _audit_restore,
    _audit_state,
    _base_host_files_kept,
    _emit_event,
    _has_data,
    _modules_here,
    _no_systemd,
    _ids,
    _own,
    _put_password_file,
    _scratch_parent,
    backups_dir,
    default_run,
    host,
    meta_db,
    password_path,
    password_set,
    read_password,
    roots,
    spoolman_db,
    native_db,
    NATIVE_MEMBER,
    write_password,
)
from .verifier import Item, Manifest, refusal, restore_database_xml, verify

log = logging.getLogger(__name__)
FAULT_POINT = "restore_after_swap"  # the one test-only fault point: fails the restore right after the folder swap
FAULT_ENV = "SPOOLWARDEN_TEST_FAULT"  # environment variable that arms it for foreground runs
FAULT_FILE = "test-fault"  # file in the settings folder that arms it for helper jobs (root-owned, not group/world-writable)
_FAULT_OWNER = 0  # the user id that must own the arming file (tests change it)
_PRESENT_WORK = ".present-data-"  # starts the name of the working folder of a copy of the present folders
_PRESENT_KEPT = "present-data-"  # starts the name of a finished copy of the present folders, in the backups folder
_copy_in = bio.copy_in
_sha256 = bio.sha256_file


def guard_native_stores(*, holder=None) -> None:
    """The database mode allows the native store (I01) and its meta file (I02); DatastoreRefused otherwise. The restore
    extension lane (W24, W42) passes the TransitionLock it holds as `holder` to restore under MIGRATING."""
    datastore_mode.guard_store("I01", native_db(), holder=holder)
    datastore_mode.guard_store("I02", meta_db(), holder=holder)


def _put_spoolman_db(zf, db_target: Path, it: Item, *, native: bool = False) -> Path | None:
    if native:
        datastore_mode.guard_store("I01", db_target)  # again at the swap (the restore entry checked first)
    mode = 0o600 if native else it.mode & 0o664
    member = NATIVE_MEMBER if native else "spoolman/spoolman.db"
    if safe_fs.supported():
        if not native:
            bio.make_dirs(db_target.parent)
        return bio.put_spoolman_db(zf, db_target, mode, new_suffix=NEW, old_suffix=OLD,
                                   token=secrets.token_hex(8), member=member)
    return bio.plain_put_spoolman_db(zf, db_target, mode, new_suffix=NEW, old_suffix=OLD, member=member)


def _put_meta(zf, meta_target: Path, it: Item) -> Path | None:
    """The archive's meta file in place of this Hub's (None when there was none)."""
    datastore_mode.guard_store("I02", meta_target)  # again at the swap
    if safe_fs.supported():
        return bio.put_spoolman_db(zf, meta_target, 0o600, new_suffix=NEW, old_suffix=OLD,
                                   token=secrets.token_hex(8), member=META_MEMBER)
    return bio.plain_put_spoolman_db(zf, meta_target, 0o600, new_suffix=NEW, old_suffix=OLD, member=META_MEMBER)


def _extract(zf, items: list[Item], target: Path, folder=None) -> None:
    for it in sorted((i for i in items if i.kind != "file"), key=lambda i: i.path.count("/") if i.path else -1):
        bio.make_dirs(target / it.path if it.path else target)
    for it in (i for i in items if i.kind == "file"):
        dst = target / it.path
        bio.make_dirs(dst.parent)
        bio.extract_member(zf, f"files/{it.root}/{it.path}", dst)
        if it.root == "var/lib/filament-kit" and it.path == WEBHOOK_DB:
            try:
                bio.disarm_restored_webhooks(dst)
            except (ValueError, bio.SqliteError) as exc:
                raise BackupError("the restored webhook settings could not be disarmed") from exc
    for it in sorted(items, key=lambda i: -i.path.count("/") if i.path else 1):
        _own(target, it, folder)


def _kit_units() -> list[str]:
    """The unit files of every module, templates left out."""
    from .. import apply
    return sorted({f for m in modules.MODULES.values() for u in m.units for f in apply._unit_files(u) if "@" not in f})


def _installed(units: Iterable[str]) -> list[str]:
    """Those of `units` this Hub has, so a stop does not name units that are not loaded; all of them where none is
    found."""
    here = {u for u in [*_kit_units(), *units] if bio.exists(Path("/etc/systemd/system", u))}
    return [u for u in units if u in here] if here else list(units)


def _stop_kit(run: Callable[[list[str]], int]) -> bool:
    """Stop every unit of every module; False when one of them is still running after the stop. A stop that names a
    unit this Hub does not have fails as well, so a failed stop is checked again with `is-active`, which answers 0
    only while one of the units is still active."""
    if _no_systemd():
        return True
    units = _installed(_kit_units())
    if run(["systemctl", "stop", *units]) == 0:
        return True
    return run(["systemctl", "is-active", "--quiet", *units]) != 0


def _apply(run: Callable[[list[str]], int]) -> int:
    """The restore's own apply, let through the hold on the audit spools that the restore itself has."""
    with bio.lend_restore_hold():
        return run([WRAPPER, "modules", "apply", "--no-pair"])


def test_fault() -> str | None:
    """The armed test-only fault point (`restore_after_swap`) or None. Armed by the environment variable, or by the file
    `test-fault` in the settings folder when it is owned by root and not group- or world-writable; anything else is
    ignored (a file with the wrong owner or mode with one log line)."""
    if bio.env(FAULT_ENV) == FAULT_POINT:
        return FAULT_POINT
    path = config.paths().etc / FAULT_FILE
    st = bio.lstat(path)
    if st is None:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != _FAULT_OWNER or st.st_mode & 0o022:
        log.warning("restore: %s ignored (it must be a plain file owned by root and not writable by group or others)", path)
        return None
    try:
        text = bio.read_bytes(path, 256).decode("utf-8", "replace")
    except OSError:
        return None
    return FAULT_POINT if text.strip() == FAULT_POINT else None


def restore_steps() -> int:
    """How many steps `restore` tells `step` about on this machine."""
    return 6 if _has_data() else 5


def _refusal_text(exc: datastore_mode.DatastoreRefused) -> str:
    """Keep the operator's recovery action without exposing the guard's path detail."""
    fields = datastore_status.refusal_fields(exc)
    text = f"{fields['message']} (reason {exc.reason}); {fields['action']}"
    if exc.reason in ("sealed_source", "cutover_row"):
        # D489: a restore of a file backup never removes a seal; only these two ways do
        text += ". A file backup is not restored over a sealed store."
        if exc.reason == "sealed_source":       # with a cutover row abandon is always refused
            text += (" While a conversion is unfinished, `sudo spoolwarden datastore migrate --abandon` returns the "
                     "Hub to its files.")
        text += (" After activation, to return to pre-cutover data, use the authorized reverse export: `sudo spoolwarden "
                 "datastore export-legacy DIR` writes this Hub's data out as files, and an older file backup restores only "
                 "on a Hub that is not on PostgreSQL")
    return text


def _last_event_id() -> int:
    try:
        return events.last_id()
    except (events.EventError, OSError) as e:
        log.warning("restore: the last event id could not be read (%s)", e)
        return 0


def _carry_event_ids(last: int) -> None:
    if last <= 0:
        return
    try:
        events.carry(last)
    except (events.EventError, OSError) as e:
        log.warning("restore: the event counter could not be carried over (%s)", e)


def _password_bytes() -> bytes | None:
    try:
        data = bio.read_bytes(password_path(), 64 * 1024)
    except OSError:
        return None
    return data if data.strip() else None


def _master_key_path() -> Path:
    return config.paths().etc / MASTER_KEY


def _master_key_bytes() -> bytes | None:
    try:
        data = bio.read_nofollow(_master_key_path())
    except OSError as e:
        log.warning("restore: the enterprise master key could not be read (%s)", e)
        return None
    return data if data.strip() else None


def _key_mode_bytes() -> bytes | None:
    try:
        data = bio.read_nofollow(config.paths().etc / KEY_MODE, max_bytes=64)
    except OSError as e:
        log.warning("restore: the enterprise key mode could not be read (%s)", e)
        return None
    return data or None


def _carry_key_mode(kept: bytes | None) -> None:
    if kept is None:
        return
    try:
        bio.write_atomic(config.paths().etc / KEY_MODE, kept, 0o600)
    except OSError as e:
        log.error("restore: could not put the enterprise key mode back (%s)", e)


def _root_mfa_bytes() -> dict[str, bytes]:
    out = {}
    for name in ROOT_MFA_FILES:
        try:
            data = bio.read_nofollow(config.paths().etc / ROOT_MFA / name)
        except OSError as e:
            log.warning("restore: the root MFA %s could not be read (%s)", name, e)
            continue
        if data:
            out[name] = data
    return out


def _carry_root_mfa(kept: dict[str, bytes]) -> None:
    if not kept:
        return
    folder = config.paths().etc / ROOT_MFA
    try:
        bio.make_dirs(folder, 0o700)
        for name, data in kept.items():
            bio.write_atomic(folder / name, data, 0o600)
        bio.chmod_folder(folder, 0o700)
    except OSError as e:
        log.error("restore: could not put the root MFA files back (%s)", e)


def _carry_master_key(m: Manifest, kept: bytes | None) -> None:
    if kept is None or any(i.root == "etc/filament-kit" and i.path == MASTER_KEY for i in m.files):
        return
    try:
        bio.write_atomic(_master_key_path(), kept, 0o640)
    except OSError as e:
        log.warning("restore: could not put the enterprise master key back (%s)", e)


def _enterprise_db_files() -> dict[str, bytes]:
    return bio.read_dir_files(config.paths().etc / ENTERPRISE_DB_DIR)


def _carry_enterprise_db(kept: dict[str, bytes], etc: Path) -> None:
    if kept:
        bio.restore_dir_files(etc / ENTERPRISE_DB_DIR, kept, dir_mode=0o700, file_mode=0o600)


class _HostFiles(NamedTuple):
    files: dict[tuple[str, str], bytes]
    spools: dict[tuple[str, str], dict[str, bytes]]


def _host_files_bytes(base_too: bool) -> _HostFiles:
    here = dict(roots())
    etc = here["etc/filament-kit"]
    names = list(HOST_FILES) + (list(BASE_HOST_FILES) if base_too else [])
    names += [
        f"enterprise/{n}" for n, _st in bio.list_regular(etc / "enterprise")
        if HOST_FILES_GLOB.fullmatch(f"enterprise/{n}")
    ]
    files: dict[tuple[str, str], bytes] = {}
    for rel in names:
        path = etc / rel
        if bio.lstat(path) is None:
            continue
        files[("etc/filament-kit", rel)] = bio.read_nofollow(path, max_bytes=16 * 2**20)
    spools = {(root, rel): bio.read_dir_files(here[root] / rel) for root, rel in HOST_SPOOLS if root in here}
    return _HostFiles(files, spools)


def _carry_host_files(m: Manifest, kept: _HostFiles) -> bool:
    here = dict(roots())
    restored = {(i.root, i.path) for i in m.files}
    ok = True
    for (root, rel), data in sorted(kept.files.items()):
        if (root, rel) in restored:
            continue
        try:
            bio.write_atomic(here[root] / rel, data, 0o600)
        except OSError as e:
            ok = False
            log.error("restore: could not put this Hub's %s back (%s)", rel, e)
            if rel == BREAK_GLASS:
                bio.break_glass_dropped(type(e).__name__)
    for (root, rel), files in sorted(kept.spools.items()):
        try:
            bio.carry_dir_files(here[root] / rel, files)
        except OSError as e:
            ok = False
            log.error("restore: could not put the audit spool %s/%s back (%s)", root, rel, e)
    return ok


def _revoke_sessions() -> str:
    """End the sign-ins and seals from before the restore: "" when done, else what failed."""
    bio.remove_legacy_enterprise_sessions()
    if "enterprise" not in _modules_here():
        return ""
    from ..enterprise.store import conninfo
    if not bio.is_file(conninfo.database_xml_path()):
        return ""
    from ..enterprise import sessions
    failed: list[str] = []    # the kind of each failure; the log holds its words
    try:
        sessions.clear_seals(all_seals=True)
    except Exception as e:  # noqa: BLE001
        log.error("restore: the enterprise session seals could not be cleared (%s)", e)
        failed.append(type(e).__name__)
    try:
        sessions.revoke_all_sessions()
    except Exception as e:  # noqa: BLE001
        log.error("restore: the enterprise sessions could not be revoked (%s)", e)
        failed.append(type(e).__name__)
    return ", ".join(dict.fromkeys(failed))


def _prompt_password(ask: Callable[[str], str]) -> str:
    if ask is input:
        try:
            return bio.ask_hidden("Password of this backup: ")
        except (EOFError, OSError, RuntimeError):
            return ""
    try:
        return ask("Password of this backup: ")
    except (EOFError, OSError, RuntimeError):
        return ""


def _open_encrypted_for_restore(
    enc_path: Path,
    dec_dir: Path,
    *,
    password: str | None = None,
    password_file: Path | None = None,
    yes: bool = False,
    ask: Callable[[str], str] = input,
    job_password: str | None = None,
) -> tuple[Path, str]:
    candidates: list[str] = []
    if password is not None:
        candidates.append(password)
    if job_password:
        candidates.append(job_password)
    if password_file is not None:
        try:
            candidates.append(bio.read_named_file(Path(password_file)).decode("utf-8").rstrip("\r\n"))
        except FileNotFoundError:
            raise backup_crypt.WrongPasswordOrDamaged(
                f"The password file {password_file} does not exist. Nothing was changed.") from None
        except (OSError, UnicodeDecodeError):
            raise backup_crypt.WrongPasswordOrDamaged() from None
    given = password is not None or bool(job_password) or password_file is not None
    stored = read_password()
    if stored is not None and not given:    # a password the owner gave is the only one tried
        candidates.append(stored)

    dec_zip = dec_dir / "backup.zip"
    for cand in candidates:
        if not cand:
            continue
        try:
            bio.decrypt_file(enc_path, dec_zip, cand)
            return dec_zip, cand
        except backup_crypt.WrongPasswordOrDamaged:
            continue

    if not yes and password is None and password_file is None:
        entered = _prompt_password(ask)
        if entered:
            bio.decrypt_file(enc_path, dec_zip, entered)
            return dec_zip, entered

    if given and stored is not None and stored not in candidates:
        raise backup_crypt.WrongPasswordOrDamaged(
            f"{backup_crypt.WRONG_MESSAGE.removesuffix(' Nothing was changed.')} Only the password you gave was tried. "
            "This Hub has a saved backup password: run the restore without giving one to use it. Nothing was changed.")
    raise backup_crypt.WrongPasswordOrDamaged()


def _from_nightly(path: Path, folder: Path) -> Path:
    """`path` (opened already) as a backup zip: a nightly file is converted in the root-only folder `folder`, as the
    Download button converts it; any other file is `path` itself. BackupError when it cannot be converted."""
    if not bio.starts_gzip(path):
        return path
    converted = folder / "nightly.zip"
    try:
        with bio.create_excl(converted) as fh:
            from_daily(path, fh)
    except OSError as e:
        raise BackupError(f"the nightly backup cannot be converted ({e.strerror or type(e).__name__})") from None
    except (bio.TarError, *DAMAGED) as e:
        raise BackupError(f"the nightly backup cannot be read ({type(e).__name__})") from None
    return converted


def _present_data_damaged(copy: Path, work: Path) -> bool:
    """Whether a database in `copy` (the present folders as they are) is missing or damaged. Each one is looked at in a
    further copy in `work`, so what is kept stays as it was."""
    wanted: list[tuple[Path, bool]] = []    # (the database, whether it is the inventory itself, which must be there)
    if config.load().get("inventory_backend") == "native" and not moved_store.in_database("I01"):
        wanted += [(native_db(), True), (meta_db(), False)]
    wanted.append((config.paths().state / WEBHOOK_DB, False))
    for number, (db, inventory) in enumerate(wanted):
        kept = bio.as_is_place(copy, db)
        st = bio.lstat(kept)
        if st is None or not stat.S_ISREG(st.st_mode):
            if inventory or st is not None:
                return True
            continue
        look = work / f"look-{number}.db"
        for suffix in ("", *SIDECARS):
            side = bio.lstat(kept.with_name(kept.name + suffix))
            if side is not None and stat.S_ISREG(side.st_mode):
                _copy_in(kept.with_name(kept.name + suffix), look.with_name(look.name + suffix))
        try:
            with closing(bio.sqlite_scratch(look)) as conn:
                if inventory:
                    verify_snapshot(conn)
                elif conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    return True
        except (ValueError, bio.SqliteError):
            return True
    return False


def _keep_as_is(folders: list[Path]) -> Path | None:
    """When the present data is damaged or missing, so that no backup of it can be made: the present folders copied as
    they are into a new root-only folder in the backups folder, and that folder. None when the data is sound (the backup
    failed for another reason). OSError when the copy fails, or a database is reached through a link: the copy would
    hold the link only."""
    bio.refuse_linked_data([native_db(), meta_db(), config.paths().state / WEBHOOK_DB])
    parent = backups_dir()
    bio.make_dirs(parent, 0o700)
    with bio.owned_scratch_dir(parent, _PRESENT_WORK) as work:
        copy = work / "copy"
        # as a normal backup: without the password and the master key, which the restore itself keeps, and without
        # the web unit's key and the root helper's session seals
        enterprise = config.paths().etc / "enterprise"
        bio.copy_as_is(folders, copy, skip=parent, secrets=(
            password_path(), _master_key_path(), enterprise / "web.key", enterprise / "session_seals.xml"))
        if not _present_data_damaged(copy, work):
            return None
        kept = parent / f"{_PRESENT_KEPT}{time.strftime('%Y%m%d-%H%M%S')}-{work.name[-4:]}"
        bio.finish_as_is(copy, kept)
    return kept


def _mount_refusal(folders: list[Path]) -> str:
    """Why a restore cannot start where a folder it replaces is a mount of its own, and the steps that work."""
    named = " and ".join(str(f) for f in folders)
    from ..inventory_backends import NATIVE_UNIT
    units = sorted({*_kit_units(), NATIVE_UNIT})
    units = " ".join([u for u in units if bio.exists(Path("/etc/systemd/system", u))] or units)  # those this Hub has
    owners = {f: bio.folder_owner_mode(f) for f in folders}    # None: a single file mounted on its own
    files = [f for f in folders if owners[f] is None]
    unmount = " && ".join(      # a file's content is carried over before its mount goes
        f"sudo cp -p {f} {f}.mounted && sudo umount {f} && sudo mv {f}.mounted {f}" if f in files else f"sudo umount {f}"
        for f in reversed(folders))
    made = " && ".join(  # the folder under the mount is root's: the new one is to be owned as the mounted one is
        f"sudo install -d -m {mode:o} -o {uid} -g {gid} {f}"
        for f in folders if f not in files for uid, gid, mode in [owners[f]])
    return (
        f"{named}: mounted on its own (a separate disk or a bind mount). A restore replaces the whole folder around it, "
        "which cannot be done with a mount at or inside it. Nothing was changed. Do this:"
        f"\n  1. Stop the Hub: sudo systemctl stop {units}"
        f"\n  2. Unmount: {unmount}\n     Then comment its line out in /etc/fstab: sudo nano /etc/fstab"
        f"\n  3. " + (f"Make the plain folder with the owner and the rights it has now: {made}" if made
                       else "Nothing to make: the file is in place") +
        "\n  4. Run this restore again"
        "\n  5. Stop the Hub again (step 1). Mount the disk somewhere else, move its old content aside and copy the "
        "restored folder onto it: sudo cp -a FOLDER/. DISK/" + (" (a single file: sudo cp -a FILE DISKFILE)" if files else "") +
        "\n  6. Put the line back in /etc/fstab, mount it, and start the Hub: sudo spoolwarden features apply"
    )


def _take_job_password(zip_path: Path) -> str | None:
    folder = backups_dir()
    if not JOB_UPLOAD.fullmatch(zip_path.name) or not bio.same_folder(zip_path.parent, folder):
        return None
    data = bio.take_note(folder, zip_path.name + ".password", 4 * MAX_PASSWORD_LEN + 16)
    if data is None:
        return None
    try:
        return data.decode("utf-8") or None
    except UnicodeDecodeError:
        return None


def _import_note(zip_path: Path):
    """The import report the console showed for this job upload (a note beside it), or None."""
    from ..inventory_migration import parse_report

    folder = backups_dir()
    if not JOB_UPLOAD.fullmatch(zip_path.name) or not bio.same_folder(zip_path.parent, folder):
        return None
    data = bio.take_note(folder, zip_path.name + ".import.xml", 1 << 20)
    if data is None:
        return None
    return parse_report(data, bad=False)


def convert_spoolman_archive(work_zip: Path, scratch: Path):
    """A native archive made from the Spoolman archive `work_zip` (verified, not encrypted), and its ImportReport.
    A pure function of the file: no network, name lookup or printer is touched, so one file always gives one report.
    The converted zip is written in `scratch`: config rewritten (native backend, no Spoolman module, both URL keys
    7913, no listener setting), the Spoolman database replaced by the native store and the meta file, and a manifest
    written by code. Raises BackupError."""
    from ..inventory_migration import convert_archive

    return convert_archive(work_zip, scratch)


def _store_preview(m: Manifest, zip_path: Path) -> None:
    """For a Spoolman archive: convert in a scratch folder, keep its report (and show it through `import_preview`),
    delete the scratch output. Raises BackupError when the archive cannot be converted."""
    folder = backups_dir()
    bio.unlink(folder / PENDING_REPORT)
    m.import_report = None
    if m.spoolman is None:
        return
    with bio.scratch_dir(folder, ".preview-") as scratch:
        _converted, report = convert_spoolman_archive(zip_path, scratch)
    bio.write_file(folder / PENDING_REPORT, report.to_xml(), 0o600)
    m.import_report = report


def import_preview():
    """The ImportReport of the pending upload when it is a Spoolman archive (made at the check step), else None."""
    from ..inventory_migration import parse_report

    try:
        data = bio.read_bytes(backups_dir() / PENDING_REPORT, 1 << 20)
    except OSError:
        return None
    return parse_report(data, bad=None)


def _report_lines(report) -> list[str]:
    """What the screen and the typed prompt say of a Spoolman archive's import."""
    c, a = report.counts, report.anomalies
    lines = [
        "This is a backup of a Hub that used Spoolman. It is imported into the built-in inventory: "
        f"{c.vendors} vendors, {c.filaments} filaments, {c.spools} spools.",
        "The built-in inventory this Hub has now is replaced; it stays only in the backup made first.",
    ]
    if report.printers:
        lines.append(f"Printers in the backup: {', '.join(report.printers)}.")
    if a.null_initial_weight or a.used_over_initial or a.shared_nfc:
        lines.append(f"The first write will change: {len(a.null_initial_weight)} spools without an initial weight, "
                     f"{len(a.used_over_initial)} used above their initial weight, {len(a.shared_nfc)} tags on more than one spool.")
    return lines


def _finish_import(report, run, out) -> None:
    """After an import-mode restore: the listener policy from the restored registry (printers that do not resolve
    are skipped and listed), `modules apply` again, and the report with the printers still to switch."""
    from ..inventory_migration import finish_archive_import

    finish_archive_import(report, run, out)


def _guard_import_report(m: Manifest) -> None:
    if m.import_report is not None:
        m.import_report.guard_destination()


def _enterprise_refusal(work_zip: Path, m: Manifest, enterprise_on: bool) -> str:
    try:
        names = {i.root for i in m.items}
        why = bio.enterprise_restore_unfinished(
            enterprise_on, has_dump=m.enterprise_db is not None,
            swapped_roots=tuple(path for name, path in roots() if name in names),
            archive_database_xml=restore_database_xml(work_zip, m),
        )
        if not why and m.enterprise_db is not None and not enterprise_on:
            # Provisioning during apply is too late for the pre-restore access checks.
            return ("set up Enterprise on this Hub before restoring a backup that contains an Enterprise database"
                    ". If this Hub holds data: sudo spoolwarden features on enterprise, then sudo spoolwarden features "
                    "apply, then run the restore again. On a new machine or a Hub without data: do not turn Enterprise "
                    "on; restore with sudo ./install.sh --modules server,enterprise --restore BACKUP --password-file FILE "
                    "--key-file KEYFILE")
        return why
    except BackupError as e:
        return str(e)
    except datastore_mode.DatastoreRefused as e:
        return _refusal_text(e)
    except Exception as e:  # noqa: BLE001
        log.warning("restore: Enterprise destination check failed (%s)", type(e).__name__)
        return "the Enterprise database destination could not be verified; check the live database before restoring"


def _prepare_and_verify_restore(
    zip_path: Path,
    dec_dir: Path,
    *,
    password: str | None,
    password_file: Path | None,
    yes: bool,
    ask: Callable[[str], str],
    job_password: str | None,
    with_host_files: bool,
    out,
) -> tuple[Path, Manifest, str | None] | None:
    try:
        work_zip = _copy_in(zip_path, dec_dir / "restore.zip")
    except OSError as e:
        out(f"error: the backup cannot be read ({e.strerror or type(e).__name__}). Nothing was changed.")
        return None
    opened_with: str | None = None
    if bio.is_encrypted(work_zip):
        try:
            work_zip, opened_with = _open_encrypted_for_restore(
                work_zip, dec_dir, password=password, password_file=password_file,
                yes=yes, ask=ask, job_password=job_password,
            )
        except backup_crypt.WrongPasswordOrDamaged as e:
            out(f"Error: {e}")
            return None
    try:
        work_zip = _from_nightly(work_zip, dec_dir)
        m = verify(work_zip, with_host_files=with_host_files)
    except BackupError as e:
        out(f"error: {e}. Nothing was changed.")
        return None
    if m.spoolman is not None:
        # D18: a Spoolman archive is imported, never restored as it was: convert, then restore the native archive.
        shown = _import_note(zip_path)
        why = refusal(m)
        if why:
            out(f"error: {why}. Nothing was changed.")
            return None
        try:
            scratch = dec_dir / "converted"
            bio.make_dirs(scratch, 0o700)
            work_zip, report = convert_spoolman_archive(work_zip, scratch)
            m = verify(work_zip, with_host_files=with_host_files)
        except BackupError as e:
            out(f"error: {e}. Nothing was changed.")
            return None
        if shown is False or (shown is not None and not hmac.compare_digest(shown.sha256(), report.sha256())):
            out("error: the import of this backup is not the one that was shown. Check the backup again. "
                "Nothing was changed.")
            return None
        m.import_report = report
    enterprise_on = "enterprise" in _modules_here()
    has_dump = m.enterprise_db is not None
    why = refusal(m) or _enterprise_refusal(work_zip, m, enterprise_on)
    if not why and m.native_inventory:
        image = dec_dir / "check-native.db"
        try:
            with bio.open_zip(work_zip) as zf:
                bio.extract_member(zf, NATIVE_MEMBER, image)
            with closing(bio.sqlite_ro(image)) as db:
                verify_snapshot(db)
        except (OSError, ValueError, bio.SqliteError) as exc:
            why = f"the native inventory snapshot could not be verified ({exc})"
    if not why and has_dump:
        try:
            with bio.open_zip(work_zip) as zf:
                bio.extract_member(zf, "enterprise/spoolwarden.dump", dec_dir / "check.dump")
            why = bio.enterprise_restore(dec_dir / "check.dump", check_only=True)
            # An upload of the setup page is removed again, so no command can name it.
            upload = JOB_UPLOAD.fullmatch(zip_path.name) and bio.same_folder(zip_path.parent, backups_dir())
            why = bio.refusal_naming_backup(why, None if upload else zip_path)
        except Exception as e:  # noqa: BLE001
            log.warning("restore: the Enterprise database could not be checked first (%s)", type(e).__name__)
            why = f"this backup's Enterprise database could not be checked against this Hub first ({type(e).__name__})"
    if why:
        out(f"error: {why}. Nothing was changed.")
        return None
    try:
        get_providers().backup_guard.pre_restore({
            "kit": m.kit,
            "host": m.host,
            "created": m.created,
            "modules": list(m.modules),
            "with_host_files": with_host_files,
            "has_enterprise_db": m.enterprise_db is not None,
        })
    except Exception as e:  # noqa: BLE001
        out(f"error: {e}. Nothing was changed.")
        return None
    # Keep the original receipts in the verified archive for investigation. A
    # restored Hub starts planning at its current event head, even for an
    # older backup that contains pending actions for identical event IDs.
    m.items = [item for item in m.items if not (
        item.root == "var/lib/filament-kit" and
        (item.path == RULE_JOURNAL or item.path.startswith(RULE_JOURNAL + "/"))
    )]
    return work_zip, m, opened_with


# said before a restore of another machine's backup is confirmed: both Hubs would otherwise drive the same printers
OLD_HUB_LINE = ("Switch the old Hub off now and leave it off: two Hubs would both send work to the same printers, and what "
                "is written on the old one after its backup is lost.")


def _other_name_line(m: Manifest, base_kept: bool) -> str:
    """What a backup from another computer name means for the certificate and the pairing: said before the question
    and again when the data is back."""
    what = ("" if base_kept else "the Hub gets a new certificate. ")
    pair = "Pair" if what else "pair"
    return (f"The backup is from {m.host}, this machine is {host()}: {what}{pair} the phones and Slicer Sync again "
            "(Devices on the Hub page). Tag Readers set up for this Hub must be set up again.")


# said where the backup names no machine (an older release's nightly), so it may or may not be another Hub's
MAYBE_OLD_HUB_LINE = ("This backup does not say which machine made it. If it came from another Hub, switch that Hub off and "
                      "leave it off: two Hubs would both send work to the same printers, and what is written on the old one "
                      "after its backup is lost.")


def backup_line(m: Manifest) -> str:
    """Who made the backup and when, as a confirmation says it."""
    return (f"Backup made {m.created} (machine: {m.host or 'not recorded'}, "
            f"Spoolwarden version: {m.kit or 'not recorded'}):") if not (m.host and m.kit) else (
            f"Backup of {m.host} made {m.created} by Spoolwarden {m.kit}:")


def _confirm_restore_prompt(
    m: Manifest, opened_with: str | None, *, with_host_files: bool, yes: bool, ask: Callable[[str], str], out,
) -> tuple[bool, bool, bool]:
    s = m.summary()
    titles = [modules.MODULES[n].title for n in m.modules if n in modules.MODULES]
    out(
        f"{backup_line(m)}\n{s['files']} files"
        + (" and the native inventory database" if m.native_inventory else " and the Spoolman database" if m.spoolman else "")
        + f". Features: {', '.join(titles) or 'none'}."
    )
    other_host = bool(m.host) and m.host != host()
    if m.import_report is not None:
        for line in _report_lines(m.import_report):
            out(line)
    if _has_data():
        out("This replaces the spools, settings, printers and pairings on this Hub.\nWhat is here now is saved as a backup first.")
    if opened_with is not None and not password_set():
        out("This backup's password will become this Hub's backup password if none is set.")
    if m.left_out:
        out(
            f"Left out ({len(m.left_out)}): files a backup never brings back, such as a backup password or the "
            "enterprise master key (sudo spoolwarden enterprise key-import moves that one)."
        )
    base_kept = _base_host_files_kept(m.modules) and not with_host_files
    if base_kept:
        out("The Hub restarts and keeps its own setup code, certificate and database connection.")
    else:
        out("The Hub restarts, and afterwards the setup code is the one from the backup.")
    if other_host:
        out(_other_name_line(m, base_kept))
    if other_host or not m.host:
        out(OLD_HUB_LINE if m.host else MAYBE_OLD_HUB_LINE)
    if not yes:
        try:
            said = ask("Type restore to go on: ")
        except (EOFError, OSError, RuntimeError):
            said = ""
        if said.strip().lower() != "restore":
            out("Nothing changed.")
            return False, other_host, base_kept
    return True, other_host, base_kept


def _restore_slots(here, manifest, locks):
    # Admission is independent of which roots the archive contains.
    spools = dict(HOST_SPOOLS)
    names = set(spools) | {item.root for item in manifest.items}
    if not names.issubset(here) or len({here[n] for n in names}) != len(names):
        raise BackupError("ambiguous restore folders")
    slots = {name: bio._RestoreSlot(here[name], OLD, NEW, spools.get(name)) for name in sorted(names)}
    for slot in slots.values():
        slot.pin(locks)
    return slots


def _verify_slots(slots):
    for slot in slots.values():
        slot.verify()


def _recovery_locations(here):
    return " ".join(str(path.with_name(path.name + OLD)) for path in here.values())


def _leftover_advice(here) -> str:
    """Why the folders an earlier restore left stop this one, with the commands that move them out of the way; "" when
    none is there. Nothing is removed for the person: they may hold the only copy of the earlier data."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    moves = []  # one shell command for each folder that is there
    for target in here.values():
        old = target.with_name(target.name + OLD)
        for left in (old, old.with_name(old.name + ".retiring"), target.with_name(target.name + NEW)):
            if bio.lstat(left) is None:
                continue
            # a folder the Hub uses that is missing gets its earlier one back
            dest = target if left == old and bio.lstat(target) is None else f"{left}.kept-{stamp}"
            moves.append(f"\n  sudo mv {left} {dest}")
    if not moves:
        return ""
    return ("folders of an earlier restore are still here, so no restore can start. Nothing was changed. Keep them for "
            "recovery: they may hold the only copy of the data from before that restore, so move them and do not delete "
            "them. Run these commands, then restore again:" + "".join(moves))


def _swap_in_archive(
    work_zip: Path, m: Manifest, dec_dir: Path, here: dict[str, Path], folders: dict,
    run: Callable[[list[str]], int], out, fault: str | None = None, *, slots, as_is: bool = False,
) -> tuple[list[tuple[Path, Path | None]], Path, list[Path], Path | None] | None:
    swapped: list[tuple[Path, Path | None]] = []
    db_target, db_old = (native_db() if m.native_inventory else spoolman_db()), None
    meta_target, meta_old = meta_db(), None
    ent_dump: Path | None = None
    db_replaced = meta_replaced = False
    native_made = False    # the restore made the inventory service's folder: a rollback takes it away
    started = []
    set_aside: list[tuple[Path, Path]] = []    # (journal file, its name meanwhile) of a damaged store
    held = ExitStack()     # the settings' save locks, from before their folder is swapped until it stands or is back
    try:
        _guard_import_report(m)    # the backup and service stop may have taken some time
        guard_native_stores()
        why = _enterprise_refusal(work_zip, m, "enterprise" in _modules_here())
        if why:
            raise BackupError(why)
        # Both event operations belong inside the rollback boundary. A refusal must leave the old
        # Hub's keys and sessions in place and restart it, even when the folders have been swapped.
        last_event = _last_event_id()
        with bio.open_zip(work_zip) as zf:
            if m.enterprise_db is not None:
                ent_dump = dec_dir / "spoolwarden.dump"
                bio.extract_member(zf, "enterprise/spoolwarden.dump", ent_dump)
                if m.enterprise_db_xml:
                    bio.write_file(dec_dir / "spoolwarden.dump.manifest.xml", m.enterprise_db_xml, 0o600)
            for name in sorted({i.root for i in m.items}):
                target = here[name]
                _verify_slots(slots)
                slot = slots[name]
                slot.prepare()
                started.append(slot)
                new = slot.new
                _extract(zf, [i for i in m.items if i.root == name], new, folders.get(name))
                if name == "etc/filament-kit":
                    # Carry only live credentials. A read or write failure must still roll back the swap.
                    _carry_enterprise_db(_enterprise_db_files(), new)
                guard_native_stores()    # extraction can outlast a change of mode
                _verify_slots(slots)
                if name == "etc/filament-kit":
                    # A save under way ends first; one that starts after the swap waits on the new folder's own lock.
                    if slot.original is not None:    # its lock would make the missing folder, and the swap would refuse it
                        held.enter_context(config.editing())
                    held.enter_context(config.editing(new))
                slot.publish()
                swapped.append((target, slot.old if slot.previous else None))
            if fault == FAULT_POINT:
                raise BackupError(f"injected test fault: {FAULT_POINT}")
            try:
                selected_native = config.load_bootstrap().get("inventory_backend") == "native"
            except (ValueError, AttributeError, TypeError) as exc:
                raise BackupError("the restored inventory settings could not be read") from exc
            if selected_native != bool(m.native_inventory):
                raise BackupError("the restored inventory settings do not match the database in the archive")
            if as_is:
                # The journal files of a damaged or missing store (the copy as it was holds them) never stay beside
                # the restored one.
                for store in (db_target, meta_target):
                    for suffix in SIDECARS:
                        side = store.with_name(store.name + suffix)
                        if bio.lstat(side) is not None:
                            aside = side.with_name(side.name + OLD)
                            bio.replace(side, aside)
                            set_aside.append((side, aside))
            if m.native_inventory:
                if any(bio.lstat(db_target.with_name(db_target.name + suffix)) is not None
                       for suffix in ("-wal", "-shm", "-journal")):
                    raise BackupError("native inventory has unfinished SQLite journal files")
            if m.inventory:
                if selected_native:
                    native_made = bio.make_native_folder(db_target.parent, run, _ids)
                db_old = _put_spoolman_db(zf, db_target, m.inventory, native=selected_native)
                db_replaced = True
                if m.meta_inventory is not None and selected_native:
                    meta_old = _put_meta(zf, meta_target, m.meta_inventory)
                    meta_replaced = True
                elif selected_native:
                    # a native archive without a meta file (a 0.7.x Hub): this Hub's meta no longer belongs to the
                    # restored store, so it is set aside and the next start makes a fresh one
                    datastore_mode.guard_store("I02", meta_target)
                    previous = meta_target.with_name(meta_target.name + OLD)
                    bio.unlink(previous)
                    if bio.lstat(meta_target) is not None:
                        bio.replace(meta_target, previous)
                        meta_old = previous
                try:
                    bio.rotate_restored_inventory()
                except ValueError as exc:
                    raise BackupError("could not rotate the restored inventory generation") from exc
        _carry_event_ids(last_event)
    except (BackupError, datastore_mode.DatastoreRefused, safe_fs.LockWaitExpired, *bio.RESTORE_ERRORS) as e:     # a refusal at the swap rolls back too
        try:
            for slot in reversed(started):
                slot.rollback()
            _verify_slots(slots)
        except OSError:
            out("error: restore rollback is incomplete. Preserve both generations for recovery. "
                "Check the live folders and the .fk-restore-new and .retiring siblings of these locations: "
                + _recovery_locations(here))
            return None
        if db_old is not None:
            bio.replace(db_old, db_target)
        elif db_replaced:
            bio.unlink(db_target)
        if meta_old is not None:
            bio.replace(meta_old, meta_target)
        elif meta_replaced:
            bio.unlink(meta_target)
        for side, aside in set_aside:
            bio.replace(aside, side)
        if native_made:
            bio.remove_made_folder(db_target.parent)
        held.close()     # `features apply` below saves settings itself
        why = f"{type(e).__name__}: {e.strerror if isinstance(e, OSError) else e}"
        if isinstance(e, datastore_mode.DatastoreRefused):
            why = _refusal_text(e)
        if _has_data() and _apply(run) == 0:
            out(f"error: the restore stopped ({why}); what was here is back in place and running again.")
        else:
            out(
                f"error: the restore stopped ({why}); what was here is back in place. Start Spoolwarden again with: "
                "sudo spoolwarden features apply"
            )
        return None
    finally:
        held.close()
    olds = [p for p in (db_old, meta_old) if p is not None] + [aside for _side, aside in set_aside]
    return swapped, db_target, olds, ent_dump


def _keep_enterprise_dump(dump: Path) -> Path | None:
    """The backup's Enterprise database dump copied into the root-only backups folder (it is in the restore's scratch,
    which is removed when the restore ends) and sealed with the backup password when one is set; the path of the file
    that holds it, or None when it could not be kept."""
    kept = backups_dir() / f"enterprise-restore-{time.strftime('%Y%m%d-%H%M%S')}.dump"
    try:
        bio.make_dirs(kept.parent, 0o700)
        fd = bio.open_read(dump)
        try:
            bio.pin_copy(fd, kept)
        finally:
            bio.close(fd)
    except OSError as e:
        log.warning("restore: the Enterprise database dump could not be kept (%s)", e)
        return None
    sidecar = dump.with_name(dump.name + ".manifest.xml")     # an older release's dump loads only with it
    try:
        if bio.is_file(sidecar):
            fd = bio.open_read(sidecar)
            try:
                bio.pin_copy(fd, kept.with_name(kept.name + ".manifest.xml"))
            finally:
                bio.close(fd)
    except OSError as e:
        log.warning("restore: the manifest of the kept Enterprise database dump could not be kept (%s)", e)
    try:
        return bio.enterprise_seal_dump(kept)      # nothing removes this file later, so it must not stay plain
    except Exception as e:  # noqa: BLE001 - the plain file is gone then; the backup still holds the dump
        log.warning("restore: the Enterprise database dump could not be kept (%s)", e)
        return None


def _build_again(units: list[str], run: Callable[[list[str]], int]) -> None:
    """The apply started a preset build, and the stop for the database restore ended it: clear its failure, build again."""
    builds = [u for u in units if u.endswith("-build.service")]    # the preset build's (hostlayout.BUILD_UNIT)
    if builds:
        run(["systemctl", "reset-failed", *builds])
        run(["systemctl", "start", "--no-block", *builds])


def _finish_enterprise_and_services(
    m: Manifest, ent_dump: Path | None, audit_before: dict | None,
    rc: int, run: Callable[[list[str]], int], out,
) -> bool:
    if rc == 0 and ent_dump is not None and "enterprise" in _modules_here():
        hub_stop_units: list[str] = []
        hub_start_units: list[str] = []
        if not _no_systemd():
            from .. import apply
            hub_stop_units = sorted({
                f for n in m.modules if n in modules.MODULES and n != "spoolman"
                for u in modules.MODULES[n].units for f in apply._unit_files(u) if "@" not in f
            })
            hub_start_units = sorted({
                u for n in m.modules if n in modules.MODULES and n != "spoolman"
                for u in modules.MODULES[n].units if "@" not in u
            })
            if hub_stop_units:
                run(["systemctl", "stop", *_installed(hub_stop_units)])
        try:
            restored = bio.enterprise_restore(ent_dump)
        except Exception as e:  # noqa: BLE001
            out(f"error: Enterprise database restore failed ({type(e).__name__}: {e}). " + bio.enterprise_restore_next_step(e))
            _build_again(hub_stop_units, run)    # the stop above ended the preset build
            if hub_stop_units:
                out("The Hub's services are stopped. As the last step, start them with: sudo spoolwarden features apply")
            return False
        if restored and restored.note:
            out(restored.note)
        _audit_restore(audit_before)
        if not _no_systemd() and hub_start_units:
            run(["systemctl", "start", *hub_start_units])
    elif ent_dump is not None:
        _audit_restore(audit_before)
        if rc != 0:
            # The apply failed, so the database step did not run: its dump is in scratch that the restore removes. It
            # is kept, and no service is restarted over a database that is not the backup's.
            kept = _keep_enterprise_dump(ent_dump)
            if kept is not None:
                out(f"The Enterprise database of the backup was not restored; its dump is kept in {kept}. Once the "
                    f"features are set up, restore it with: sudo spoolwarden enterprise db restore {kept} (on the command "
                    "line only: with --disaster when the live database cannot be read or the restore would leave no "
                    "administrator who can sign in)")
            else:
                out("The Enterprise database of the backup was not restored, and its dump could not be kept. The "
                    "Enterprise database was not changed: restore it from the backup again once the features are set up.")
            return True
    if not _no_systemd():
        from .. import apply
        services = sorted({
            f for n in m.modules if n in modules.MODULES for u in modules.MODULES[n].units
            for f in apply._unit_files(u) if f.endswith(".service") and "@" not in f
        })
        if services:
            run(["systemctl", "try-restart", *services])
        if ent_dump is not None:
            _build_again(services, run)
    return True


def restore(
    zip_path: Path,
    *,
    yes: bool = False,
    ask: Callable[[str], str] = input,
    run: Callable[[list[str]], int] | None = None,
    out=print,
    step: Callable[[str], None] | None = None,
    password: str | None = None,
    password_file: Path | None = None,
    actor: str = "hub",
    with_host_files: bool = False,
    import_ok: bool = True,
) -> int:
    """Bring this machine to the state in the backup. 0 when the data is back and the apply worked."""
    if demo.is_on():
        out(f"Error: {demo.NOT_IN_DEMO}")
        return 1
    try:  # the native store and its meta file, before anything is read, kept or swapped
        guard_native_stores()
    except datastore_mode.DatastoreRefused as e:
        out(f"error: {_refusal_text(e)}. Nothing was changed.")
        return 1
    run = run or default_run
    step = step or (lambda _text: None)
    zip_path = Path(zip_path)
    step("Checking the backup")
    job_password = _take_job_password(zip_path)
    bio.remove_dead_scratch(_scratch_parent(), ".restore-dec-", zip_path)   # the opened backup a killed run left
    bio.remove_dead_scratch(backups_dir(), _PRESENT_WORK)    # the unfinished copy of the present folders it left
    with ExitStack() as locks, bio.scratch_dir(_scratch_parent(), ".restore-dec-") as dec_dir:
        bio.hold(dec_dir)       # in use until this run ends: what a killed run left is told apart by it
        try:
            prep = _prepare_and_verify_restore(
                zip_path, dec_dir, password=password, password_file=password_file,
                yes=yes, ask=ask, job_password=job_password, with_host_files=with_host_files, out=out,
            )
            if prep is None:
                return 1
            work_zip, m, opened_with = prep
            if m.import_report is not None and not import_ok:
                out("error: this is a backup of a Hub that used Spoolman. Run the restore again with --import to import "
                    "it. Nothing was changed.")
                return 1
            _guard_import_report(m)
        except datastore_mode.DatastoreRefused as e:
            out(f"error: {_refusal_text(e)}. Nothing was changed.")
            return 1
        # a folder that is a mount of its own cannot be swapped: said before anything is stopped or written
        here = dict(roots())
        swapped_names = {i.root for i in m.items} | {name for name, _ in HOST_SPOOLS}
        mounted = bio.mounted_folders([here[n] for n in sorted(swapped_names) if n in here])
        if mounted:
            out(f"error: {_mount_refusal(mounted)}")
            return 1
        ok, other_host, base_kept = _confirm_restore_prompt(
            m, opened_with, with_host_files=with_host_files, yes=yes, ask=ask, out=out,
        )
        if not ok:
            return output.CANCELLED
        try:
            # Pre-backup can start a service drain. Keep both spools stable until the restore unwinds.
            locks.enter_context(bio.audit_restore_guard())
        except OSError as exc:
            out(f"error: cannot exclude an audit drain during restore ({type(exc).__name__}). Retry when idle.")
            return 1
        try:
            slots = _restore_slots(here, m, locks)
        except (BackupError, OSError):
            out("error: " + (_leftover_advice(here) or (
                "unresolved or unverified restore folders. Keep the current data and earlier folders "
                "for recovery. Check these locations and their staging and retirement siblings: "
                + _recovery_locations(here))))
            return 1
        as_is = None
        if _has_data():
            step("Keeping what is here now as a backup")
            try:
                kept_pw = opened_with if "enterprise" in _modules_here() and not password_set() else None
                kept = create(prefix=PRE_RESTORE, actor=actor, password=kept_pw)
                out(f"What was here is kept in {kept}.")
            except datastore_mode.DatastoreRefused as e:
                out(f"error: {_refusal_text(e)}. Nothing was changed.")
                return 1
            except (OSError, bio.SqliteError, BackupError) as e:
                why = str(e).rstrip(".") if isinstance(e, BackupError) else type(e).__name__
                if isinstance(e, PresentData):
                    try:
                        as_is = _keep_as_is([slot.path for slot in slots.values()] + [native_db().parent])
                    except (OSError, bio.SqliteError, datastore_mode.DatastoreRefused) as failed:
                        log.warning("restore: the present folders could not be copied (%s)", failed)
                        why += f"; they could not be copied as they are either: {failed.strerror if isinstance(failed, OSError) else type(failed).__name__}"
                if as_is is None:
                    out(f"error: could not keep a backup of what is here first ({why}). Nothing was changed.")
                    return 1
                out(f"No backup of what is here could be made ({why}). The present folders are copied as they are to "
                    f"{as_is} (readable by root only), and the restore goes on.")
        audit_before = _audit_state()
        step("Stopping the services")
        # The compatibility listener is PartOf the native unit. Quiesce
        # its printer writes even when restoring a backup that uses Spoolman.
        current_bridge = config.load_bootstrap().get("native_moonraker") is not None
        if (m.native_inventory or current_bridge) and not _no_systemd():
            from ..inventory_backends import NATIVE_UNIT
            # A new machine has no such unit yet and the stop fails: only a unit that still runs cancels.
            if (_installed([NATIVE_UNIT]) and run(["systemctl", "stop", NATIVE_UNIT]) != 0
                    and run(["systemctl", "is-active", "--quiet", NATIVE_UNIT]) == 0):
                out("Could not stop the native inventory service. Restore was cancelled.")
                return 1
        if not _stop_kit(run):
            if _has_data() and _apply(run) == 0:
                out("error: the Hub's services could not be stopped; nothing was changed and the Hub is running again.")
            else:
                out("error: the Hub's services could not be stopped; nothing was changed. Start Spoolwarden again "
                    "with: sudo spoolwarden features apply")
            return 1
        fault = test_fault()      # read before the swap: the arming file is in the folder the swap replaces
        if fault == FAULT_POINT:
            out(f"warning: the test fault {FAULT_POINT} is armed: this restore will fail right after the folder swap.")
        step("Putting the backup in place")
        # The settings directory will be replaced. Preserve only the fact that
        # this host used an admission anchor; a restored value can never authorize work.
        reset_admission = (bio.exists(config.paths().etc / config.PRINT_ADMISSION_ANCHOR)
                           or "print_management" in m.modules)
        kept_password = _password_bytes()
        kept_master_key = _master_key_bytes()
        kept_key_mode = _key_mode_bytes()
        kept_root_mfa = _root_mfa_bytes()
        try:
            kept_host = _host_files_bytes(_base_host_files_kept(m.modules))
        except OSError as e:
            if _has_data() and _apply(run) == 0:
                out(f"error: this Hub's own files could not be read ({type(e).__name__}); nothing was changed and the Hub is running again.")
            else:
                out(f"error: this Hub's own files could not be read ({type(e).__name__}); nothing was changed. Start Spoolwarden again with: sudo spoolwarden features apply")
            return 1
        folders = {}
        for name, target in here.items():
            try:
                folders[name] = bio.folder_owner_mode(target)
            except OSError:
                folders[name] = None
        swapped_res = _swap_in_archive(work_zip, m, dec_dir, here, folders, run, out, fault, slots=slots,
                                       as_is=as_is is not None)
        if swapped_res is None:
            return 1
        swapped, db_target, db_olds, ent_dump = swapped_res
        try:
            _verify_slots(slots)
        except OSError:
            out('error: restore folders changed. Keep both generations for recovery: ' + _recovery_locations(here))
            return 1
        if reset_admission:
            from ..plugins.print_management import admission_anchor
            try:
                admission_anchor.rotate()
            except OSError as exc:
                out(f"Could not establish the restored admission fence ({type(exc).__name__}). Services remain stopped.")
                return 1
        _carry_master_key(m, kept_master_key)
        _carry_key_mode(kept_key_mode)
        _carry_root_mfa(kept_root_mfa)
        host_carried = _carry_host_files(m, kept_host)
        unended = _revoke_sessions()
        if unended:
            out(f"warning: sign-ins from before the restore may still be valid ({unended}). End them: "
                "sudo spoolwarden enterprise revoke-all-sessions")
        if ent_dump is None:
            _audit_restore(audit_before)
        if kept_password is not None:
            try:
                _put_password_file(kept_password)
            except OSError as e:
                log.warning("restore: could not put the backup password back (%s)", e)
        elif opened_with is not None and not password_set():
            try:
                write_password(opened_with)
            except (OSError, ValueError) as e:
                log.warning("restore: could not save backup password (%s)", e)
        if other_host and not base_kept:
            for n in ("cert.pem", "key.pem"):
                bio.unlink(config.paths().etc / n)
        if other_host:
            out(_other_name_line(m, base_kept))
        out("The data is back. Setting up the features it names (this installs their packages and may take a while)...")
        step("Starting the services")
        rc = _apply(run)
        for i in m.items:
            try:
                _own(here[i.root], i, folders.get(i.root))
            except safe_fs.Refused as e:
                log.warning("restore: %s", e)
            except OSError:
                pass
        if reset_admission and ent_dump is None and rc == 0 and "enterprise" in _modules_here():
            # A settings-only restore can select an older server. Its gate cannot
            # match the fresh host epoch while services start and the owner reconciles.
            from ..enterprise.store import StoreError, admin_ops
            try:
                with admin_ops.open_owner_connection() as conn, conn.cursor() as cur:
                    admission_anchor.prepare(cur, recover=True)
            except (OSError, StoreError) as exc:
                out(f"Admission remains fenced; guarded recovery is required ({type(exc).__name__}).")
                return 1
        if not _finish_enterprise_and_services(m, ent_dump, audit_before, rc, run, out):
            return 1
        if rc != 0:
            out("error: the data is back, but setting up the features failed. Finish with: sudo spoolwarden features apply" + "".join(f"\n  the earlier {t} is in {o}" for t, o in swapped if o is not None))
            return 1
        if not host_carried:
            out("error: the data is back, but some of this Hub's own files or audit spools could not be put back" + "".join(f"\n  the earlier {t} is in {o}" for t, o in swapped if o is not None))
            return 1
        try:
            # Prove both carries before retiring either predecessor. Repeat
            # the check at each removal while the exclusive guard is held.
            for name, slot in slots.items():
                slot.accounted(kept_host.spools.get((name, slot.spool), {}))
            for name, slot in slots.items():
                slot.finish(kept_host.spools.get((name, slot.spool), {}))
        except OSError:
            out("error: restore cleanup is incomplete. Preserve the earlier folders and any .retiring "
                "siblings for recovery: " + _recovery_locations(here))
            return 1
        for db_old in db_olds:
            bio.unlink(db_old)
        if m.import_report is not None:
            _finish_import(m.import_report, run, out)
        get_providers().backup_guard.post_restore({
            "kit": m.kit,
            "host": m.host,
            "created": m.created,
            "modules": list(m.modules),
            "actor": actor,
        })
        try:
            _emit_event("hub.restored", actor, {"backup": zip_path.name, "made_at": m.created})
        except datastore_mode.DatastoreRefused as e:
            warning = f"The hub.restored event could not be recorded. {_refusal_text(e)}"
            log.warning("restore: %s", warning)
            out(f"warning: {warning}")
        step("Checking that everything answers")
        # the restarted units need a moment: wait (bounded) for the Hub's services, API and inventory, the rows a
        # restore brings back; the whole status is shown, but a row about anything else does not fail the restore
        ready = run(HUB_READY)
        from .. import status
        with status.as_found():    # as above: the restore still holds its lock
            shown = run([WRAPPER, "status"])
        if ready != 0:
            out("error: the data is back, but the Hub's services, API or inventory do not answer yet (see above). Check "
                "it again with: sudo spoolwarden status")
            return 1
        if shown != 0:
            out("Some rows above need a look; they are not part of the restore.")
        if other_host and config.load().get("server_name") == m.host:
            out(f"The Hub keeps the backup's display name, {m.host}; this machine is {host()}.")
        out("Restored. The Hub is back.")
        return 0


def uploaded() -> Path:
    return config.paths().state / UPLOAD / "backup.zip"


def pending() -> Path:
    return backups_dir() / PENDING


def _write_pending_password(password: str) -> None:
    bio.write_file(backups_dir() / PENDING_PASSWORD, password.encode("utf-8"), 0o600)


def take_pending_password() -> str | None:
    data = bio.take_note(backups_dir(), PENDING_PASSWORD, 4 * MAX_PASSWORD_LEN + 16)
    try:
        return (data or b"").decode("utf-8") or None
    except UnicodeDecodeError:
        return None


def _verify_pending_zip(path: Path) -> Manifest:
    m = verify(path)
    why = refusal(m)
    if why:
        raise Unfit(why)
    return m


UPLOAD_REFUSED = "the uploaded backup was refused"      # begins the reason of a backup.failed that no backup caused


def _refuse_pending(e: BackupError) -> None:
    forget_pending()
    _emit_event("backup.failed", "hub", {"reason": f"{UPLOAD_REFUSED}: {e}", "nightly": "false"})


def _open_upload() -> int:
    return bio.open_read(uploaded())


def pin_upload() -> tuple[Manifest, str]:
    if demo.is_on():
        raise InDemo()
    try:
        fd = _open_upload()
    except FileNotFoundError:
        raise BackupError("no backup was uploaded on the Hub page") from None
    except OSError as e:
        raise BackupError(f"the uploaded backup cannot be opened safely ({type(e).__name__})") from None
    dest = backups_dir()
    bio.make_dirs(dest)
    out = dest / PENDING
    bio.unlink(dest / CONFIRMED)
    bio.unlink(dest / PENDING_PASSWORD)
    bio.unlink(dest / PENDING_REPORT)
    try:
        sha = bio.pin_copy(fd, out)
    except ValueError:
        raise BackupError("the upload is not a plain file") from None
    finally:
        bio.close(fd)
    if bio.is_encrypted(out):
        pwd = read_password()
        if pwd is None:
            raise NeedsPassword(sha)
        with bio.scratch_dir(dest, ".pin-dec-") as scratch:
            dec = scratch / "backup.zip"
            try:
                bio.decrypt_file(out, dec, pwd)
            except backup_crypt.WrongPasswordOrDamaged:
                raise NeedsPassword(sha) from None
            try:
                m = _verify_pending_zip(dec)
                _store_preview(m, dec)
            except BackupError as e:
                _refuse_pending(e)
                raise
        _write_pending_password(pwd)
        return m, sha
    try:
        m = _verify_pending_zip(out)
        _store_preview(m, out)
    except BackupError as e:
        _refuse_pending(e)
        raise
    return m, sha


def unlock_pending(password: str) -> tuple[Manifest, str]:
    p = pending()
    if not bio.is_file(p):
        raise BackupError("upload the backup zip first")
    if not bio.is_encrypted(p):
        try:
            m = _verify_pending_zip(p)
            _store_preview(m, p)
        except BackupError as e:
            _refuse_pending(e)
            raise
        return m, _sha256(p)
    if not isinstance(password, str) or not password:
        raise backup_crypt.WrongPasswordOrDamaged()
    with bio.scratch_dir(backups_dir(), ".unlock-dec-") as scratch:
        dec = scratch / "backup.zip"
        bio.decrypt_file(p, dec, password)
        try:
            m = _verify_pending_zip(dec)
            _store_preview(m, dec)
        except BackupError as e:
            _refuse_pending(e)
            raise
    _write_pending_password(password)
    return m, _sha256(p)


def confirm_pending(sha: str) -> None:
    p = pending()
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise BackupError("upload and check the backup again (the page did not say which one it showed)")
    if not bio.is_file(p):
        raise BackupError("upload the backup zip first")
    if not hmac.compare_digest(_sha256(p), sha):
        raise BackupError("the uploaded backup is not the one that was checked; upload it again")
    bio.write_file(backups_dir() / CONFIRMED, (sha + "\n").encode("ascii"), 0o600)


def forget_pending() -> None:
    for name in (PENDING, CONFIRMED, PENDING_PASSWORD, PENDING_REPORT):
        bio.unlink(backups_dir() / name)


def take_upload() -> Path:
    p, c = pending(), backups_dir() / CONFIRMED
    try:
        want = bio.read_bytes(c, 256).decode("ascii", "replace").strip()
    except OSError:
        raise BackupError("no checked and confirmed backup is waiting; upload it on the Hub page again") from None
    if not bio.is_file(p) or not hmac.compare_digest(_sha256(p), want):
        forget_pending()
        raise BackupError("the uploaded backup changed since it was confirmed; nothing was restored")
    out = backups_dir() / f".restore-{int(time.time())}.zip"
    bio.hold(p)     # in use until this run ends: what a dead run left is told apart by it
    bio.replace(p, out)
    pw_src = backups_dir() / PENDING_PASSWORD
    if bio.is_file(pw_src):
        bio.replace(pw_src, out.with_name(out.name + ".password"))
    report_src = backups_dir() / PENDING_REPORT
    if bio.is_file(report_src):
        bio.replace(report_src, out.with_name(out.name + ".import.xml"))
    bio.unlink(c)
    return out
