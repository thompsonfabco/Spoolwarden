"""`spoolwarden restore` of the backup of a Hub on PostgreSQL (T08-2, plan DB-01-T08 5.2), and its --resume and
--abandon: what stands between the command line and bound_run / files. Root only."""
from __future__ import annotations

import contextlib
import os
from typing import Any, Iterator

from .. import conninfo
from .journal import Refused
from .models import _psycopg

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


def connect(database_name: str, autocommit: bool) -> Any:
    """bound_run.Connect: root's superuser connection to one database of the local cluster."""
    cfg = conninfo.load_config()
    if cfg.mode != "local":
        raise Refused("remote", "this restores into the PostgreSQL server on this Hub; a remote server is restored by "
                      "its operator. Nothing was changed.")
    psycopg = _psycopg()[0]
    with _as_superuser_account():
        return psycopg.connect(host=conninfo._local_host(cfg), port=cfg.port, dbname=database_name, user=_SUPERUSER,
                               autocommit=autocommit)
