"""Which database is which, marked on the database itself (D739): a comment on the database, in the cluster's own
catalogue, holding the restore's id, the database's role and how far the restore is with it.

It is set in the same transaction as the step it tells, or before it (a new scratch database: right after it is made). A
rename keeps it, and it is read from any database without opening the marked one. No dump and no backup carries it:
the dump is data only, and a database made from another starts without a comment. A database without a mark of a restore
is never dropped or renamed for it."""
from __future__ import annotations

from dataclasses import dataclass


from .journal import Refused
from .models import _psycopg

_PREFIX = "spoolwarden-restore 1"    # begins every mark; any other comment is no mark
SCRATCH, KEPT, LIVE = "scratch", "kept", "live"    # where the archive is loaded; from before; the restored one
NEW, LOADED, BOUND, DONE = "new", "loaded", "bound", "done"    # load begun; proven; re-bound; released


@dataclass(frozen=True)
class Mark:
    restore: str    # the restore's id
    role: str       # SCRATCH, KEPT or LIVE
    state: str      # NEW, LOADED, BOUND or DONE


def statement(name: str, mark: Mark | None):
    """The statement that sets `mark` on the database `name`; None takes it off."""
    _psycopg_mod, sql, _ts = _psycopg()
    value = sql.SQL("NULL") if mark is None else sql.Literal(f"{_PREFIX} {mark.restore} {mark.role} {mark.state}")
    return sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(name), value)


def put(conn, name: str, mark: Mark | None) -> None:
    conn.execute(statement(name, mark))


def parse(comment: str | None) -> Mark | None:
    words = (comment or "").rsplit(" ", 3)
    if len(words) != 4 or words[0] != _PREFIX or words[2] not in (SCRATCH, KEPT, LIVE) \
            or words[3] not in (NEW, LOADED, BOUND, DONE):
        return None
    return Mark(*words[1:])


def read(admin) -> dict[str, Mark]:
    """The marked databases of the cluster."""
    found = admin.execute("SELECT datname, pg_catalog.shobj_description(oid, 'pg_database') FROM pg_catalog.pg_database")
    return {name: mark for name, comment in found.fetchall() if (mark := parse(comment))}


def of(admin, name: str) -> Mark | None:
    return read(admin).get(name)


def mine(admin, name: str, restore: str) -> bool:
    """Whether `name` carries a mark of the restore `restore`."""
    mark = of(admin, name)
    return bool(restore) and mark is not None and mark.restore == restore


def require(admin, name: str, restore: str) -> None:
    """Before a rename or a drop."""
    if not mine(admin, name, restore):
        raise Refused("databases", f"the database {name} carries no mark of this restore, so it is not renamed or "
                      "dropped: run `sudo spoolwarden datastore verify`")


def is_bound(admin, name: str, restore: str) -> bool:
    mark = of(admin, name)
    return (mark is not None and mark.restore == restore and mark.role == LIVE and mark.state in (BOUND, DONE))
