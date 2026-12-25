"""The scratch database and the swap by rename (T08-2, plan DB-01-T08 5.2), on the local cluster.

Every function takes root's superuser connection to the maintenance database, in autocommit: nobody else gains
CREATEDB. The order of the renames and what may be undone come from the journal (journal.py); the database names say how
far a stopped swap got. Only a database marked by this restore (marks.py) is renamed or dropped."""
from __future__ import annotations


from .. import remote
from . import journal as restore_journal
from . import marks
from .models import _psycopg


def database_names(admin) -> set[str]:
    return {row[0] for row in admin.execute("SELECT datname FROM pg_database").fetchall()}


def _named(statement: str, *names: str):
    _psycopg_mod, sql, _ts = _psycopg()
    return sql.SQL(statement).format(*map(sql.Identifier, names))


def _close(admin, name: str) -> None:
    """No new connections, and the present ones end: a database with a session cannot be renamed or dropped."""
    admin.execute(_named("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false", name))
    admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s "
                  "AND pid <> pg_backend_pid()", (name,))


def open_database(admin, name: str) -> None:
    admin.execute(_named("ALTER DATABASE {} WITH ALLOW_CONNECTIONS true", name))


def _drop(admin, name: str) -> None:
    if name in database_names(admin):
        _close(admin, name)
        admin.execute(_named("DROP DATABASE {}", name))


def _rename(admin, old: str, new: str, mark: marks.Mark) -> None:
    """`old` becomes `new` and is marked as what it now is, both or neither."""
    marks.require(admin, old, mark.restore)
    _close(admin, old)
    with admin.transaction():
        admin.execute(_named("ALTER DATABASE {} RENAME TO {}", old, new))
        marks.put(admin, new, mark)


def create_scratch(admin, name: str, restore: str = "") -> None:
    """A new, empty database as bootstrap.sql makes the Hub's own, marked for `restore`. One of this name that the same
    restore made is dropped first, so a load that was stopped is never continued."""
    _psycopg_mod, sql, _ts = _psycopg()
    roles = remote.DEFAULT_ROLES
    if marks.mine(admin, name, restore):
        _drop(admin, name)
    admin.execute(_named("CREATE DATABASE {} OWNER {} ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0",
                         name, roles["owner"]))
    if restore:
        marks.put(admin, name, marks.Mark(restore, marks.SCRATCH, marks.NEW))
    admin.execute(_named("ALTER DATABASE {} SET timezone = 'UTC'", name))
    admin.execute(_named("REVOKE ALL ON DATABASE {} FROM PUBLIC", name))
    admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
        sql.Identifier(name), sql.SQL(", ").join(sql.Identifier(roles[k]) for k in remote.RUNTIME_ROLE_KEYS)))


def lock_down_scratch(scratch) -> None:
    """The rights bootstrap.sql takes away inside the database; `scratch` is the superuser's connection to it."""
    *block, grant = remote.render_catalog_acl(remote.DEFAULT_ROLES)
    scratch.execute("\n".join(block))
    scratch.execute(grant)


def swap(admin, journal: restore_journal.Journal, target=None) -> restore_journal.Journal:
    """The verified scratch database takes the live name; the old one is kept. Started again after a stop, it goes on
    from what the database names say."""
    if journal.phase in ("target-verified", "rename-live"):
        journal = restore_journal.intend(journal, "rename-live", target)
        if restore_journal.swap_state(journal, database_names(admin)) == "before":
            _rename(admin, journal.live_db, journal.kept_db, marks.Mark(journal.restore_id, marks.KEPT, marks.LOADED))
        journal = restore_journal.completed(journal, target)
    if journal.phase in ("rename-live", "rename-scratch"):
        journal = restore_journal.intend(journal, "rename-scratch", target)
        if restore_journal.swap_state(journal, database_names(admin)) == "half":
            _rename(admin, journal.scratch_db, journal.live_db,
                    marks.Mark(journal.restore_id, marks.LIVE, marks.LOADED))
        journal = restore_journal.completed(journal, target)
        journal = restore_journal.completed(restore_journal.intend(journal, "swapped", target), target)
    if journal.phase != "swapped":
        raise restore_journal.Refused("order", f"there is nothing to swap at {journal.phase}")
    open_database(admin, journal.live_db)       # also when an earlier call stopped between the rename and this
    return journal


def kept_by_restore(admin, live_db: str) -> bool:
    """Whether the marks say that a finished restore kept the database from before."""
    found = marks.read(admin)
    kept, live = found.get(f"{live_db}_before_restore"), found.get(live_db)
    return bool(kept and live and kept.restore == live.restore and kept.role == marks.KEPT
                and (live.role, live.state) == (marks.LIVE, marks.DONE))


def drop_kept(admin, live_db: str) -> None:
    """Drop the database kept from before a finished restore, once the owner has confirmed. Refused while one is
    unfinished, and unless its mark and the live one's say that a finished restore kept it."""
    if restore_journal.load() is not None:
        raise restore_journal.Refused("journal", "a restore is unfinished: the old database is still needed")
    name = f"{live_db}_before_restore"
    if name in database_names(admin) and not kept_by_restore(admin, live_db):
        raise restore_journal.Refused("databases", f"the database {name} is not marked as kept by a finished restore of "
                                      "this Hub, so it is not dropped here")
    _drop(admin, name)


def abandon(admin, journal: restore_journal.Journal, *, bound: bool) -> None:
    """Give the databases their names back and drop the scratch one. Refused once the restored one is bound. A stop in
    between is taken up by the next call: each step is taken from the names there are. A scratch database this restore
    did not mark is left as it is."""
    def names() -> set[str]:
        there = database_names(admin)
        return there if marks.mine(admin, journal.scratch_db, journal.restore_id) else there - {journal.scratch_db}

    restore_journal.abandon_steps(journal, names(), bound=bound)     # refuses first
    while True:
        steps = restore_journal.abandon_steps(journal, names(), bound=bound)
        if not steps:
            open_database(admin, journal.live_db)       # a stop may have left it closed with nothing to rename
            break
        if steps[0] == "name-live-scratch":
            _rename(admin, journal.live_db, journal.scratch_db,
                    marks.Mark(journal.restore_id, marks.SCRATCH, marks.LOADED))
        elif steps[0] == "name-kept-live":
            _rename(admin, journal.kept_db, journal.live_db,
                    marks.Mark(journal.restore_id, marks.KEPT, marks.LOADED))
        else:
            marks.require(admin, journal.scratch_db, journal.restore_id)
            _drop(admin, journal.scratch_db)
