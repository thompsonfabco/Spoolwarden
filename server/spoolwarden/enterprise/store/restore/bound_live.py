"""Never wider on the bound restore (T08-2, D548): the Hub's live security state is read before anything is replaced,
and the ordinary restore's step 4 rules are applied to the scratch database before the swap. No account, session, token,
device or role comes back that the Hub has taken away since the backup; only `disaster` goes past that."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .... import config, inventory_api_clients, push_subscriptions
from ....plugins.print_management import admission_anchor
from ..errors import StoreError
from ..types import DumpManifest
from . import live_state, models, never_wider, steps
from .journal import Refused
from .load import _as_owner
from .pg_dump_restore import _prepare_restore_load, _psycopg, find_pg_binary

LIVE_XML = "live.xml"            # the live state as read, in the work folder
# the next reader number a database may give: past its counter and every id it holds
_COUNTER = ("SELECT greatest((SELECT max(next_id) FROM devices.reader_token_counter), "
            "(SELECT max(substr(token_id, 2)::integer) + 1 FROM devices.reader_token), 1)")
_LAST_READER = 999999            # a reader id is "r" and at most six digits (devices.reader_token)
# what of the live Hub's paired devices and tokens decides what a restored database may keep
_DEVICE_READS = {
    "paired": "SELECT device_id, token_hash, role, scope, name, paired_at, claimed_at, expires_at "
              "FROM devices.paired_device ORDER BY 1",
    "readers": "SELECT token_id, token_sha256 FROM devices.reader_token ORDER BY 1",
    "counter": _COUNTER,
    "pins": "SELECT device_id, token_hash, jsonb_strip_nulls(jsonb_build_object('fp', body->'fp', 'port', body->'port', "
            "'version', body->'version', 'hello_at', body->'hello_at'))::text FROM devices.paired_device "
            "WHERE body->>'fp' <> '' ORDER BY 1",
    "endpoint_pins": "SELECT kind, key, fingerprint FROM devices.endpoint_pin ORDER BY 1, 2",
    "api_clients": "SELECT bind, clients::text FROM ops.api_client_list",
    "push": "SELECT endpoint_sha256, coalesce(owner_user_id, '') FROM delivery.push_subscription ORDER BY 1",
    "clients": "SELECT client_id FROM devices.connector_client ORDER BY 1",
    "tokens": "SELECT token_hash, kind, client_id, expires_at, body::text FROM devices.connector_token ORDER BY 1",
    "spent": "SELECT code_hmac, spent_at FROM devices.pairing_spent_code ORDER BY 1, 2",
    "bindings": "SELECT session_hash, device_id FROM devices.pc_sync_binding ORDER BY 1",
}
# per table: the live rows it is judged by, the columns of them that count, and the removal of every other row
_STILL_LIVE = (
    ("paired", (0, 1), "DELETE FROM devices.paired_device WHERE (device_id, token_hash) NOT IN "
                       "(SELECT * FROM unnest(%s::text[], %s::text[]))"),
    ("readers", (0, 1), "DELETE FROM devices.reader_token WHERE (token_id, token_sha256) NOT IN "
                        "(SELECT * FROM unnest(%s::text[], %s::text[]))"),
    ("clients", (0,), "DELETE FROM devices.connector_client WHERE client_id NOT IN (SELECT unnest(%s::text[]))"),
    ("tokens", (0, 1), "DELETE FROM devices.connector_token WHERE (token_hash, kind) NOT IN "
                       "(SELECT * FROM unnest(%s::text[], %s::text[]))"),
    ("bindings", (0,), "DELETE FROM devices.pc_sync_binding WHERE session_hash NOT IN (SELECT unnest(%s::text[]))"),
)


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
    psycopg = _psycopg()[0]
    with contextlib.closing(connect(database, True)) as conn, conn.cursor() as cur:
        out = {}
        try:
            for name, query in _DEVICE_READS.items():
                cur.execute(query)
                out[name] = [tuple(row) for row in cur.fetchall()]
        except psycopg.DataError:
            _refuse_unreadable_time(cur, psycopg.DataError)
            raise
        return out


def _refuse_unreadable_time(cur, unreadable: type[Exception]) -> None:
    """Refused, naming the device, when a paired device holds a time PostgreSQL keeps and Python cannot read
    (infinity, a year outside 1 to 9999); returns when none does."""
    cur.execute("SELECT device_id FROM devices.paired_device ORDER BY 1")
    for (device_id,) in cur.fetchall():
        try:
            cur.execute("SELECT paired_at, claimed_at, expires_at FROM devices.paired_device WHERE device_id = %s",
                        (device_id,))
            cur.fetchall()
        except unreadable:
            raise Refused("devices", f"the paired device {device_id} has a pairing, claim or expiry time that cannot "
                          "be read: remove the device or correct the time, then restore again; nothing was "
                          "changed") from None


def read_counter(connect, database: str) -> int | None:
    """The live Hub's next reader number for a `disaster` restore; None when its database cannot be read."""
    psycopg = _psycopg()[0]
    try:
        with contextlib.closing(connect(database, True)) as conn, conn.cursor() as cur:
            cur.execute(_COUNTER)
            return int(cur.fetchone()[0])
    except psycopg.Error:
        return None


