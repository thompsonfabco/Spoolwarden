-- kind: expand
-- RTA-X0027: the browser can read one exact current attempt observation before sending a manual control.
-- The existing enqueue and physical-send admission functions keep their current checks and grants.

-- The context role cannot use the API schema. This read-only bridge can reuse the existing eligibility
-- predicate without giving that role access to mutation functions or the raw printer checkpoint.
CREATE FUNCTION production.setup_control_observation(
  p_attempt uuid, p_action text, p_revision bigint, p_epoch uuid
) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT o.observation_id
  FROM production.attempt a
  JOIN production.observation_checkpoint c ON c.printer_id = a.printer_id
  JOIN production.run_observation o ON o.attempt_id = a.attempt_id AND o.occurred_at = c.last_report
  WHERE a.attempt_id = p_attempt
    AND api.production_manual_control_eligible(
      p_action, p_attempt, p_revision, o.observation_id, p_action = 'resume', p_epoch)
  LIMIT 1
$$;
REVOKE ALL ON FUNCTION production.setup_control_observation(uuid, text, bigint, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION production.setup_control_observation(uuid, text, bigint, uuid) TO sw_ctx;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_setup_control_proof(
  p_attempt uuid, p_action text, p_epoch uuid
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT jsonb_build_object(
    'attempt_id', a.attempt_id,
    'revision', a.revision,
    'state', a.state,
    'observation_id', observation.id,
    'circuit_id', circuit.circuit_id,
    'circuit_revision', circuit.revision
  )
  FROM production.attempt a
  JOIN production.plate pl ON pl.plate_id = a.plate_id
  JOIN production.job j ON j.job_id = pl.job_id AND j.owner_id = a.owner_id
  JOIN production.printer_profile p ON p.printer_id = a.printer_id AND p.owner_id = a.owner_id
  CROSS JOIN LATERAL (
    SELECT production.setup_control_observation(a.attempt_id, p_action, a.revision, p_epoch) AS id
  ) observation
  LEFT JOIN LATERAL (
    SELECT b.circuit_id, b.revision
    FROM production.circuit_binding b
    JOIN production.circuit_guard g USING (circuit_id, revision)
    WHERE p_action = 'resume' AND b.active AND b.printer_id = a.printer_id
      AND production.static_circuit(a.printer_id, b.circuit_id, b.revision)
  ) circuit ON true
  WHERE a.attempt_id = p_attempt
    AND p_action IN ('pause', 'cancel', 'resume')
    AND ctx.kind() = 'user' AND ctx.has('production.jobs.view', 1::smallint)
    AND ctx.production_execution_actor(p_action, a.owner_id) IS NOT NULL
    AND ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), p.pool_id)
    AND observation.id IS NOT NULL
    AND (p_action <> 'resume' OR circuit.circuit_id IS NOT NULL)
$$;
REVOKE ALL ON FUNCTION ctx.production_setup_control_proof(uuid, text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_setup_control_proof(uuid, text, uuid) TO sw_service_r;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
