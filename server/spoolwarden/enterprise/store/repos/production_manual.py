"""Scoped manual planning storage. Authoritative inventory reads finish before opening a write transaction."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

from ....inventory_identity import observation
from ....inventory_client import InventoryError


def _digest(value):
    wire = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(wire.encode()).hexdigest()


def issue_context(tx, *, project, destination, key, canonical_payload):
    from ....plugins.print_management import admission_anchor
    anchor = admission_anchor.read()
    if anchor is None:
        return None
    if not isinstance(canonical_payload, dict) or set(canonical_payload) & {
            "admission_context_id", "admission_epoch", "idempotency_key"}:
        raise ValueError("expected a normalized submission payload without transport fields")
    tx.cur.execute("SELECT api.production_issue_context(%s,%s,%s,%s,%s)",
                   (anchor, project, destination, key, _digest(canonical_payload)))
    return tx.cur.fetchone()[0]


def submission_status(tx, *, context, project, destination, key, canonical_payload):
    from ....plugins.print_management import admission_anchor
    tx.cur.execute("SELECT * FROM ctx.production_submission_status(%s,%s,%s,%s,%s,%s)",
                   (context, admission_anchor.read(), project, destination, key, _digest(canonical_payload)))
    return tx.cur.fetchone()


def circuit_eligible(tx, printer_id, expected_revision):
    tx.cur.execute("SELECT ctx.production_circuit_eligible(%s,%s)", (printer_id, expected_revision))
    return tx.cur.fetchone()[0]


def _decimal(value):
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    return number if number.is_finite() else None


def capture_material_basis(provider, *, authority, spool_id, marker, currency, currency_revision, usage_input_id,
                           rates=None):
    """Capture an observed total spool price against initial grams and the reviewed authority currency."""
    if type(spool_id) is not int or spool_id < 1 or not all(isinstance(v, str) and v for v in (
            authority, marker, usage_input_id)):
        raise ValueError("a registered inventory identity is required")
    evidence = {"authority": authority, "spool": str(spool_id), "marker": marker, "usage_input_id": usage_input_id,
                "rates": rates if rates is not None else {k: {"missing_reason": "not_configured"}
                    for k in ("tariff", "labor", "machine", "overhead")}}
    try:
        row = provider.get_spool(spool_id)
    except (InventoryError, OSError, TimeoutError):
        return {**evidence, "missing_reason": "authority_unavailable"}
    except ValueError:
        return {**evidence, "missing_reason": "unverified_revision"}
    if (not isinstance(row, dict) or row.get("id") != spool_id or observation(row) !=
            {"inventory_authority": authority, "spool_registered": marker}):
        return {**evidence, "missing_reason": "unverified_revision"}
    if row.get("price") is None or row.get("initial_weight") is None or not currency:
        return {**evidence, "missing_reason": "not_reported"}
    price, grams = _decimal(row["price"]), _decimal(row["initial_weight"])
    if (price is None or not 0 <= price < Decimal("1e16") or grams is None or not 0 < grams < Decimal("1e12")
            or not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency)):
        return {**evidence, "missing_reason": "invalid_source"}
    if not isinstance(currency_revision, str) or not currency_revision:
        return {**evidence, "missing_reason": "unverified_revision"}
    # The authority may not offer a row revision. Retain a versioned fingerprint of the values we actually read.
    revision = _digest(["spool-price-v1", authority, spool_id, marker, str(price), str(grams), currency, currency_revision])
    return {**evidence, "effective_at": datetime.now(timezone.utc).isoformat(), "source_revision": revision,
            "price": str(price), "unit": "spool", "priced_grams": str(grams), "currency": currency,
            "currency_revision": currency_revision}


def prepare_attempt(*, provider, attempt, plate, approval, qualification, **basis_inputs):
    """Persist the first cost basis with a planned attempt. The execution gate is a separate operation."""
    from psycopg.types.json import Jsonb
    from ....plugins.print_management import service
    from ... import store

    service.require_capability("manual_execution")
    basis = capture_material_basis(provider, **basis_inputs)
    with store.get("service").write.task("production_cost_capture") as tx:
        tx.cur.execute("SELECT api.production_prepare_attempt(%s,%s,%s,%s,%s)",
                       (attempt, plate, approval, qualification, Jsonb(basis)))
        return tx.cur.fetchone()[0]


def cost_basis(tx, attempt):
    tx.cur.execute("SELECT source_price,source_unit,priced_grams,currency,price_per_g,source_revision,"
                   "currency_revision,effective_at,captured_at,authority_id,source_spool_id,registration_marker,usage_input_id,"
                   "missing_reason,rate_evidence FROM v_self.production_cost_basis_snapshot WHERE attempt_id=%s", (attempt,))
    row = tx.cur.fetchone()
    return dict(zip((col.name for col in tx.cur.description), row)) if row else None