def raise_reader_counter(cur, live_next: int, gap: int) -> None:
    """A reader number is never given twice: the counter of the restored database goes to the higher of its own and
    `live_next`, plus `gap`. Refused when that leaves no number a new reader could have."""
    cur.execute(_COUNTER)
    top = max(cur.fetchone()[0], live_next) + gap
    if top > _LAST_READER:
        raise Refused("counter", "the restore would leave no reader number for a new reader (the reader counter of "
                      "the backup or of this Hub is too high); nothing was changed")
    cur.execute("INSERT INTO devices.reader_token_counter (singleton, next_id) VALUES (true, %s) "
                "ON CONFLICT (singleton) DO UPDATE SET next_id = EXCLUDED.next_id", (top,))


def _client_list(bind: str | None, text: str, whose: str) -> inventory_api_clients.ClientList:
    """The client list of a database row; a damaged one is refused."""
    try:
        clients = inventory_api_clients._check(      # the column holds an array, by its check constraint
            [inventory_api_clients.Client(e["address"], e["name"], e["role"]) for e in json.loads(text)])
        for client in clients:
            if not isinstance(client.address, str) or client.role not in inventory_api_clients.ROLES:
                raise ValueError("not an entry")
            client.network      # raises for an address that is no IPv4 address or network
    except (ValueError, TypeError, KeyError):
        raise Refused("clients", f"the inventory client list of {whose} is damaged; nothing was changed") from None
    return inventory_api_clients.ClientList(bind, clients)


def _role_at(listed: inventory_api_clients.ClientList, network) -> str | None:
    """What `listed` lets the addresses of `network` do, its narrower entries aside."""
    holding = tuple(c for c in listed.clients if network.subnet_of(c.network))     # the entries that hold all of it
    return inventory_api_clients.ClientList(None, holding).role_for(str(network.network_address))


def _narrower_of(backup: inventory_api_clients.ClientList, live: inventory_api_clients.ClientList) -> list:
    """The entries under which no address may do more than under `backup`, nor than under `live`. A printer writes
    only through a read-write entry for its exact address, so that one must be in both. An exact entry lowered for that
    reason alone is left out where a kept read-write network still lets the address write."""
    read, read_write = inventory_api_clients.ROLES
    named = {c.network: c for c in (*live.clients, *backup.clients)}     # network to entry, the backup's name first
    out = []
    lowered = set()      # networks of exact entries made read only because a printer write was not in both
    for network in dict.fromkeys(c.network for c in (*backup.clients, *live.clients)):
        roles = {_role_at(backup, network), _role_at(live, network)}
        if None in roles:
            continue
        role = read if read in roles else read_write
        address = str(network.network_address)
        if network.prefixlen == 32 and any(side.exact_role(address) != read_write for side in (backup, live)):
            if role == read_write:
                lowered.add(network)
            role = read
        out.append(inventory_api_clients.Client(named[network].address, named[network].name, role))
    nets = inventory_api_clients.ClientList(None, tuple(c for c in out if c.network.prefixlen < 32))
    return [c for c in out
            if c.network not in lowered or nets.role_for(str(c.network.network_address)) != read_write]


def _narrow_clients(cur, live_rows: list) -> list[str]:
    """The inventory API client list, which alone decides who is let in: judged by what each address may do, not by
    the entries' text, and no bind the live list has not."""
    cur.execute("SELECT bind, clients::text FROM ops.api_client_list")
    row = cur.fetchone()
    if row is None:
        return []
    backup = _client_list(row[0], row[1], "the backup")
    live_bind, live_text = live_rows[0] if live_rows else (None, "[]")
    kept = _narrower_of(backup, _client_list(live_bind, live_text, "this Hub"))
    kept_bind = backup.bind if backup.bind == live_bind else None
    if tuple(kept) == backup.clients and kept_bind == backup.bind:
        return []
    if len(kept) > inventory_api_clients.MAX_CLIENTS:
        raise Refused("clients", "the inventory client lists of the backup and of this Hub need more than "
                      f"{inventory_api_clients.MAX_CLIENTS} entries together: remove some here, then restore again; "
                      "nothing was changed")
    cur.execute("UPDATE ops.api_client_list SET bind = %s, clients = %s::jsonb, revision = revision + 1",
                (kept_bind, json.dumps([{"address": c.address, "name": c.name, "role": c.role} for c in kept])))
    return ["The inventory client list is no wider than this Hub now has it: check it."]


