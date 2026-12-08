"""Inventory administration the apps share and no root job is needed for: field definitions, currency, vendor edit
and deleting an unused filament or vendor. Each writes through the inventory service's REST (the 7913 client `sm`),
as spool edits do; none reaches the root helper (D17). Wire shapes: INTERFACES-wave1-builder2.md section 2."""
from __future__ import annotations

import json
import re

from ..inventory_client import InventoryError

ENTITIES = ("spool", "filament", "vendor")                    # the entities that carry field definitions
FIELD_KEYS = ("name", "order", "field_type", "unit", "default_value", "choices", "multi_choice")   # a field body's keys
VENDOR_KEYS = ("name", "comment", "empty_spool_weight", "external_id", "extra")                     # an editable vendor's keys
DEFAULT_CURRENCY = "EUR"                                      # the currency of an inventory that has none set
_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")                    # a field key
_CURRENCY = re.compile(r"[A-Za-z]{3}")                        # a currency code
REFUSED = (400, 405, 409, 422)                                # statuses of the service saying "that body is not allowed"


class Refused(ValueError):
    """The request is not allowed; `code` is the wire error code (`bad_entity`, `bad_field`, `bad_currency`)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class NotFound(LookupError):
    """The vendor or filament does not exist."""


class InUse(ValueError):
    """The filament or vendor is still used; `used_by` counts the records that use it."""

    def __init__(self, message: str, used_by: int):
        super().__init__(message)
        self.used_by = used_by


def entity(name: str) -> str:
    if name not in ENTITIES:
        raise Refused("bad_entity", f"entity must be one of {', '.join(ENTITIES)}")
    return name


def fields(sm, name: str) -> list[dict]:
    """The field definitions of an entity (the service's field-list shape)."""
    return sm.get(f"field/{entity(name)}")


def set_field(sm, name: str, key: str, body: dict) -> list[dict]:
    """Create a field, or rename or reorder it; the field list afterwards. A bad key, a type change or any other
    refusal of the service is `bad_field`."""
    entity(name)
    if not _KEY.fullmatch(key or ""):
        raise Refused("bad_field", "a field key is lower-case letters, digits and underscores, starting with a letter")
    if not isinstance(body.get("name"), str) or not body["name"].strip():
        raise Refused("bad_field", "name is required")
    send = {k: body[k] for k in FIELD_KEYS if k in body}
    if "field_type" not in send and not any(f.get("key") == key for f in sm.get(f"field/{name}")):
        raise Refused("bad_field", "field_type is required for a new field")      # an existing field may be renamed or reordered without it
    try:
        sm.post(f"field/{name}/{key}", send)
    except InventoryError as e:
        if e.status in REFUSED:
            raise Refused("bad_field", str(_body(e).get("message") or "the field cannot be changed that way")) from None
        raise
    return sm.get(f"field/{name}")


def _body(e: InventoryError) -> dict:
    """The refusal's JSON object; empty when the service sent something else (a non-JSON 409)."""
    return e.body if isinstance(e.body, dict) else {}


def currency(sm) -> str:
    """The inventory's currency code; `DEFAULT_CURRENCY` when none is set."""
    try:
        value = json.loads((sm.get("setting/currency") or {}).get("value"))
    except InventoryError as e:
        if e.status == 404:             # no setting yet: the default; any other refusal is an error, not "EUR"
            return DEFAULT_CURRENCY
        raise
    except (TypeError, ValueError):
        return DEFAULT_CURRENCY
    return value if isinstance(value, str) and _CURRENCY.fullmatch(value) else DEFAULT_CURRENCY


def set_currency(sm, code) -> str:
    """Set the currency; the code stored. Not a three-letter code is `bad_currency`."""
    if not isinstance(code, str) or not _CURRENCY.fullmatch(code.strip()):
        raise Refused("bad_currency", "currency is a three-letter code such as EUR or USD")
    code = code.strip().upper()
    try:
        sm.post("setting/currency", {"value": json.dumps(code)})
    except InventoryError as e:
        if e.status in REFUSED:
            raise Refused("bad_currency", str(_body(e).get("message") or "that currency is not accepted")) from None
        raise
    return code


def update_vendor(sm, vendor_id: int, body: dict) -> dict:
    """Edit a vendor (`PATCH /vendor/{id}`); NotFound when there is none."""
    send = {k: body[k] for k in VENDOR_KEYS if k in body}
    if not send:
        raise ValueError("nothing to change: send name, comment, empty_spool_weight, external_id or extra")
    if "name" in send and (not isinstance(send["name"], str) or not send["name"].strip()):
        raise ValueError("name must not be empty")
    try:
        return sm.patch(f"vendor/{int(vendor_id)}", send)
    except InventoryError as e:
        if e.status == 404:
            raise NotFound(f"no vendor {vendor_id}") from None
        raise


def delete(sm, kind: str, record_id: int) -> None:
    """Delete an unused filament or vendor. NotFound when there is none; InUse (with `used_by`) when records use it."""
    try:
        sm.delete(f"{kind}/{int(record_id)}")
    except InventoryError as e:
        if e.status == 404:
            raise NotFound(f"no {kind} {record_id}") from None
        if e.status == 409:
            used = _body(e).get("used_by")
            raise InUse(str(_body(e).get("message") or f"this {kind} is still used"),
                        used if isinstance(used, int) and not isinstance(used, bool) else 0) from None
        raise
