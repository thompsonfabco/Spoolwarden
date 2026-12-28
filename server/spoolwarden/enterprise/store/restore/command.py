"""`spoolwarden restore` of the backup of a Hub on PostgreSQL (T08-2, plan DB-01-T08 5.2), and its --resume and
--abandon: what stands between the command line and bound_run / files. Root only."""
from __future__ import annotations

import contextlib
import functools
import logging
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .... import backup_crypt, backup_io as bio, config, datastore_mode as dm, demo, output, pairing
from ... import secrets_store
from ....apply import executor
from ....backup import policy, restore_flow, verifier
from .. import audit_spool, conninfo, conversion_freeze
from ..errors import StoreError
from ..types import DumpManifest
from . import ask, bound_run, files, key_check, leftovers, lost_key, situation
from . import journal as restore_journal
from . import load as restore_load
from .journal import Refused
from .models import _psycopg, parse_dump_manifest

log = logging.getLogger(__name__)     # what could not be asked ahead of a restore

# True once the restore's admission and account checks have been read. No setting, variable or option opens it.
RESTORE_COMMAND_OPEN = True
_NOT_FINISHED = "restoring a Hub on PostgreSQL is not finished in this release. Nothing was changed."     # while closed
NO_RESTORE_WORDS = {    # page_restore() answers that offer no restore -> the catalogue's text for each
    "closed": "settings_restore_closed", "remote": "settings_restore_remote"}
_DUMP_MEMBER = "enterprise/spoolwarden.dump"     # the database dump inside a backup
_WORD = "restore"                                # typed before a database is restored
_LOST_WORD = "without secrets"                   # typed before one is restored without its sealed secrets
CONNECT_LIMIT_S = 10      # a server that accepts and says nothing is given up on after this long
_SUPERUSER = "postgres"     # the local cluster's superuser, reached only by peer authentication of its own account


@contextlib.contextmanager
def _as_superuser_account() -> Iterator[None]:
    """Peer authentication reads the effective ids when the socket is connected: root takes them for that moment."""
    import pwd

    account, uid, gid = pwd.getpwnam(_SUPERUSER), os.geteuid(), os.getegid()
    try:
        os.setegid(account.pw_gid)
        os.seteuid(account.pw_uid)
        yield
    finally:
        os.seteuid(uid)
        os.setegid(gid)


def _require_local(cfg: Any) -> None:
    if cfg.mode != "local":
        raise Refused("remote", "this restores into the PostgreSQL server on this Hub; a remote server is restored by "
                      "its operator. Nothing was changed.")


def connect(database_name: str, autocommit: bool) -> Any:
    """bound_run.Connect: root's superuser connection to one database of the local cluster."""
    cfg = conninfo.load_config()
    _require_local(cfg)
    psycopg = _psycopg()[0]
    with _as_superuser_account():
        return psycopg.connect(host=conninfo._local_host(cfg), port=cfg.port, dbname=database_name, user=_SUPERUSER,
                               autocommit=autocommit, connect_timeout=CONNECT_LIMIT_S)


# ---------------------------------------------------------------- the command

def _require_open() -> None:
    if not RESTORE_COMMAND_OPEN:
        raise Refused("unfinished", _NOT_FINISHED)


def closed_here() -> bool:
    """A Hub on PostgreSQL while the command is closed: no backup can be restored here, so nothing offers it."""
    return not RESTORE_COMMAND_OPEN and os.name != "nt" and dm.read_mode().mode == dm.ENTERPRISE_PG


def page_restore() -> str:
    """What the setup page and the settings menu have here for the backup of a Hub on PostgreSQL: "closed"; "remote",
    its server is its operator's; "same", this Hub is on it; "new", set up for it and not on it yet; "" any other."""
    if closed_here():
        return "closed"
    if os.name == "nt" or not RESTORE_COMMAND_OPEN:
        return ""
    if dm.read_mode().mode != dm.ENTERPRISE_PG:
        try:
            return "new" if database_hub() else ""
        except OSError:
            return ""
    try:
        return "remote" if conninfo.load_config().mode != "local" else "same"
    except StoreError:
        return "same"       # the command reads it again and says what is wrong