def _narrow_push(cur, live_rows: list) -> list[str]:
    """A phone notification subscription stays only when the live Hub still has it, for the same owner."""
    have = {tuple(row) for row in live_rows}     # (endpoint digest, owner) as the live Hub has them
    cur.execute("SELECT endpoint_sha256, coalesce(owner_user_id, '') FROM delivery.push_subscription")
    gone = [row[0] for row in cur.fetchall() if tuple(row) not in have]
    for key in gone:
        cur.execute("DELETE FROM delivery.push_subscription WHERE endpoint_sha256 = %s", (key,))
        push_subscriptions.SEALED.delete(SimpleNamespace(cur=cur), key)
    if not gone:
        return []
    return [f"Phone notification subscriptions this Hub no longer has: {len(gone)} not restored."]


def narrow_devices(cur, live: dict[str, list] | None) -> list[str]:
    """In the scratch database: a paired device, reader, client or token stays only when the live Hub still has it with
    the same digest, so nothing removed or re-made since the backup works again. Open invitations and requests go; used
    codes and tokens are those of both. `live` None (disaster): only invitations and requests go."""
    cur.execute("DELETE FROM devices.pairing_invite")
    cur.execute("DELETE FROM devices.station_request")
    if live is None:
        return ["Accounts, paired devices, readers, tokens, the inventory client list and phone notification "
                "subscriptions are as the backup had them: check them and remove those you had removed since.",
                "Certificate pins of paired devices, tag sources and readers are as the backup had them: check them."]
    removed = 0
    for name, columns, statement in _STILL_LIVE:
        cur.execute(statement, [[row[i] for row in live[name]] for i in columns])
        removed += cur.rowcount
    # the name decides a scope too ("station"); a device claimed since the backup stays claimed
    for device_id, token_hash, *now in live["paired"]:
        cur.execute("UPDATE devices.paired_device SET role = %s, scope = %s, name = %s, paired_at = %s, "
                    "claimed_at = %s, expires_at = %s WHERE device_id = %s AND token_hash = %s",
                    (*now, device_id, token_hash))
    for session_hash, device_id in live["bindings"]:      # an empty device (a copied session) wins too
        cur.execute("UPDATE devices.pc_sync_binding SET device_id = %s WHERE session_hash = %s",
                    (device_id, session_hash))
    for pin in live["endpoint_pins"]:      # a pinned address is not trusted on first use again
        cur.execute("INSERT INTO devices.endpoint_pin (kind, key, fingerprint) VALUES (%s, %s, %s) "
                    "ON CONFLICT (kind, key) DO UPDATE SET fingerprint = EXCLUDED.fingerprint", pin)
    for row in live["spent"]:
        cur.execute("INSERT INTO devices.pairing_spent_code (code_hmac, spent_at) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING", row)
    for row in live["tokens"]:
        if row[1] == "used":
            cur.execute("INSERT INTO devices.connector_token (token_hash, kind, client_id, expires_at, body) "
                        "VALUES (%s, %s, %s, %s, %s::jsonb) ON CONFLICT DO NOTHING", row)
    for device_id, token_hash, pin in live["pins"]:      # a pinned Weigh Station is never downgraded
        cur.execute("UPDATE devices.paired_device SET body = (body - 'plain_reason') || %s::jsonb "
                    "WHERE device_id = %s AND token_hash = %s", (pin, device_id, token_hash))
    lines = [f"Paired devices, readers and tokens this Hub no longer has: {removed} not restored."] if removed else []
    return lines + _narrow_clients(cur, live["api_clients"]) + _narrow_push(cur, live["push"])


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
            live_next = live["devices"]["counter"][0][0] if same_host else live.get("reader_counter") or 1
            raise_reader_counter(cur, live_next, steps._ids_gap(live))
    except StoreError as error:
        if str(error) != never_wider._NO_ADMIN_LEFT_STEP_4:
            raise
        raise Refused("accounts", "the restore would leave no administrator who can sign in as this Hub now stands; "
                      "nothing was changed. `--disaster` keeps the backup's accounts as they are") from None
    out = [f"Account restored switched off, as it is on this Hub: {name.removeprefix('disabled:')}"
           if name.startswith("disabled:") else f"Account not restored, as this Hub no longer has it: {name}"
           for name in removed]
    return devices + out + [f"Role kept as this Hub has it now: {change}" for change in roles]


def fence(connect, database: str, *, new_machine: bool = False) -> None:
    """After the re-bind, on the restored database: a new admission epoch on the host that admits prints. Not before:
    the epoch file is the live database's too until it is replaced. A resume does it again. A host admits prints when
    it has that file; a new machine has none yet, so there the restored database's own epoch says it."""
    hosted = os.path.lexists(config.paths().etc / config.PRINT_ADMISSION_ANCHOR)
    if not (hosted or new_machine):
        return
    with contextlib.closing(connect(database, False)) as conn, conn.transaction(), conn.cursor() as cur:
        _as_owner(cur)
        if not hosted:
            cur.execute("SELECT to_regclass('production.control') IS NOT NULL")
            if not cur.fetchone()[0]:
                return
            cur.execute("SELECT admission_epoch FROM production.control WHERE singleton")
            found = cur.fetchone()
            if found is None or found[0] is None:
                return
        admission_anchor.prepare(cur, recover=True)
