"""ENTERPRISE_PG: the Hub's usage ledger through the native service. The Hub writes nothing in the `inventory` schema:
each row goes out as a keyed request kept in the Hub's outbox before it is sent (`inventory.outbox`), and the native
service writes the debit, the ledger row, the audit row and the receipt in one transaction.

Keys (one per row and printer, so printers with the same job id never collide):
  use:<printer>:<entry id>            the row's debit, or the row itself when nothing is taken off
  use:<printer>:<entry id>:row        the row alone when its `use:` key holds a debit that was sent or kept (a
                                      refused debit, or grams the owner says were off)
  undo:<printer>:<entry id>           gives back what `use:<printer>:<entry id>` took, with the grams its row recorded

A key that is sent again (a printer event repeated, a Hub restart, a lost answer, two workers) gets the first answer and
writes nothing. Reads go through the service's GET routes too (`inventory_r`/`inventory_w` only read the ledger)."""
from __future__ import annotations

from urllib.parse import urlencode

from .. import config, moved_store
from ..inventory_client import InventoryClient

BAMBU = "bambu"         # the source kind of the Hub's own settlement rows
MOONRAKER = "moonraker"     # the source kind of Klipper job rows
FIELDS = ("at", "job", "file", "started", "ended", "status", "outcome", "filament_mm", "grams", "spool_id", "slot",
          "observe", "material", "vendor", "name", "color_hex", "printer_name", "error", "inventory_authority",
          "spool_registered", "price_amount", "price_weight_g", "price_currency", "price_source", "print_id", "run",
          "used_before", "event_material", "why", "earlier")    # what a row may carry to the service; the rest stays in
                                                                # the Hub (`why`, `earlier`: migration 0069)


def active() -> bool:
    """The ledger is the native service's (ENTERPRISE_PG): no usage file is opened."""
    return moved_store.in_database("I22")


def use_key(printer: str, entry_id: str) -> str:
    return f"use:{printer}:{entry_id}"


def undo_key(printer: str, entry_id: str) -> str:
    return f"undo:{printer}:{entry_id}"


def _dataset() -> str:
    from ..inventory_identity import authority_id

    return authority_id(config.load())


def _row(printer: str, entry: dict, source_kind: str) -> dict:
    row = {name: entry[name] for name in FIELDS if entry.get(name) is not None}
    row.update(source_kind=source_kind, printer_id=printer, id=entry["id"])
    if "observe" in row:
        row["observe"] = bool(row["observe"])
    return row


def _debit(printer: str, entry: dict, material) -> tuple:
    row = _row(printer, {**entry, **({"event_material": material} if material else {})}, BAMBU)
    return (use_key(printer, entry["id"]), "PUT", f"spool/{int(entry['spool_id'])}/use",
            {"use_weight": entry["grams"], "usage": row})


def _record(printer: str, entry: dict, state: str, source_kind: str, spent: bool) -> tuple:
    key = use_key(printer, entry["id"]) + (":row" if spent else "")
    return key, "POST", "usage", {"usage": _row(printer, entry, source_kind), "state": state}


def debit(printer: str, entry: dict, *, material=None) -> dict:
    """Take the row's grams off its spool, with the row: the spool as the service answers it."""
    from ..inventory import outbox

    return outbox.send(*_debit(printer, entry, material), dataset_id=_dataset())


def keep_debit(printer: str, entry: dict, *, material=None) -> None:
    """Keep the row's debit before anything of its print is sent: a stop between allocations leaves it to the next
    start, which sends it once under its key."""
    from ..inventory import outbox

    outbox.keep(*_debit(printer, entry, material), dataset_id=_dataset())


def withdraw_debit(printer: str, entry_id: str) -> bool:
    """A kept debit that is not to be sent (its spool changed before it went): False when it was sent already."""
    from ..inventory import outbox

    return outbox.withdraw(use_key(printer, entry_id))


def debit_pending(printer: str, entry_id: str) -> bool:
    """The row's kept debit is still to be sent to this inventory (by a send of its spool or the Hub's start)."""
    from ..inventory import outbox

    return outbox.is_pending(use_key(printer, entry_id), dataset_id=_dataset())