def page_refusal(found: verifier.Manifest) -> tuple[str, str]:
    """For the setup page's helper (root): why the restore of this checked backup is not offered or would be refused
    here, so that it is said before the typed word and the stop. (catalogue key, ""), or ("", the reason in the command's
    words), or ("", "") when nothing known is against it. What cannot be asked here is left to the command."""
    if os.name == "nt":
        return "", ""
    held = dm.restore_held_text()
    if held:
        return "", held
    manifest = _manifest(found)
    on_pg = dm.read_mode().mode == dm.ENTERPRISE_PG
    if manifest is None:
        return ("settings_restore_pg_older" if on_pg else ""), ""
    if not database_hub():
        return "settings_restore_pg_data", ""
    try:
        if conninfo.load_config().mode != "local":
            return "settings_restore_remote", ""
        why = restore_load.newer_schema(manifest)
        if why:
            return "", f"{why}. Nothing was changed."
        record = dm.read_mode().record
        if on_pg and record is not None and _other_installation(manifest, record):
            return "settings_restore_pg_other", ""
        try:
            key_check.check_key(manifest)
        except Refused:
            return "settings_restore_pg_key", ""
        try:
            _refuse_before_the_stop(manifest, new_machine=not on_pg)
        except Refused as e:
            known = {"kept": "settings_restore_pg_kept", "data": "settings_restore_pg_data"}.get(e.code)
            return (known, "") if known else ("", e.message)
    except Exception as e:  # noqa: BLE001 - the command asks each of these again and says what is wrong
        log.warning("restore: this backup could not be checked ahead (%s)", type(e).__name__)
    return ("" if on_pg else "settings_restore_pg_command"), ""


def _other_installation(manifest: DumpManifest, record: dm.Record) -> bool:
    return str(manifest.cutover_id).replace("-", "") != record.cutover_id.replace("-", "")


def _refuse_before_the_stop(manifest: DumpManifest, *, new_machine: bool) -> None:
    """What the steps would refuse only after the typed word and the stopped services, asked before both; the steps
    ask it again. What cannot be asked yet is left to them."""
    try:
        bound_run._none_unfinished()
        if new_machine:
            files._admit_new(manifest, dm.read_mode())
        live = conninfo.load_config().dbname if new_machine else dm.read_mode().record.database_name
        _refuse_taken_names(live)
    except Refused:
        raise
    except Exception as e:  # noqa: BLE001 - the steps ask again and say what is wrong
        log.warning("restore: this backup could not be checked before the stop (%s)", type(e).__name__)


def _refuse_taken_names(live: str) -> None:
    """bound_run.refuse_taken_names, also from the page's helper, which cannot connect itself."""
    if ask.can_ask_here():
        with contextlib.closing(connect("postgres", True)) as admin:
            bound_run.refuse_taken_names(admin, live)
        return
    found = ask.ask(ask.NAMES, live)
    if found is None:
        log.warning("restore: the database names could not be asked before the stop")
    elif found["code"]:
        raise Refused(found["code"], found["message"])


