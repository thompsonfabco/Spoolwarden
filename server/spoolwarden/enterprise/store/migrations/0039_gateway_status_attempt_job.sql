-- kind: expand
-- RTA-X0083: the gateway status attempt block names the job its attempt belongs to (job_id), so a client that
-- pauses, resumes or cancels a named job can check that the printer's current attempt is that job.
-- Replaces only ctx.production_gateway_status_context(uuid) from 0034; the body is unchanged apart from the
-- added key, so the owner, SECURITY DEFINER, search_path, scoping and execute rights stay as they were.

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE OR REPLACE FUNCTION ctx.production_gateway_status_context(p_endpoint uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT jsonb_build_object(
    'revision', e.revision,
    'kind', e.kind,
    'printer_id', b.printer_id,
    'registry_generation', p.registry_generation,
    'event_epoch', bound.event_epoch,
    'enrollment', bound.enrollment,
    'attempt', CASE WHEN e.kind = 'physical' THEN (
      SELECT jsonb_build_object('attempt_id', a.attempt_id, 'attempt_revision', a.revision, 'state', a.state,
               'observation_id', (
                 SELECT o.observation_id FROM production.run_observation o
                  WHERE o.attempt_id = a.attempt_id
                    AND o.identity_proof IN ('correlated_run', 'reconciled_run')
                    AND o.run_identity = a.run_identity
                  ORDER BY o.occurred_at DESC, o.recorded_at DESC, o.observation_id
                  LIMIT 1),
               'job_id', (SELECT pl.job_id FROM production.plate pl WHERE pl.plate_id = a.plate_id))
        FROM production.attempt a
       WHERE a.printer_id = b.printer_id AND a.owner_id = e.owner_id
         AND a.state IN ('staging', 'staged', 'starting', 'running', 'paused')
         AND ctx.production_gateway_scope_match(a.owner_id, nullif(a.project_key, ''), p.pool_id)
         AND (ctx.kind() IS DISTINCT FROM 'service_account' OR EXISTS (
               SELECT 1 FROM production.gateway_client_binding gb
                WHERE gb.service_account_id = nullif((ctx._get())[6], '')
                  AND gb.enabled AND gb.revoked_at IS NULL
                  AND (cardinality(gb.allowed_projects) = 0 OR a.project_key = ANY(gb.allowed_projects))))
       ORDER BY (a.state IN ('running', 'paused')) DESC, a.attempt_id
       LIMIT 1
    ) END
  )
  FROM production.gateway_endpoint e
  LEFT JOIN production.endpoint_binding b ON b.endpoint_id = e.endpoint_id AND b.revision = e.revision AND e.kind = 'physical'
  LEFT JOIN production.printer_profile p ON p.printer_id = b.printer_id
  LEFT JOIN LATERAL (
    SELECT c.event_epoch, coalesce(v.generation, 0) AS enrollment
      FROM production.control c
      LEFT JOIN production.endpoint_target_revision v ON v.kind = 'physical' AND v.target_id = b.printer_id
     WHERE c.singleton AND NOT c.recovery_hold
       AND e.binding_digest IS NOT NULL
       AND e.binding_digest = ctx._production_endpoint_digest(e.kind, coalesce(b.printer_id, e.pool_id), e.owner_id)
  ) bound ON true
  WHERE e.endpoint_id = p_endpoint
    AND ctx.production_gateway_endpoint_target(p_endpoint) IS NOT NULL
$$;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
