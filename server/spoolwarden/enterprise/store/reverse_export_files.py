"""What the reverse export writes with: the database as it reads it, the folder it writes into and the plain forms of
values (`reverse_export`)."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...import_adapters import core
from . import conversion_import as ci

ROOTS = ("etc", "state", "web", "inventory", "backups")    # the source folders, as core.Source names them
NOT_CARRIED = {     # store -> why the legacy files hold nothing for it
    "C14": "pairing codes are kept only as keyed hashes and last minutes: issue new ones",
    "O41a": "unfinished uploads are never carried",
}


class ExportRefused(Exception):
    """Why there is no export. The text names no stored value."""


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def exact(value: datetime) -> str:
    """`iso` with the fraction of a second the database keeps, for a reader that takes it."""
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def sec(value: datetime | None) -> float | None:
    return None if value is None else value.timestamp()


def js(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def xml(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


# ---------------------------------------------------------------- the database and the folder

class Data:
    """The database as the export reads it: one repeatable-read transaction on the owner's connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection        # the owner's connection, inside the reading transaction
        self.selection_epochs: dict = {}    # selection key -> identity, filled by the I05 writer

    def rows(self, table: str, order: str = "", where: str = "") -> list[dict]:
        from psycopg import sql

        query = sql.SQL("SELECT * FROM {}").format(ci._identifier(table))
        if where:
            query += sql.SQL(" WHERE " + where)
        if order:
            query += sql.SQL(" ORDER BY " + order)
        cursor = self.connection.execute(query)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def secrets(self, store: str) -> dict[str, str]:
        from .. import secrets_store

        found = self.connection.execute("SELECT key, value_enc FROM ops.sealed_secret WHERE store = %s ORDER BY key",
                                        (store,)).fetchall()
        return {key: secrets_store.decrypt_secret(f"sealed:{store}:{key}", value) for key, value in found}


class Out:
    """The export folder. Files are new, 0600 unless said otherwise, and owned as the live root's files are."""

    def __init__(self, top: Path, owners: dict[str, tuple[int, int]]) -> None:
        self.top = top              # the export folder
        self.owners = owners        # root name -> (uid, gid); empty when not root
        self.shortened: list[int] = []      # imported security events whose kept text no longer fits their hash
        self.unchained: list[int] = []      # events since the move that the event files hold, without a chain hash
        self.only_native = 0                # events since the move that only native/ holds
        self.rebuilt: set = set()           # (printer, print id) of the plans told by the ledger: the database holds none
        self.caught_up: set = set()         # (printer, print id) of the held plans written as the ledger has them
        self.unnamed = 0                    # environment files whose scope a later conversion could not name

    def _own(self, path: Path) -> None:
        owner = self.owners.get(path.relative_to(self.top).parts[0])
        if owner is not None:
            os.chown(path, *owner)

    def folder(self, relative: str) -> Path:
        path = self.top
        for part in relative.split("/"):
            if part in ("", ".", ".."):
                raise ExportRefused("a stored name is not a file name")
            path = path / part
            if not path.is_dir():
                path.mkdir(mode=0o700)
                self._own(path)
        return path

    def file(self, relative: str, data: bytes | Iterable[bytes], *, mode: int = 0o600, when: datetime | float | None = None) -> Path:
        parent, _, name = relative.rpartition("/")
        if "\\" in relative or name in ("", ".", ".."):
            raise ExportRefused("a stored name is not a file name")
        path = (self.folder(parent) if parent else self.top) / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            for piece in (data,) if isinstance(data, bytes) else data:
                handle.write(piece)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, mode)
        if parent:
            self._own(path)
        if when is not None:
            self.touch(path, when)
        return path

    def touch(self, path: Path, when: datetime | float) -> None:
        stamp = when.timestamp() if isinstance(when, datetime) else when
        os.utime(path, (stamp, stamp))

    @contextlib.contextmanager
    def database(self, relative: str) -> Iterator[sqlite3.Connection]:
        """A new SQLite file, closed and committed after the block."""
        path = self.file(relative, b"")
        with closing(sqlite3.connect(path)) as db:
            yield db
            db.commit()