def _present(path: Path) -> bool:
    """Whether anything is at `path`. Only "no such file" is an answer of no: every other error is the caller's."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _key_file_refusal() -> str:
    """Why `install.sh --key-file` is not accepted here; "" when it is. The import replaces the master key, so it is
    for a machine bound to no database and holding nothing sealed under a key of its own."""
    if not RESTORE_COMMAND_OPEN:
        return _NOT_FINISHED
    state = dm.read_mode()
    record = state.record
    if record is None:
        if state.reason != "record_missing":
            return "it cannot be told whether this Hub is bound to a database"
    elif record.mode not in dm.FILE_MODES or record.cutover_id or record.system_identifier:
        return "this Hub is bound to a database"
    way_on = "; to restore here, run `spoolwarden enterprise key-import FILE`, then restore"   # after a failed try
    if _present(conninfo.database_xml_path()):
        return "this Hub has an Enterprise database already" + way_on
    keys = (secrets_store._master_key_path(), secrets_store._new_master_key_path(), secrets_store.credential_path())
    if os.environ.get("SPOOLWARDEN_SECRETS_KEY", "").strip() or any(_present(path) for path in keys):
        return "this Hub has a master key of its own, and secrets may be sealed under it" + way_on
    return ""


def check_key_file() -> int:
    """For install.sh, before the set-up: 0 when --key-file is accepted, else 1 with the reason printed."""
    try:
        why = _key_file_refusal()
    except Exception as e:  # noqa: BLE001 - what cannot be determined is refused
        why = f"this Hub could not be examined ({type(e).__name__})"
    if why:
        print(f"--key-file: {why}")
    return 1 if why else 0


def database_hub() -> bool:
    """Whether a backup restored here may be a database restore: a Hub on PostgreSQL, or a new one set up for it."""
    if os.name == "nt":
        return False
    state = dm.read_mode()
    if state.mode == dm.ENTERPRISE_PG:
        return True
    record = state.record
    return (record is not None and state.mode == dm.LEGACY_SPLIT and not record.cutover_id
            and conninfo.database_xml_path().is_file())


def _manifest(found: verifier.Manifest) -> DumpManifest | None:
    """The dump manifest of the backup of a Hub on PostgreSQL; None for any other backup."""
    if found.enterprise_db is None or not found.enterprise_db_xml:
        return None
    manifest = parse_dump_manifest(bio.parse_xml(found.enterprise_db_xml))
    return manifest if manifest.mode == dm.ENTERPRISE_PG else None


def _start_services(run: Callable[[list[str]], int], out) -> bool:
    """Start the Hub's services again, unless a restore is left unfinished. False when they did not start."""
    if os.path.lexists(restore_journal.path()):
        out(f"The Hub's services stay stopped until the restore is finished or taken back. {situation.advice()}.")
        return True
    was = os.environ.get(executor.NO_FRESH_ACTIVATION)
    os.environ[executor.NO_FRESH_ACTIVATION] = "1"      # a new Hub whose restore failed stays ready for the next one
    try:
        if run([policy.WRAPPER, "modules", "apply", "--no-pair"]) == 0:
            return True
    finally:
        if was is None:
            os.environ.pop(executor.NO_FRESH_ACTIVATION, None)
        else:
            os.environ[executor.NO_FRESH_ACTIVATION] = was
    out("warning: the Hub's services could not be started again: sudo spoolwarden features apply")
    return False


def _with_services_stopped(step: Callable[[], list[str] | None], run: Callable[[list[str]], int] | None, out) -> int:
    """`step` with the Hub's services stopped, and its lines printed. 0 when both it and the start afterwards worked."""
    run = run or policy.default_run
    started, lost = False, []
    with audit_spool.restore_marked():
        try:
            still = dm.stop_units(dm.freeze_units(), conversion_freeze._systemctl, conversion_freeze._is_active)
            if still:
                raise Refused("services", f"the Hub's services could not be stopped ({', '.join(still)}); nothing was "
                              "changed.")
            for line in step() or ():
                out(line)
                if line.startswith(lost_key.CODES_LOST):
                    lost.append(line)
        except _failures() as e:
            # said now, and again by `_reported` after the start's many lines, so that the reason is the last thing
            out(f"error: {_why(e)}")
            raise
        finally:
            sys.stdout.flush()
            started = _start_services(run, out)
            if sys.exc_info()[0] is not None:
                out("")
                sys.stdout.flush()      # the reason goes to the error stream and must not overtake what is above
    for line in lost:       # again after the start's many lines, so it is not buried
        out(line)
    return 0 if started else 1


def _database_errors() -> tuple[type[BaseException], ...]:
    """psycopg's base error; nothing on a Hub without the Enterprise packages, where none can be raised."""
    try:
        return (_psycopg()[0].Error,)
    except ImportError:
        return ()


def _unfinished_note() -> str:
    """The way on, added to a failure that left a journal behind."""
    try:
        if restore_journal.load() is None:
            return ""
    except Refused:
        pass    # a damaged journal: the facts say the way on
    return f" The restore is unfinished. {situation.advice()}."


def _failures() -> tuple[type[BaseException], ...]:
    """What `_why` has words for."""
    return (Refused, dm.TransitionBusy, StoreError, conversion_freeze.Interrupted, conversion_freeze.FreezeRefused,
            subprocess.TimeoutExpired, OSError, KeyError, *_database_errors())


