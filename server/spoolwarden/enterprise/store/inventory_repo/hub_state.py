"""The Hub's usage state over a restart (ops.hub_usage_state, migration 0071), in a transaction the caller owns: the
settlement plans, each printer's last-print note, the Klipper counters, and the Klipper printers' addresses. The Hub
(service_w) writes it; service_r and the root helper read it; the inventory service (inventory_w) reads the addresses
only (a restrictive policy)."""
from __future__ import annotations

import json

PLAN = "plan"               # a print's settlement plan, under its print id
LAST_PRINT = "last_print"   # a printer's last-print note
KLIPPER = "klipper"         # a Klipper printer's counters: jobs without an id, and whether it waits for a catch-up
ADDRESS = "address"         # a Klipper printer's IPv4 address, with the Hub's printer id


def _text(body) -> str:
    return json.dumps(body, allow_nan=False, separators=(",", ":"))


def put(cursor, kind: str, printer: str, name: str, body) -> None:
    cursor.execute("INSERT INTO ops.hub_usage_state (kind, printer, name, body) VALUES (%s, %s, %s, %s)"
                   " ON CONFLICT (kind, printer, name) DO UPDATE SET body = EXCLUDED.body,"
                   " updated_at = clock_timestamp()", (kind, printer, name, _text(body)))


def drop(cursor, kind: str, printer: str, name: str = "") -> None:
    cursor.execute("DELETE FROM ops.hub_usage_state WHERE kind = %s AND printer = %s AND name = %s",
                   (kind, printer, name))


def get(cursor, kind: str, printer: str, name: str = ""):
    """The body kept, None when there is none."""
    cursor.execute("SELECT body FROM ops.hub_usage_state WHERE kind = %s AND printer = %s AND name = %s",
                   (kind, printer, name))
    found = cursor.fetchone()
    return None if found is None else json.loads(found[0])


def named(cursor, kind: str, name: str) -> list[tuple[str, object]]:
    """(printer, body) of every row of this kind and name (a print id is one printer's, but is not looked up by it)."""
    cursor.execute("SELECT printer, body FROM ops.hub_usage_state WHERE kind = %s AND name = %s ORDER BY printer",
                   (kind, name))
    return [(printer, json.loads(body)) for printer, body in cursor.fetchall()]


def listing(cursor, kind: str, printer: str | None = None) -> list[tuple[str, str, object]]:
    """(printer, name, body) of every row of this kind, of one printer when it is given."""
    cursor.execute("SELECT printer, name, body FROM ops.hub_usage_state WHERE kind = %s"
                   " AND (%s::text IS NULL OR printer = %s) ORDER BY printer, name", (kind, printer, printer))
    return [(p, n, json.loads(body)) for p, n, body in cursor.fetchall()]


COUNTS = ("unidentified", "refused")    # a Klipper printer's counted jobs: without a job id, refused by the inventory


def add_count(cursor, printer: str, field: str, n: int = 1) -> None:
    """`n` more Klipper jobs of this kind (one of COUNTS) for this printer, in one statement: two Hub threads add, never
    overwrite each other."""
    if field not in COUNTS:
        raise ValueError(field)
    cursor.execute("INSERT INTO ops.hub_usage_state (kind, printer, name, body) VALUES (%s, %s, '', %s)"
                   " ON CONFLICT (kind, printer, name) DO UPDATE SET updated_at = clock_timestamp(),"
                   " body = jsonb_set(ops.hub_usage_state.body::jsonb, ARRAY[%s],"
                   " to_jsonb(coalesce((ops.hub_usage_state.body::jsonb ->> %s)::bigint, 0) + %s))::text",
                   (KLIPPER, printer, _text({field: n}), field, field, n))


def set_waiting(cursor, printer: str, waiting: bool, start: dict | None = None) -> None:
    """Whether the printer's jobs wait for a catch-up, and `start`, the first job that was not recorded (its `job` id and
    `started` time), kept from the first time it waits until it waits no more."""
    cursor.execute("INSERT INTO ops.hub_usage_state (kind, printer, name, body) VALUES (%s, %s, '', %s)"
                   " ON CONFLICT (kind, printer, name) DO UPDATE SET updated_at = clock_timestamp(),"
                   " body = (jsonb_set(ops.hub_usage_state.body::jsonb, '{waiting}', to_jsonb(%s::boolean))"
                   " - CASE WHEN %s THEN ARRAY[]::text[] ELSE ARRAY['start', 'accept'] END"
                   " || CASE WHEN %s AND NOT (ops.hub_usage_state.body::jsonb ? 'start') AND %s::jsonb IS NOT NULL"
                   " THEN jsonb_build_object('start', %s::jsonb) ELSE '{}'::jsonb END)::text",
                   (KLIPPER, printer, _text({"waiting": waiting, **({"start": start} if waiting and start else {})}),
                    waiting, waiting, waiting, _text(start) if start else None, _text(start) if start else None))


def accept_gap(cursor) -> int:
    """The owner's word, on each Klipper printer that waits: go on past a gap in its history (dropped once it waits no
    more). The number of printers."""
    cursor.execute("UPDATE ops.hub_usage_state SET updated_at = clock_timestamp(),"
                   " body = (body::jsonb || jsonb_build_object('accept', true))::text"
                   " WHERE kind = %s AND (body::jsonb ->> 'waiting')::boolean", (KLIPPER,))
    return cursor.rowcount


def klipper_seen(cursor) -> int:
    """The owner has read the Checks rows: the counted jobs (COUNTS) of every printer leave them. How many there were."""
    cursor.execute("SELECT body FROM ops.hub_usage_state WHERE kind = %s FOR UPDATE", (KLIPPER,))
    total = sum(int(json.loads(body).get(field) or 0) for (body,) in cursor.fetchall() for field in COUNTS)
    cursor.execute("UPDATE ops.hub_usage_state SET updated_at = clock_timestamp(),"
                   " body = (body::jsonb - 'unidentified' - 'refused')::text WHERE kind = %s", (KLIPPER,))
    return total


def replace_addresses(cursor, addresses: dict[str, str]) -> None:
    """The addresses as they are now: {IPv4 address: the Hub's printer id}; an address of two printers is left out."""
    cursor.execute("DELETE FROM ops.hub_usage_state WHERE kind = %s", (ADDRESS,))
    for address, printer_id in sorted(addresses.items()):
        put(cursor, ADDRESS, address, "", {"printer_id": printer_id})


def printer_at(cursor, address: str) -> str | None:
    """The Hub's printer id at this address (read by the inventory service), None when the Hub has not named one."""
    cursor.execute("SELECT body FROM ops.hub_usage_state WHERE kind = %s AND printer = %s AND name = ''",
                   (ADDRESS, address))
    found = cursor.fetchone()
    if found is None:
        return None
    value = json.loads(found[0]).get("printer_id")
    return value if isinstance(value, str) and 0 < len(value) <= 100 else None
