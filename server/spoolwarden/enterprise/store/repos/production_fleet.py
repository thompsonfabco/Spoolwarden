"""Production fleet projections from security-barrier views in a fresh user transaction."""

# Static SQL query listing scoped production fleet printers with observation freshness and status filter.
_FLEET_LIST_SQL = """
  SELECT * FROM (
    SELECT p.printer_id,p.owner_id,p.project_id,p.pool_id,p.revision,p.registry_generation,
      o.family,o.sampled_at,o.last_report,o.last_state,
      CASE WHEN o.sampled_at IS NULL THEN 'unknown'
           WHEN o.sampled_at > statement_timestamp() OR o.last_report > statement_timestamp() THEN 'unknown'
           WHEN o.connectivity='online' AND (o.last_report IS NULL OR
                 o.last_report < statement_timestamp()-interval '15 seconds') THEN 'stale'
           WHEN o.sampled_at < statement_timestamp()-interval '60 seconds' THEN 'stale'
           ELSE o.connectivity END AS connectivity,
      greatest(0,least(15000,extract(epoch FROM o.last_report+interval '15 seconds'-statement_timestamp())*1000))::integer
    FROM v_self.production_profile p LEFT JOIN v_self.production_observation o
      ON o.printer_id=p.printer_id AND o.registry_generation=p.registry_generation
  ) f WHERE (CAST(%s AS text) IS NULL OR connectivity=%s)
  ORDER BY printer_id LIMIT %s OFFSET %s
"""

# Static SQL query fetching a single scoped production fleet printer with observation freshness.
_FLEET_GET_SQL = """
  SELECT p.printer_id,p.owner_id,p.project_id,p.pool_id,p.revision,p.registry_generation,
    o.family,o.sampled_at,o.last_report,o.last_state,
    CASE WHEN o.sampled_at IS NULL THEN 'unknown'
         WHEN o.sampled_at > statement_timestamp() OR o.last_report > statement_timestamp() THEN 'unknown'
         WHEN o.connectivity='online' AND (o.last_report IS NULL OR
               o.last_report < statement_timestamp()-interval '15 seconds') THEN 'stale'
         WHEN o.sampled_at < statement_timestamp()-interval '60 seconds' THEN 'stale'
         ELSE o.connectivity END AS connectivity,
    greatest(0,least(15000,extract(epoch FROM o.last_report+interval '15 seconds'-statement_timestamp())*1000))::integer
  FROM v_self.production_profile p LEFT JOIN v_self.production_observation o
    ON o.printer_id=p.printer_id AND o.registry_generation=p.registry_generation
  WHERE p.printer_id=%s
"""


def _printer(row):
    pid, owner, project, pool, revision, generation, family, sampled, reported, execution, connectivity, remaining_ms = row
    return {"id": pid, "owner_id": owner, "project_id": project, "pool_id": pool, "revision": revision,
            "generation": generation, "family": family, "connectivity": connectivity,
            "fresh_for_ms": remaining_ms if connectivity == "online" else 0,
            "execution": execution if connectivity == "online" else "unknown", "readiness": "unconfirmed",
            "sampled_at": sampled.isoformat() if sampled else None, "reported_at": reported.isoformat() if reported else None}


def read(tx, printer_id, status, offset, limit):
    tx.cur.execute("SELECT ctx.has('production.fleet.view',1::smallint),ctx.has('production.jobs.view',1::smallint)")
    fleet, jobs = tx.cur.fetchone()
    if not fleet:
        return None, 403
    if printer_id is None:
        tx.cur.execute(_FLEET_LIST_SQL, (status, status, limit + 1, offset))
        rows = tx.cur.fetchall()
        return {"printers": [_printer(row) for row in rows[:limit]], "more": len(rows) > limit}, 200
    tx.cur.execute(_FLEET_GET_SQL, (printer_id,))
    row = tx.cur.fetchone()
    if not row:
        return None, 404
    result = _printer(row)
    if jobs:
        tx.cur.execute("SELECT run_id,started_at,ended_at,last_state FROM v_self.production_run "
                       "WHERE printer_id=%s AND registry_generation=%s ORDER BY started_at DESC,run_id "
                       "LIMIT %s OFFSET %s", (printer_id, row[5], limit + 1, offset))
        runs = tx.cur.fetchall()
        result["runs"] = [{"id": str(rid), "started_at": start.isoformat(), "ended_at": end.isoformat() if end else None,
                           "state": state} for rid, start, end, state in runs[:limit]]
        result["more"] = len(runs) > limit
    return result, 200


def pool_visible(tx, pool_id: str) -> bool | None:
    """Whether the caller's fleet scope holds a printer of the pool; None without the fleet right."""
    tx.cur.execute("SELECT ctx.production_pool_visible(%s)", (pool_id,))
    return tx.cur.fetchone()[0]


def scope_holds_printer(tx, printer_id: str) -> bool:
    """Whether the caller's production scope holds the printer; every printer while the scope is off."""
    tx.cur.execute("SELECT ctx.production_scope_holds_printer(%s)", (printer_id,))
    return bool(tx.cur.fetchone()[0])
