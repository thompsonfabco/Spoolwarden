"""`spoolwarden restore --drop-kept` (D730 4): remove the database a finished restore kept from before. The name alone
is no proof, so the Hub's own database and the kept one are read first. `files.drop_kept` holds the transition lock,
`swap.drop_kept` refuses while a journal is there; neither needs the restore command to be open. Root only."""
from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass


from .... import datastore_mode as dm, output
from .. import conninfo, datastore_rebind
from . import bound_run, files, situation, swap
from .journal import Refused
from .models import _psycopg

_WORD = "remove"    # typed before the kept database is dropped, as for the other removals


@dataclass(frozen=True)
class Kept:
    """What the owner is shown about the kept database."""

    name: str           # the database
    size: str           # as PostgreSQL words it
    restored: str       # when the restore that kept it made the Hub's database
    epoch: int | None   # the kept row's database epoch; None for the empty database of an installation
    live_epoch: int | None    # the Hub's own; None for a Hub on its files


def _plain(cutover) -> str:
    return str(cutover).replace("-", "")


def _refuse(why: str) -> Refused:
    return Refused("kept", f"{why}; nothing was removed")


def _live(connect: bound_run.Connect, record) -> int:
    """The epoch of the live database, once it is proven to be the Hub's own: the one the record names, on this cluster,
    with the record's cutover id and an epoch that is not older."""
    try:
        named = conninfo.load_config().dbname
        with contextlib.closing(connect(record.database_name, True)) as conn, conn.cursor() as cur:
            system, cutover, _generation, epoch = datastore_rebind._read(cur)
    except dm.DatastoreRefused as e:
        raise _refuse(f"the Hub's database is not proven to be its own ({e})") from None
    if (named != record.database_name or system != record.system_identifier
            or _plain(cutover) != _plain(record.cutover_id) or epoch < record.epoch):
        raise _refuse("the Hub's database is not the one the record names: see `sudo spoolwarden datastore verify`")
    return epoch


def _kept_row(connect: bound_run.Connect, admin, name: str) -> tuple[str, int] | None:
    """(cutover id, epoch) of the kept database; None for one of Spoolwarden's that was never bound. A rename left it
    closed to connections: it is opened for the look and closed again."""
    _psycopg_mod, sql, _ts = _psycopg()
    closed = not admin.execute("SELECT datallowconn FROM pg_database WHERE datname = %s", (name,)).fetchone()[0]
    if closed:
        swap.open_database(admin, name)
    try:
        with contextlib.closing(connect(name, True)) as conn:
            if conn.execute("SELECT to_regclass('sw_meta.datastore_singleton')").fetchone()[0] is None:
                raise _refuse(f"the database {name} is not one of Spoolwarden's")
            row = conn.execute("SELECT cutover_id, epoch FROM sw_meta.datastore_singleton").fetchone()
            return None if row is None else (str(row[0]), row[1])
    finally:
        if closed:
            admin.execute(sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false").format(sql.Identifier(name)))


def facts(connect: bound_run.Connect, name: str) -> Kept:
    """Read and prove both databases. Refused unless `name` is what a finished restore of this installation kept."""
    record = dm.read_mode().record
    on_files = record.mode in dm.FILE_MODES
    live = conninfo.load_config().dbname if on_files else record.database_name
    if name != f"{live}_before_restore":     # never the live one
        raise _refuse(f"{name} is not the kept database")
    live_epoch = None if on_files else _live(connect, record)
    with contextlib.closing(connect(bound_run._ADMIN_DB, True)) as admin:
        if on_files and not swap.kept_by_restore(admin, live):
            raise _refuse(f"the database {name} is not marked as kept by a finished restore of this Hub")
        if on_files:    # no record to compare with: the two rows are, and a newer kept database stays
            old, new = situation.row(connect, admin, name), situation.row(connect, admin, live)
            if old is not None and (new is None or _plain(old.cutover_id) != _plain(new.cutover_id)
                                    or old.epoch >= new.epoch):
                raise _refuse(f"the database {name} is not from before a restore of this Hub: it holds another "
                              "installation's binding or a newer one")
        row = None if on_files else _kept_row(connect, admin, name)
        if row is not None and (_plain(row[0]) != _plain(record.cutover_id) or row[1] >= live_epoch):
            raise _refuse(f"the database {name} is not from before a restore of this Hub: it holds another "
                          "installation's binding or a newer one")
        size = admin.execute("SELECT pg_size_pretty(pg_database_size(%s::name))", (name,)).fetchone()[0]
        # the restore loaded the live database anew, so its first file dates from that restore
        restored = admin.execute(
            "SELECT to_char((pg_stat_file('base/' || oid || '/PG_VERSION')).modification, 'YYYY-MM-DD HH24:MI TZ') "
            "FROM pg_database WHERE datname = %s", (live,)).fetchone()[0]
    return Kept(name, size, restored, None if row is None else row[1], live_epoch)


def _lines(kept: Kept) -> list[str]:
    held = ("what was there before that restore; this Hub runs on its files" if kept.live_epoch is None else
            "the empty database of the installation the backup was restored onto" if kept.epoch is None else
            f"what the Hub held before that restore (database epoch {kept.epoch}; the Hub is at {kept.live_epoch})")
    return [f"Database {kept.name}, {kept.size}.",
            f"Kept by the restore of {kept.restored}: {held}.",
            "Once removed it cannot be brought back."]


def drop(connect: bound_run.Connect, *, yes: bool, out, ask: Callable[[str], str] | None = None) -> int:
    """Show the kept database and remove it once the owner says so. The exit code."""
    held = dm.restore_held_text()
    if held:
        raise Refused("journal", f"{held}. Nothing was removed.")
    answer: list[int] = []      # the exit code of a no

    def confirm(name: str) -> bool:
        for line in _lines(facts(connect, name)):
            out(line)
        code = output.confirm(f"Type {_WORD} to go on: ", yes=yes, word=_WORD, ask=ask,
                              doing="removing the kept database")
        if code is not None:
            answer.append(code)
        return code is None

    try:
        name = files.drop_kept(connect, confirm)
    except Refused:
        if answer:
            return answer[0]
        raise
    out("No database is kept from before a restore." if name is None else f"The database {name} is removed.")
    return 0