def _why(e: BaseException) -> str:
    """The reason of one of `_failures`, for the owner."""
    if isinstance(e, Refused):
        return e.message
    if isinstance(e, dm.TransitionBusy):
        return "another restore or database command is running: wait for it to end. Nothing was changed."
    if isinstance(e, StoreError):
        return f"{e}"
    if isinstance(e, conversion_freeze.Interrupted):
        return f"the restore was stopped ({e})."
    if isinstance(e, conversion_freeze.FreezeRefused):     # a damaged conversion run file
        return f"{e.message}.{_unfinished_note()}"
    if isinstance(e, subprocess.TimeoutExpired):
        return f"a program the restore needs did not finish in time.{_unfinished_note()}"
    if isinstance(e, OSError):
        return (f"a file or program the restore needs could not be used ({e.strerror or type(e).__name__})."
                f"{_unfinished_note()}")
    if isinstance(e, KeyError):     # getpwnam: there is no postgres account here
        return f"something the restore needs is missing ({e.args[0] if e.args else e}).{_unfinished_note()}"
    first = str(e).strip().split("\n")[0] or type(e).__name__
    return f"the database could not be used ({first}).{_unfinished_note()}"


def _reported(action: Callable[[], int], out) -> int:
    """`action`, its refusals and a stop signal told to the owner."""
    try:
        with conversion_freeze._handled(conversion_freeze._interrupt):      # decrypted copies are removed on a stop
            return action()
    except _failures() as e:
        out(f"error: {_why(e)}")
    return 1


def _certificate_lines() -> list[str]:
    """A new machine keeps its own certificate (D547): said before the confirmation and again when the restore ends."""
    try:
        fp = pairing.fingerprint((config.paths().etc / "cert.pem").read_bytes())
    except (OSError, ValueError):
        shown = ["  it could not be read here: `sudo spoolwarden certificate` shows it"]
    else:
        groups = [fp[i:i + 4] for i in range(0, len(fp), 4)]
        shown = ["  " + " ".join(groups[i:i + 8]) for i in range(0, len(groups), 8)]
    return ["This machine has its own certificate; the backup's is not restored.",
            "Paired devices will notice the change and must be paired again. Compare this fingerprint on each device "
            "before you trust the certificate:", *shown]


DISASTER_KEYS_LINE = "Every service-account key and the SCIM token are invalidated and must be issued again."  # also `rebind`'s
_DISASTER_LINES = (                                 # said before a --disaster restore is confirmed
    "DISASTER MODE. It skips the never-wider rules: accounts, credentials, service accounts, roles and policy come "
    "back as the backup has them.",
    DISASTER_KEYS_LINE,
    "Accounts, paired devices, readers, connector tokens, the inventory client list and phone notification "
    "subscriptions come back as the backup had them: remove again any you removed since that backup.",
    "Inventory changes still waiting to be sent are not sent.",
    "All active sessions will end.")
_HOST_FILES_LINE = (                               # shown before confirming --with-host-files (F48)
    "This replaces this Hub's host-bound files with those the backup holds: the certificate and its key (cert.pem, "
    "key.pem), the setup code, the setup lockout, the trusted computers, the certificate request keys and the mTLS "
    "files. The database settings (database.xml) stay as they are.")


def _password_lines(opened_with: str | None) -> list[str]:
    """Said when the restore ends on a Hub that refuses every backup for want of a password, a new machine: the one that
    opened this backup is kept, as a restore of a Hub not on PostgreSQL does."""
    if not policy.backups_stalled():
        return []
    if opened_with is not None:
        try:
            policy.write_password(opened_with)
        except (OSError, ValueError):
            pass
        else:
            return ["This backup's password is now this Hub's backup password."]
    return ["No backup password is set on this Hub, so every backup is refused until one is set: "
            "sudo spoolwarden backup password"]


