"""Link released usage-reader evidence; the original writer owns all inventory changes."""
from decimal import Decimal, InvalidOperation
from datetime import datetime
import hashlib
import json

from ... import inventory_identity
from ...inventory_backends import configured_client
from ...inventory_port import inventory_provider
from ...inventory_client import InventoryError
from ...enterprise.store.repos import production_usage


def evidence(row, family, selected, current, generation):
    origin = row.get("inventory_authority")
    spool = row.get("spool_id")
    marker = row.get("spool_registered")
    try:
        grams = Decimal(str(row.get("grams")))
        if not grams.is_finite() or not 0 <= grams <= 10**12 or grams != grams.quantize(Decimal("0.001")):
            grams = None
    except (ValueError, InvalidOperation):
        grams = None
    status = "unknown"
    if origin != selected or not origin or not marker or current is None:
        status = "unverified"
    elif current.get("inventory_authority") != origin or current.get("spool_registered") != marker:
        status = "identity_mismatch"
    elif row.get("undone") is True:
        status = "undone"
    elif grams is not None and not row.get("error") and not row.get("observe"):
        if family == "bambu" and row.get("observe") is False:
            status = "writer_confirmed"
        elif family == "klipper" and row.get("source") == "moonraker":
            status = "reported_estimate"
    fact = {"id": row["id"], "authority": origin, "marker": marker,
            "spool": str(spool) if type(spool) is int else None, "grams": str(grams) if grams is not None else None}
    revision = {**fact, "undone": row.get("undone"), "error": row.get("error"), "observe": row.get("observe"),
                "run": row.get("print_id") if family == "bambu" else row.get("job"),
                "at": row.get("at") if family == "bambu" else row.get("ended")}
    fact["revision"] = hashlib.sha256(json.dumps(revision, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    try:
        when = datetime.fromisoformat(row["at"].replace("Z","+00:00")).timestamp() if family=="bambu" else row["ended"]
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError):
        when = None
    return {**fact, "status": status, "generation": generation,"at":when,"run":revision["run"]}


def import_batch(writer, cfg, pid, generation, epoch, enrollment, family, rows):
    if not rows or cfg.get("inventory_backend", "spoolman") not in {"native", "spoolman"}:
        return
    with writer.task("production_ingest") as tx:
        approved = production_usage.authority(tx)
    if not approved:
        return
    selected = inventory_identity.authority_id(cfg)
    port = inventory_provider(configured_client(cfg, timeout=3))
    observed = {}
    facts = []
    for row in rows:
        spool = row.get("spool_id")
        if (selected == approved[0] and row.get("inventory_authority") == selected
                and type(spool) is int and spool > 0 and spool not in observed):
            try:
                current = port.get_spool(spool)
                observed[spool] = inventory_identity.observation(current) if current.get("id") == spool else {}
            except (InventoryError, ValueError, OSError):
                observed[spool] = None
        facts.append(evidence(row, family, selected, observed.get(spool) if type(spool) is int else None, approved[1]))
    with writer.task("production_ingest") as tx:
        for fact in facts:
            production_usage.ingest(tx, pid, generation, epoch, enrollment, family, fact)

# Fair bounded sweep positions; immutable database identities make a restarted sweep repeat-safe.
_after = ""
_offsets = {}


def tick():
    from ... import demo
    from ...bridge import registry
    from ...enterprise import store
    from ...enterprise.store.repos import production_gateway_status, production_runs
    from ...modules import ModuleError
    from . import service
    from .external_runs import _references

    global _after
    try:
        cfg = service.require_capability("core", during_drain=True)
    except ModuleError:
        return
    if demo.is_on() or not service.capability_enabled("manual_execution", cfg, during_drain=True) or not cfg.get("spoolman_url"):
        return
    writer = store.get().write
    with writer.task("production_ingest") as tx:
        if not production_usage.authority(tx):
            return
        targets = production_runs.targets(tx, _after)[:1]
        enrollments = production_gateway_status.enrollments(tx, [r[0] for r in targets])
    if not targets:
        _after = ""
        return
    pid, generation, epoch = targets[0]
    _after = pid
    printer = registry.load().get(pid)
    if printer is None or pid not in enrollments:
        _offsets.pop(pid, None)
        return
    rows = []
    _, following = _references(printer.family, pid, _offsets.get(pid, 0), rows, limit=8)
    import_batch(writer, cfg, pid, generation, epoch, enrollments[pid][0], printer.family, rows)
    if following:
        _offsets[pid] = following
    else:
        _offsets.pop(pid, None)
