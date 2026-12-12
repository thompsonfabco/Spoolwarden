"""Resolve the current scoped binding in one fresh sealed snapshot."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Binding:
    endpoint: str          # Public virtual identity.
    revision: int          # Invalidate every cursor on reconfiguration.
    source: str | None     # Private physical registration, never serialized.
    generation: int | None # Reviewed hardware registration generation.
    epoch: str | None      # Store continuity fence, never serialized.
    scope: tuple           # Effective role and policy version of the current reader.
    enrollment: int | None # Invalidated by any enrollment change even when a printer ID is reused.
    reason: str | None     # Public reason when physical facts are unavailable.


def resolve(tx, endpoint, scope):
    tx.cur.execute("SELECT e.revision,e.kind,b.printer_id,p.registry_generation,binding.event_epoch,binding.enrollment "
                   "FROM v_self.production_gateway_endpoint e LEFT JOIN v_self.production_endpoint b "
                   "ON e.endpoint_id=b.endpoint_id AND e.revision=b.revision AND e.kind='physical' "
                   "LEFT JOIN v_self.production_profile p ON p.printer_id=b.printer_id "
                   "LEFT JOIN LATERAL ctx.production_gateway_binding(e.endpoint_id) binding ON true WHERE e.endpoint_id=%s", (endpoint,))
    row = tx.cur.fetchone()
    if not row:
        return None
    revision, kind, printer_id, generation, epoch, enrollment = row
    return _binding(endpoint, revision, kind, printer_id, generation, epoch, enrollment, scope)


def _binding(endpoint, revision, kind, printer_id, generation, epoch, enrollment, scope):
    reason = None
    if not epoch:
        reason = "review_required"
    elif kind == "pool":
        reason = "pooled_endpoint"
    elif not printer_id or not generation:
        reason = "unavailable"
    return Binding(str(endpoint), revision, printer_id if not reason else None, generation if not reason else None,
                   str(epoch) if epoch else None, scope, enrollment, reason)


def status_context(tx, endpoint):
    """The endpoint's reviewed binding facts and active attempt for a user or a bound service account, or None."""
    tx.cur.execute("SELECT ctx.production_gateway_status_context(%s::uuid)", (str(endpoint),))
    row = tx.cur.fetchone()
    return row[0] if row and row[0] is not None else None


def binding_from_context(endpoint, context, scope):
    """The same Binding resolve() builds, from a status context (the path a service account takes)."""
    return _binding(endpoint, context["revision"], context["kind"], context["printer_id"],
                    context["registry_generation"], context["event_epoch"], context["enrollment"], scope)


def enrollments(tx, ids):
    tx.cur.execute("SELECT printer_id,generation,changed_at FROM api.production_gateway_enrollments(%s::text[])", (ids,))
    return {pid: (generation, changed.timestamp()) for pid, generation, changed in tx.cur.fetchall()}
