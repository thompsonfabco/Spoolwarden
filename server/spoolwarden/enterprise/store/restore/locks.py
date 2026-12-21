"""The lock limit a restore needs, read before anything is dropped."""
from __future__ import annotations

from typing import Any

from ....station.page import catalogue_text
from .. import cluster, conninfo


def too_few_locks(value: int) -> bool:
    return value < cluster.MIN_LOCKS_PER_TRANSACTION


def advice(server_major: int) -> str:
    """What to do about a low limit: the Hub's own database, or the administrator of an external server."""
    try:
        remote = conninfo.load_config().get("mode") == "remote"
    except Exception:  # noqa: BLE001 - no configured database: the Hub's own
        remote = False
    need = str(cluster.MIN_LOCKS_PER_TRANSACTION)
    if remote:
        return catalogue_text(
            "ent_db_locks_fix_remote",
            "Ask the database administrator to set max_locks_per_transaction = {need} (or higher) on the database "
            "server and to restart it.", need=need)
    return catalogue_text(
        "ent_db_locks_fix_local",
        "Run sudo {command} modules apply, then restart the database when it suits you (it needs {need}): sudo "
        "systemctl restart {unit}", need=need, unit=cluster.cluster_unit(server_major))


def lock_limit(cur: Any) -> tuple[int, int] | None:
    """(max_locks_per_transaction, server major) of the server behind `cur`, or None when it does not say."""
    cur.execute("SELECT current_setting('max_locks_per_transaction'), current_setting('server_version_num')")
    row = cur.fetchone()
    if not row or not str(row[0]).isdigit() or not str(row[1]).isdigit():
        return None
    return int(row[0]), int(row[1]) // 10000


def refusal(limit: tuple[int, int] | None) -> str:
    """Why a restore cannot start with this limit, or ""."""
    if limit is None or not too_few_locks(limit[0]):
        return ""
    text = catalogue_text(
        "ent_db_locks_refused",
        "The database server allows too few locks for a restore: max_locks_per_transaction is {value}, and a restore "
        "needs {need}. Nothing was changed.", value=str(limit[0]), need=str(cluster.MIN_LOCKS_PER_TRANSACTION))
    return f"{text} {advice(limit[1])}"
