"""`enterprise db restore ZIP`: the Enterprise database of the backup of a Hub not on PostgreSQL, taken out into a
root-only folder that is removed again."""
from __future__ import annotations

import contextlib
import shlex
from collections.abc import Callable, Iterator
from pathlib import Path

from .... import backup_crypt, backup_io as bio
from ....backup import restore_flow, verifier
from ..errors import StoreError
from . import command, leftovers
from .journal import Refused
from .models import manifest_sidecar_path

_DUMP_MEMBER = "enterprise/spoolwarden.dump"     # the database dump inside a backup


def is_backup(path: Path) -> bool:
    """A backup zip and not a database dump: by its name (an encrypted or damaged one) or its first bytes."""
    if path.name.lower().endswith((".zip", ".zip.enc", ".tar.gz", ".tar.gz.enc")):     # a nightly file too
        return True
    try:
        with open(path, "rb") as fh:
            return fh.read(4).startswith((b"PK\x03\x04", b"\x1f\x8b"))
    except OSError:
        return False        # the restore of a dump says what is wrong with the file


@contextlib.contextmanager
def dump_of(zip_path: Path, *, password_file: Path | None, yes: bool, ask: Callable[[str], str]) -> Iterator[Path]:
    """The dump of the backup `zip_path`, its manifest beside it, after the backup was checked as `restore` checks it.
    StoreError when it cannot be opened or is not one this command restores."""
    named = shlex.quote(str(zip_path))
    leftovers.remove_work_folders()      # what a killed run left
    with contextlib.ExitStack() as stack:
        try:
            work = stack.enter_context(leftovers.work_folder(leftovers.DEC_PREFIX))
        except Refused as e:
            raise StoreError(str(e)) from None
        dump = work / "spoolwarden.dump"
        try:
            archive = restore_flow._copy_in(zip_path, work / "in.zip")
            if bio.is_encrypted(archive):
                archive, _opened_with = restore_flow._open_encrypted_for_restore(
                    archive, work, password_file=password_file, yes=yes, ask=ask)
            archive = restore_flow._from_nightly(archive, work)
            found = verifier.verify(archive)
            why = verifier.refusal(found)
            if not why and found.enterprise_db is None and command.dm.read_mode().mode == command.dm.ENTERPRISE_PG:
                why = ("this backup holds no Enterprise database, and this Hub is on PostgreSQL, so it cannot be restored "
                       "here. It restores only on a Hub that is not on PostgreSQL. To write this Hub's data out as files: "
                       "sudo spoolwarden datastore export-legacy DIR")
            if not why and found.enterprise_db is None:
                why = f"this backup holds no Enterprise database; restore it with: sudo spoolwarden restore {named}"
            if not why and command._manifest(found) is not None:
                why = f"this is the backup of a Hub on PostgreSQL; restore it with: sudo spoolwarden restore {named}"
            if why:
                raise StoreError(f"{why}. Nothing was changed.")
            with bio.open_zip(archive) as zf:
                bio.extract_member(zf, _DUMP_MEMBER, dump)
            bio.write_file(manifest_sidecar_path(dump), found.enterprise_db_xml, 0o600)
        except (backup_crypt.WrongPasswordOrDamaged, verifier.BackupError) as e:
            said = str(e).removesuffix(" Nothing was changed.").rstrip(".")      # it may say so itself
            raise StoreError(f"{said}. Nothing was changed.") from None
        except OSError as e:
            raise StoreError(f"the backup cannot be read ({e.strerror or type(e).__name__}). Nothing was changed.") from e
        yield dump
