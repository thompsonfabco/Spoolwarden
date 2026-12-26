"""ENTERPRISE_PG: what the Hub's usage keeps over a restart, in the Hub's own table (ops.hub_usage_state, 0071), as
the other modes keep it in files: the settlement plans (with the rows that wait for the owner's answer), each printer's
last-print note, the Klipper counters, and the Klipper printers' addresses for the printer listener.

A database that does not answer, or refuses, raises OSError here: to the callers it is a store that cannot be written
now, as a full disk is for a file. A mode refusal keeps its own type."""
from __future__ import annotations

import contextlib
import logging

from .. import datastore_mode, moved_store

log = logging.getLogger(__name__)  # this module's logger


@contextlib.contextmanager
def _as_os_error(what: str):
    try:
        yield
    except datastore_mode.DatastoreRefused:
        raise
    except OSError:
        raise
    except Exception as exc:  # noqa: BLE001 - the database: the caller treats it as a store it cannot use now
        raise OSError(f"the Hub's usage state cannot be {what}: {type(exc).__name__}: {exc}") from exc


def _repo():
    from ..enterprise.store.inventory_repo import hub_state

    return hub_state


def put(kind: str, printer: str, name: str, body) -> None:
    with _as_os_error("written"), moved_store.write() as tx:
        _repo().put(tx.cur, kind, printer, name, body)


def drop(kind: str, printer: str, name: str = "") -> None:
    with _as_os_error("written"), moved_store.write() as tx:
        _repo().drop(tx.cur, kind, printer, name)


def get(kind: str, printer: str, name: str = ""):
    with _as_os_error("read"), moved_store.read() as tx:
        return _repo().get(tx.cur, kind, printer, name)


def named(kind: str, name: str) -> list:
    with _as_os_error("read"), moved_store.read() as tx:
        return _repo().named(tx.cur, kind, name)


def listing(kind: str, printer: str | None = None) -> list:
    with _as_os_error("read"), moved_store.read() as tx:
        return _repo().listing(tx.cur, kind, printer)


# ---------------------------------------------------------------- plans

def put_plan(serial: str, plan: dict) -> None:
    put(_repo().PLAN, serial, plan['print_id'], plan)


def drop_plan(serial: str, print_id: str) -> None:
    drop(_repo().PLAN, serial, print_id)


def plan(print_id: str) -> dict | None:
    found = named(_repo().PLAN, print_id)
    return found[0][1] if found else None


def plan_ids(serial: str) -> list[str]:
    return [name for _, name, _ in listing(_repo().PLAN, serial)]


def plan_printers() -> list[str]:
    return sorted({printer for printer, _, _ in listing(_repo().PLAN)})


# ---------------------------------------------------------------- Klipper counters

def add_count(pid: str, field: str, n: int = 1) -> None:
    with _as_os_error("written"), moved_store.write() as tx:
        _repo().add_count(tx.cur, pid, field, n)


def set_waiting(pid: str, waiting: bool, start: dict | None = None) -> None:
    with _as_os_error("written"), moved_store.write() as tx:
        _repo().set_waiting(tx.cur, pid, waiting, start)


def accept_gap() -> int:
    with _as_os_error("written"), moved_store.write() as tx:
        return _repo().accept_gap(tx.cur)


def klipper_seen() -> int:
    with _as_os_error("written"), moved_store.write() as tx:
        return _repo().klipper_seen(tx.cur)


def forget_klipper(printer: str) -> None:
    drop(_repo().KLIPPER, printer)


def klipper_counters() -> dict[str, dict]:
    """{printer: {"unidentified": n, "refused": n, "waiting": bool, "start": {...}}} as the table keeps them (the CLI's
    `status` reads them too)."""
    return {printer: body for printer, _, body in listing(_repo().KLIPPER) if isinstance(body, dict)}


def replace_addresses(addresses: dict[str, str]) -> None:
    with _as_os_error("written"), moved_store.write() as tx:
        _repo().replace_addresses(tx.cur, addresses)