def _confirmed(manifest: DumpManifest, found: verifier.Manifest, *, yes: bool, lost: bool,
               ask: Callable[[str], str], out, sign_in: list[str] | None = None,
               certificate: list[str] | tuple[str, ...] = (), disaster: bool = False,
               with_host_files: bool = False) -> bool:
    out(f"{restore_flow.backup_line(found)}\n"
        f"{found.summary()['files']} files and the Enterprise database.")
    out("This replaces the database and the files of this Hub. The database from before is kept beside it.")
    if with_host_files:
        out(_HOST_FILES_LINE)
    if lost:
        kinds = key_check.lost_kinds(manifest)
        out("Restored without its sealed secrets, set these up again afterwards:" if kinds
            else "The backup holds no sealed secrets.")
        for kind in kinds:
            out(f"  {kind}")
        for line in sign_in or ():
            out(line)
    for line in certificate:
        out(line)
    for line in _DISASTER_LINES if disaster else ():
        out(line)
    if not lost and not disaster and yes:       # --yes never answers for a disaster restore
        return True
    word = _LOST_WORD if lost else _WORD       # the lost key is confirmed by hand, whatever --yes says
    try:
        return ask(f"Type {word} to go on: ").strip().lower() == word
    except EOFError:
        return False


def restore(zip_path: Path, *, yes: bool, ask: Callable[[str], str], out, password_file: Path | None = None,
            with_host_files: bool = False, without_sealed_secrets: bool = False,
            disaster: bool = False, run: Callable[[list[str]], int] | None = None) -> tuple[int | None, str | None]:
    """(exit code, None) for the backup of a Hub on PostgreSQL. (None, the password that opened it, or None) for any
    other backup, which `backup.restore` takes."""
    other: list[str | None] = []

    def not_ours(opened_with: str | None) -> int:
        held = dm.restore_held_text() if disaster or without_sealed_secrets else ""
        if held:
            raise Refused("journal", f"{held}. Nothing was changed.")
        if without_sealed_secrets:
            raise Refused("option", "--without-sealed-secrets is for the backup of a Hub on PostgreSQL only; nothing "
                          "was changed.")
        if disaster:
            raise Refused("option", "--disaster is for the backup of a Hub on PostgreSQL only; nothing was changed.")
        other.append(opened_with)
        return 0

    def action() -> int:
        if demo.is_on() or not database_hub():
            return not_ours(None)
        with leftovers.keeping(zip_path):
            leftovers.remove()
        with leftovers.work_folder() as work:
            opened_with = None
            job_password = restore_flow._take_job_password(Path(zip_path))
            try:
                archive = restore_flow._copy_in(Path(zip_path), work / "in.zip")
                if bio.is_encrypted(archive):
                    archive, opened_with = restore_flow._open_encrypted_for_restore(
                        archive, work, password_file=password_file, yes=yes, ask=ask, job_password=job_password)
                archive = restore_flow._from_nightly(archive, work)
                found = verifier.verify(archive, with_host_files=with_host_files)
            except OSError as e:
                raise Refused("archive", f"the backup cannot be read ({e.strerror or type(e).__name__}). Nothing was "
                              "changed.") from None
            except (backup_crypt.WrongPasswordOrDamaged, policy.BackupError) as e:
                said = str(e).removesuffix(" Nothing was changed.").rstrip(".")      # it may say so itself
                raise Refused("archive", f"{said}. Nothing was changed.") from None
            manifest = _manifest(found)
            if manifest is None:
                return not_ours(opened_with)
            _require_open()
            # told before the preflight: a remote server's lock limit is nothing to ask its administrator about
            _require_local(conninfo.load_config())
            why = verifier.refusal(found) or restore_load.newer_schema(manifest)
            if why:
                raise Refused("release", f"{why}. Nothing was changed.")
            bound = dm.read_mode()      # said before a key is asked for or anything is confirmed
            if (bound.mode == dm.ENTERPRISE_PG and bound.record is not None
                    and _other_installation(manifest, bound.record)):
                raise Refused("binding", bound_run.OTHER_INSTALLATION)
            if with_host_files:
                files.require_host_files(archive, found)      # before anything is stopped
            os.replace(archive, work / files.ARCHIVE)
            dump_file = work / "database.dump"
            with bio.open_zip(work / files.ARCHIVE) as zf:
                bio.extract_member(zf, _DUMP_MEMBER, dump_file)
            with key_check.without_sealed_secrets() if without_sealed_secrets else contextlib.nullcontext():
                key_check.check_key(manifest)       # before anything is stopped or written
                # who can sign in afterwards, read from the dump before the owner is asked
                sign_in = (lost_key.report(lost_key.dump_rows(dump_file, manifest)) if without_sealed_secrets
                           else [])
                new_machine = dm.read_mode().mode != dm.ENTERPRISE_PG
                if disaster and new_machine:
                    raise Refused("option", "--disaster is for a Hub on PostgreSQL restoring its own backup; a new "
                                  "machine has no live accounts to keep to. Nothing was changed.")
                _refuse_before_the_stop(manifest, new_machine=new_machine)
                certificate = _certificate_lines() if new_machine and not with_host_files else []
                if not _confirmed(manifest, found, yes=yes, lost=without_sealed_secrets, ask=ask, out=out,
                                  sign_in=sign_in, disaster=disaster,
                                  certificate=([restore_flow.OLD_HUB_LINE if found.host else restore_flow.MAYBE_OLD_HUB_LINE,
                                                files.NEW_MACHINE_LINE, *certificate] if new_machine
                                               else certificate),
                                  with_host_files=with_host_files):
                    out("Nothing changed.")
                    return output.CANCELLED
                call = files.restore_new if new_machine else bound_run.start
                if disaster:
                    call = functools.partial(call, disaster=True)
                if with_host_files:
                    call = functools.partial(call, with_host_files=True)
                return _with_services_stopped(
                    lambda: [*_naming_file(functools.partial(call, connect, dump_file, manifest, work), zip_path),
                             *sign_in, *certificate, *_password_lines(opened_with)], run, out)

    rc = _reported(action, out)
    return (None, other[0]) if other and rc == 0 else (rc, None)


