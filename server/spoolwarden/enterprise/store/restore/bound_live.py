"""Never wider on the bound restore (T08-2, D548): the Hub's live security state is read before anything is replaced,
and the ordinary restore's step 4 rules are applied to the scratch database before the swap. No account, session, token,
device or role comes back that the Hub has taken away since the backup; only `disaster` goes past that."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..types import DumpManifest
from . import live_state, models, steps
from .journal import Refused
from .load import _as_owner
from .pg_dump_restore import _prepare_restore_load, find_pg_binary

LIVE_XML = "live.xml"            # the live state as read, in the work folder


def capture(work_dir: Path, *, disaster: bool = False) -> dict[str, Any]:
    """The live state, under the transition lock with the services stopped. `disaster`: the live database is not asked
    for its accounts, and everything restored is invalidated by the ordinary disaster rules instead."""
    conninfo = models._build_conninfo_for_role("owner")[0]
    path = work_dir / LIVE_XML
    if disaster:
        live_state._write_disaster_live_state(path, conninfo)
    else:
        live_state._capture_live_state(conninfo, path)
    return live_state._read_live_state(path)


def apply(conn, live: dict[str, Any], manifest: DumpManifest, dump_file: Path, work_dir: Path) -> list[str]:
    """The rules on the loaded scratch database (`conn`: root's, not in autocommit); the lines are for the owner."""
    same_host = live["mode"] == "same_host"
    dump_accounts: list = []
    if same_host:
        pg_restore = find_pg_binary("pg_restore", preferred_major=manifest.pg_major)
        listing, tables = _prepare_restore_load(pg_restore, dump_file, work_dir, bound_allowed=True)
        dump_accounts, has_service_accounts = steps._dump_principals(pg_restore, dump_file, listing, tables)
        if steps._empty_live_needs_disaster(live, dump_accounts, has_service_accounts):
            raise Refused("accounts", steps._EMPTY_LIVE_REFUSAL)
    conn.commit()       # an open transaction would make the next one a savepoint and leave the owner's identity set
    removed: list[str] = []
    roles: list[str] = []
    kept: list[str] = []
    with conn.transaction(), conn.cursor() as cur:
        _as_owner(cur)
        steps._apply_live_rules(
            conn, cur, live, allow_wider=False, serving_host=True, artifacts_dir=work_dir / "artifacts",
            keep_admin=same_host, dump_accounts=dump_accounts, restore_id="bound", dump_sha256=manifest.sha256,
            mode_label=live["mode"], removed_accounts=removed, role_changes=roles, kept_live_keys=kept)
    out = [f"Account not restored, as this Hub no longer has it: {name}" for name in removed]
    return out + [f"Role kept as this Hub has it now: {change}" for change in roles]