def recorded_already(exc) -> bool:
    """The answer says the ledger has this row already: under another key (409 `usage_recorded`), or the key was done
    long ago (410)."""
    body = getattr(exc, "body", None)
    return getattr(exc, "status", None) == 410 or (
        getattr(exc, "status", None) == 409 and isinstance(body, dict) and body.get("code") == "usage_recorded")


def record(printer: str, entry: dict, *, state: str = "noted", source_kind: str = BAMBU, spent=False) -> dict:
    """A row that takes nothing off (a Klipper job, a print with nothing to deduct, grams the owner says are off, or a
    refused debit); `spent`: its `use:` key holds a debit already. The row as the service keeps it."""
    from ..inventory import outbox

    return outbox.send(*_record(printer, entry, state, source_kind, spent), dataset_id=_dataset())


def record_kept_first(printer: str, entry: dict, *, source_kind: str = MOONRAKER) -> dict:
    """`record`, but a request already kept under the row's key goes out as it was kept: an entry built again later (a
    catch-up has less to go on than the job's end had) would differ from it and be refused as another request."""
    from ..inventory import outbox

    answer = outbox.resend_kept(use_key(printer, entry["id"]), dataset_id=_dataset())
    return answer if answer is not None else record(printer, entry, source_kind=source_kind)


def keep_record(printer: str, entry: dict, *, source_kind: str = BAMBU) -> None:
    """Keep a row that takes nothing off before anything of its print is sent."""
    from ..inventory import outbox

    outbox.keep(*_record(printer, entry, "noted", source_kind, False), dataset_id=_dataset())


def give_back(printer: str, entry: dict) -> dict:
    """Give back the grams the row's debit took, once: the spool as the service answers it."""
    from ..inventory import outbox

    return outbox.send(undo_key(printer, entry["id"]), "PUT", f"spool/{int(entry['spool_id'])}/use",
                       {"use_weight": -float(entry["grams"])}, dataset_id=_dataset(),
                       reverses=use_key(printer, entry["id"]))


def _client() -> InventoryClient:
    from ..inventory_backends import NATIVE_URL

    return InventoryClient(NATIVE_URL)


def rows(printer: str, since: str | None = None) -> list[dict]:
    """The printer's rows from the month `since` ("2026-11") on, oldest first, with the open ones."""
    query = {"printer": printer, **({"since": since} if since else {})}
    return list(_client().get("usage?" + urlencode(query)) or [])


def find(entry_id: str) -> list[dict]:
    """The rows with this entry id (none, or one per printer that has it)."""
    return list(_client().get("usage?" + urlencode({"entry": entry_id})) or [])


def marker(printer: str) -> dict:
    """The last Klipper job recorded for the printer, `{}` when none is: where the job log takes up again."""
    return dict(_client().get("usage/marker?" + urlencode({"printer": printer})) or {})


def printers() -> list[tuple[str, str]]:
    """(printer id, source kind) of every printer the ledger has rows of."""
    return [(row["printer_id"], row["source_kind"]) for row in (_client().get("usage/printers") or [])]


def has_receipt(printer: str, entry_id: str) -> bool:
    """Whether the row's debit (`use:<printer>:<entry id>`) reached the service and was done (the Hub's own receipts:
    the route names the producer `hub` when no other is given)."""
    found = _client().get("usage/receipt?" + urlencode({"key": use_key(printer, entry_id)}))
    return bool((found or {}).get("receipt"))


def file_record(row: dict) -> dict:
    """A ledger row in the form of the month files' records (`usage._read`)."""
    out = {name: row.get(name) for name in FIELDS if row.get(name) is not None}
    out["id"], out["observe"] = row["id"], bool(row.get("observe"))
    for name in ("grams", "spool_id", "slot", "job"):
        out.setdefault(name, None)
    if row.get("state") in ("planned", "sending", "uncertain"):
        out["error"] = "deduction_uncertain"
    return out