def _naming_file(call: Callable[[], list[str]], zip_path: Path) -> list[str]:
    """`call()`; a refusal that names a command with FILE names this backup, unless it is the setup page's upload,
    which is removed again."""
    try:
        return call()
    except Refused as e:
        said = str(e)
        if " restore FILE " not in said or policy.JOB_UPLOAD.fullmatch(Path(zip_path).name):
            raise
        raise Refused(e.code, said.replace(" FILE ", f" {shlex.quote(str(zip_path))} ")) from None


def _unfinished_restore() -> None:
    """Before the services are stopped: with nothing unfinished they are left running."""
    _require_open()
    if not os.path.lexists(restore_journal.path()) and situation.decide_now(connect).none:
        raise Refused("journal", "no restore is unfinished. Nothing was changed.")


def _step(word: str, run_word: Callable[[], list[str]]) -> Callable[[], list[str]]:
    """The word, after the facts allow it and a lost note is written again."""
    def step() -> list[str]:
        with dm.transition_lock():
            said, ended = situation.make_ready(connect, word)
        return said if ended else [*said, *run_word()]

    return step


def resume(*, out, run: Callable[[list[str]], int] | None = None) -> int:
    """`restore --resume`: finish a restore that stopped after its load."""
    def action() -> int:
        leftovers.remove()          # what a killed run of a backup zip left, with nothing unfinished too
        _unfinished_restore()

        def forward() -> list[str]:
            journal = restore_journal.load()
            certificate = (_certificate_lines() if files.is_new_machine(journal) and not journal.host_files else [])
            return [*bound_run.resume(connect), *certificate, *_password_lines(None)]

        rc = _with_services_stopped(_step(situation.RESUME, forward), run, out)
        leftovers.remove()          # the folder of the run that was stopped, now that nothing resumes it
        return rc

    return _reported(action, out)


def drop_kept(*, yes: bool, out) -> int:
    """`restore --drop-kept`: works while the restore itself is still closed."""
    from . import kept

    return _reported(lambda: kept.drop(connect, yes=yes, out=out), out)


def abandon(*, out, run: Callable[[list[str]], int] | None = None) -> int:
    """`restore --abandon`: back to what was here before the restore."""
    def action() -> int:
        leftovers.remove()
        _unfinished_restore()

        def back() -> list[str]:
            newer = bound_run.abandon(connect)
            if newer:
                return ["The restore was abandoned: the Hub is as it was before, except for the following.", *newer]
            return ["The restore was abandoned: the Hub is as it was before."]

        rc = _with_services_stopped(_step(situation.ABANDON, back), run, out)
        leftovers.remove()
        return rc

    return _reported(action, out)
