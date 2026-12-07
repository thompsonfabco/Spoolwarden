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
    reason = None
    if not epoch:
        reason = "review_required"
    elif kind == "pool":
        reason = "pooled_endpoint"
    elif not printer_id or not generation:
        reason = "unavailable"
    return Binding(str(endpoint), revision, printer_id if not reason else None, generation if not reason else None,
                   str(epoch) if epoch else None, scope, enrollment, reason)

def enrollments(tx, ids):
    tx.cur.execute("SELECT printer_id,generation,changed_at FROM api.production_gateway_enrollments(%s::text[])", (ids,))
    return {pid: (generation, changed.timestamp()) for pid, generation, changed in tx.cur.fetchall()}
