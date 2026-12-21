"""CLI entrypoint for `python -m spoolwarden.backup ...` used by install/backup.sh."""
from __future__ import annotations

import sys
from pathlib import Path

from .. import backup_io as bio, config
from .archive import nightly_encrypt, nightly_tar
from .policy import BackupError, _emit_event
from .retention import keep_days


def main(args: list[str] | None = None) -> int:
    args = sys.argv[1:] if args is None else args
    if args == ["keep-days"]:
        try:
            print(keep_days(config.load()))
        except Exception as e:  # noqa: BLE001 - no number: backup.sh then removes no old backup
            print(f"error: backup.keep_days could not be read ({type(e).__name__})", file=sys.stderr)
            return 1
        return 0
    if len(args) == 3 and args[0] == "encrypt":
        return nightly_encrypt(Path(args[1]), Path(args[2]))
    if len(args) in (3, 4) and args[0] == "nightly-tar":
        try:
            nightly_tar(Path(args[1]), Path(args[2]), Path(args[3]) if len(args) == 4 else None)
        except (OSError, bio.SqliteError, bio.TarError, BackupError) as e:
            print(f"error: the nightly backup could not be written ({type(e).__name__}: {e})", file=sys.stderr)
            return 1
        return 0
    if len(args) == 5 and args[0] == "event-finished":
        _emit_event("backup.finished", "hub", {
            "file": args[1],
            "bytes": args[2],
            "encrypted": args[3],
            "nightly": args[4],
        })
        return 0
    if len(args) == 3 and args[0] == "event-failed":
        _emit_event("backup.failed", "hub", {
            "reason": args[1],
            "nightly": args[2],
        })
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
