"""Never wider on the bound restore (T08-2, D548): the Hub's live security state is read before anything is replaced,
and the ordinary restore's step 4 rules are applied to the scratch database before the swap. No account, session, token,
device or role comes back that the Hub has taken away since the backup; only `disaster` goes past that."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

from .... import config
from ....plugins.print_management import admission_anchor
from ..errors import StoreError
from ..types import DumpManifest
from . import live_state, models, never_wider, steps
from .journal import Refused
from .load import _as_owner
from .pg_dump_restore import _prepare_restore_load, find_pg_binary

LIVE_XML = "live.xml"            # the live state as read, in the work folder
# what of the live Hub's paired devices and tokens decides what a restored database may keep
_DEVICE_READS = {
    "paired": "SELECT device_id, token_hash FROM devices.paired_device ORDER BY 1",
    "readers": "SELECT token_id, token_sha256 FROM devices.reader_token ORDER BY 1",
    "counter": "SELECT next_id FROM devices.reader_token_counter",
    "clients": "SELECT client_id FROM devices.connector_client ORDER BY 1",
    "tokens": "SELECT token_hash, kind, client_id, expires_at, body::text FROM devices.connector_token ORDER BY 1",
    "spent": "SELECT code_hmac, spent_at FROM devices.pairing_spent_code ORDER BY 1, 2",
    "bindings": "SELECT session_hash FROM devices.pc_sync_binding ORDER BY 1",
}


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


def read_devices(connect, database: str) -> dict[str, list]:
    """The live Hub's devices and tokens, on root's connection, with the services stopped."""
    with contextlib.closing(connect(database, True)) as conn, conn.cursor() as cur:
        out = {}
        for name, query in _DEVICE_READS.items():
            cur.execute(query)
            out[name] = [tuple(row) for row in cur.fetchall()]
        return out


def narrow_devices(cur, live: dict[str, list] | None) -> list[str]:
    """In the scratch database: a paired device, reader, client or token stays only when the live Hub still has it with
    the same digest, so nothing removed or re-made since the backup works again. Open invitations and requests go; used
    codes and tokens are those of both. `live` None (disaster): only invitations and requests go."""
    cur.execute("DELETE FROM devices.pairing_invite")
    cur.execute("DELETE FROM devices.station_request")
    if live is None:
        return ["Paired devices and tokens are as the backup had them: remove those you had removed since."]
    removed = 0
    for table, columns, rows in (("paired_device", ("device_id", "token_hash"), live["paired"]),
                                 ("reader_token", ("token_id", "token_sha256"), live["readers"]),
                                 ("connector_client", ("client_id",), live["clients"]),
                                 ("connector_token", ("token_hash", "kind"), [row[:2] for row in live["tokens"]]),
                                 ("pc_sync_binding", ("session_hash",), live["bindings"])):
        names = ", ".join(columns)      # fixed names from this list
        arrays = ", ".join(["%s::text[]"] * len(columns))
        cur.execute(f"DELETE FROM devices.{table} WHERE ({names}) NOT IN (SELECT * FROM unnest({arrays}))",
                    [[row[i] for row in rows] for i in range(len(columns))])
        removed += cur.rowcount
    for row in live["spent"]:
        cur.execute("INSERT INTO devices.pairing_spent_code (code_hmac, spent_at) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING", row)
    for row in live["tokens"]:
        if row[1] == "used":
            cur.execute("INSERT INTO devices.connector_token (token_hash, kind, client_id, expires_at, body) "
                        "VALUES (%s, %s, %s, %s, %s::jsonb) ON CONFLICT DO NOTHING", row)
    for (next_id,) in live["counter"]:      # a reader id is never given again
        cur.execute("INSERT INTO devices.reader_token_counter (singleton, next_id) VALUES (true, %s) "
                    "ON CONFLICT (singleton) DO UPDATE SET "
                    "next_id = greatest(devices.reader_token_counter.next_id, EXCLUDED.next_id)", (next_id,))
    return [f"Paired devices, readers and tokens this Hub no longer has: {removed} not restored."] if removed else []


def unchanged(work_dir: Path, live: dict[str, Any], connect, database: str) -> None:
    """Read again before the swap: what was revoked while the database loaded would otherwise come back."""
    if live["mode"] != "same_host":
        return
    now = capture(work_dir)
    now["devices"] = read_devices(connect, database)
    if now != live:
        raise Refused("changed", "accounts, roles or devices changed while the backup was loading; nothing was "
                      "replaced. Restore again")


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
    try:
        with conn.transaction(), conn.cursor() as cur:
            _as_owner(cur)
            steps._apply_live_rules(
                conn, cur, live, allow_wider=False, serving_host=False, artifacts_dir=work_dir / "artifacts",
                keep_admin=same_host, dump_accounts=dump_accounts, restore_id="bound", dump_sha256=manifest.sha256,
                mode_label=live["mode"], removed_accounts=removed, role_changes=roles, kept_live_keys=kept)
            devices = narrow_devices(cur, live["devices"] if same_host else None)
    except StoreError as error:
        if str(error) != never_wider._NO_ADMIN_LEFT_STEP_4:
            raise
        raise Refused("accounts", "the restore would leave no administrator who can sign in as this Hub now stands; "
                      "nothing was changed. `--disaster` keeps the backup's accounts as they are") from None
    out = [f"Account restored switched off, as it is on this Hub: {name.removeprefix('disabled:')}"
           if name.startswith("disabled:") else f"Account not restored, as this Hub no longer has it: {name}"
           for name in removed]
    return devices + out + [f"Role kept as this Hub has it now: {change}" for change in roles]


def fence(connect, database: str) -> None:
    """After the re-bind, on the restored database: a new admission epoch on the host that admits prints. Not before:
    the epoch file is the live database's too until it is replaced. A resume does it again."""
    if not os.path.lexists(config.paths().etc / config.PRINT_ADMISSION_ANCHOR):
        return
    with contextlib.closing(connect(database, False)) as conn, conn.transaction(), conn.cursor() as cur:
        _as_owner(cur)
        admission_anchor.prepare(cur, recover=True)
