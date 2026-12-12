-- kind: expand
-- RTA-X0039: pool labels are public and may repeat across owners. For pool rows,
-- pool_id is that label and scope_id is the physical key retained by the legacy
-- indexes. Existing attributable rows keep their keys and immutable grants.

LOCK TABLE production.automation_latch, production.automation_grant IN ACCESS EXCLUSIVE MODE;

-- Legacy pool resolution used a globally selected printer. Preserve an active
-- latch only when the grant, latch, and current scope catalog agree, and no
-- second owner or project could have been the original pool target.
WITH verified AS (
  SELECT al.active_grant_id
  FROM production.automation_latch al
  JOIN production.automation_grant ag ON ag.grant_id = al.active_grant_id
  WHERE al.armed AND ag.revoked_at IS NULL
    AND (al.owner_id, al.project_key, al.scope_kind, al.scope_id, al.latch_generation)
        = (ag.owner_id, ag.project_key, ag.scope_kind, ag.scope_id, ag.arm_generation)
    AND al.pool_id IS NOT DISTINCT FROM ag.pool_id
    AND (
      (al.scope_kind = 'site' AND al.scope_id = al.owner_id AND al.pool_id IS NULL
        AND al.project_key = '' AND ag.printer_id IS NULL)
      OR (al.scope_kind = 'printer' AND ag.printer_id = al.scope_id AND EXISTS (
        SELECT 1 FROM production.printer_profile p
        WHERE p.printer_id = al.scope_id AND p.owner_id = al.owner_id
          AND coalesce(p.project_id, '') = al.project_key AND p.pool_id IS NOT DISTINCT FROM al.pool_id
      ))
      OR (al.scope_kind = 'pool' AND al.pool_id = al.scope_id AND ag.printer_id IS NULL
        AND EXISTS (
          SELECT 1 FROM production.printer_profile p
          WHERE p.pool_id = al.pool_id AND p.owner_id = al.owner_id AND coalesce(p.project_id, '') = al.project_key
          UNION ALL
          SELECT 1 FROM production.scope_pool_map pm
          WHERE pm.pool_id = al.pool_id AND pm.owner_id = al.owner_id AND pm.project_key = al.project_key
        )
        AND NOT EXISTS (
          SELECT 1 FROM production.printer_profile p
          WHERE p.pool_id = al.pool_id AND (p.owner_id, coalesce(p.project_id, '')) <> (al.owner_id, al.project_key)
          UNION ALL
          SELECT 1 FROM production.scope_pool_map pm
          WHERE pm.pool_id = al.pool_id AND (pm.owner_id, pm.project_key) <> (al.owner_id, al.project_key)
        ))
    )
)
UPDATE production.automation_latch al
SET armed = false, active_grant_id = NULL, latch_generation = latch_generation + 1,
    disarmed_at = clock_timestamp(), disarmed_by = 'owner_scope_migration',
    disarm_reason = 'legacy scope could not be verified'
WHERE al.armed AND NOT EXISTS (
  SELECT 1 FROM verified WHERE verified.active_grant_id = al.active_grant_id
);

UPDATE production.automation_grant ag
SET revoked_at = clock_timestamp(), revoked_by = 'owner_scope_migration',
    revoke_reason = 'legacy scope could not be verified'
WHERE ag.revoked_at IS NULL AND NOT EXISTS (
  SELECT 1 FROM production.automation_latch al WHERE al.armed AND al.active_grant_id = ag.grant_id
);

CREATE UNIQUE INDEX automation_latch_owner_pool
  ON production.automation_latch(owner_id, pool_id)
  WHERE scope_kind = 'pool';

CREATE UNIQUE INDEX automation_grant_owner_pool_active
  ON production.automation_grant(owner_id, pool_id)
  WHERE scope_kind = 'pool' AND revoked_at IS NULL;

-- A scoped operator can disarm their assigned pool. Existing callers can omit
-- owner selection when exactly one authorized owner/project matches.
CREATE FUNCTION production.automation_pool_scope(p_action text, p_pool text, p_owner text)
RETURNS TABLE(owner_id text, project_key text)
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
  WITH existing_latch AS (
    SELECT al.owner_id, al.project_key FROM production.automation_latch al
    WHERE p_action = 'disarm' AND al.scope_kind = 'pool' AND al.pool_id = p_pool
  ), catalog_scope AS (
    SELECT p.owner_id, coalesce(p.project_id, '') AS project_key
    FROM production.printer_profile p WHERE p.pool_id = p_pool
    UNION
    SELECT pm.owner_id, pm.project_key FROM production.scope_pool_map pm WHERE pm.pool_id = p_pool
  ), candidate AS (
    SELECT latch.owner_id, latch.project_key FROM existing_latch latch
    UNION ALL
    SELECT catalog.owner_id, catalog.project_key FROM catalog_scope catalog
    WHERE NOT EXISTS (SELECT 1 FROM existing_latch latch WHERE latch.owner_id = catalog.owner_id)
  )
  SELECT candidate.owner_id, candidate.project_key FROM candidate
  WHERE (p_owner IS NULL OR candidate.owner_id = p_owner)
    AND ctx.production_automation_actor(p_action, candidate.owner_id, candidate.project_key, p_pool, NULL) IS NOT NULL
$$;
REVOKE ALL ON FUNCTION production.automation_pool_scope(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION production.automation_pool_scope(text, text, text) TO sw_owner;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE OR REPLACE FUNCTION ctx.production_scope_event(p_owner text, p_project text, p_pool text, p_printer text, p_source text, p_payload jsonb)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE mode integer := ctx.production_scope_mode(); subject uuid;
BEGIN
  IF mode <> 1 THEN RETURN mode = 0; END IF;
  IF p_source = 'automation_latch' AND p_payload ? 'armed_by' AND p_payload->>'scope_kind' = 'site' THEN
    RETURN coalesce(ctx.production_visible(p_owner), false)
      AND ctx.production_scope_match(p_owner, p_project, NULL)
      AND p_pool IS NULL
      AND p_printer IS NULL
      AND EXISTS (
        SELECT 1 FROM production.automation_latch al
        WHERE al.scope_kind = 'site'
          AND (CASE WHEN al.scope_kind = 'pool' THEN al.pool_id ELSE al.scope_id END) = p_payload->>'scope_id'
          AND al.owner_id = p_owner
          AND al.project_key = coalesce(p_project, '')
          AND al.pool_id IS NULL
      );
  END IF;
  IF p_source = 'automation_latch' AND p_payload ? 'disarmed_by' THEN
    RETURN (p_payload->>'scope_kind' <> 'site' OR coalesce(ctx.production_visible(p_owner), false))
      AND ctx.production_operator_scope_match(p_owner, p_project, p_pool)
      AND (p_printer IS NULL OR EXISTS (
        SELECT 1 FROM production.printer_profile p
        WHERE p.printer_id = p_printer AND p.owner_id = p_owner
          AND ctx.production_operator_scope_match(p.owner_id, p.project_id, p.pool_id)
      ))
      AND (p_printer IS NOT NULL OR p_pool IS NOT NULL OR p_payload->>'scope_kind' = 'site')
      AND EXISTS (
        SELECT 1 FROM production.automation_latch al
        WHERE al.scope_kind = p_payload->>'scope_kind'
          AND (CASE WHEN al.scope_kind = 'pool' THEN al.pool_id ELSE al.scope_id END) = p_payload->>'scope_id'
          AND al.owner_id = p_owner
          AND al.project_key = coalesce(p_project, '')
          AND al.pool_id IS NOT DISTINCT FROM p_pool
      );
  END IF;
  IF NOT ctx.production_scope_match(p_owner, p_project, p_pool)
    OR (p_printer IS NOT NULL AND NOT ctx.production_scope_printer(p_owner, p_printer)) THEN RETURN false; END IF;
  IF p_source = 'configuration_drift' AND p_payload->>'reason' = 'station_configuration_drift' THEN
    RETURN coalesce(p_payload ?& ARRAY['reason','event_epoch','enrollment','registration_generation','profile_revision',
                  'approved_configuration_digest','observed_configuration_digest']
      AND (p_payload - ARRAY['reason','event_epoch','enrollment','registration_generation','profile_revision',
                  'approved_configuration_digest','observed_configuration_digest']) = '{}'::jsonb
      AND p_payload->>'event_epoch' = ctx.production_event_epoch()::text
      AND jsonb_typeof(p_payload->'enrollment') = 'number' AND p_payload->>'enrollment' ~ '^[0-9]+$'
      AND jsonb_typeof(p_payload->'registration_generation') = 'number' AND p_payload->>'registration_generation' ~ '^[0-9]+$'
      AND jsonb_typeof(p_payload->'profile_revision') = 'number' AND p_payload->>'profile_revision' ~ '^[1-9][0-9]*$'
      AND jsonb_typeof(p_payload->'approved_configuration_digest') = 'string'
      AND p_payload->>'approved_configuration_digest' ~ '^[0-9a-f]{64}$'
      AND jsonb_typeof(p_payload->'observed_configuration_digest') = 'string'
      AND p_payload->>'observed_configuration_digest' ~ '^[0-9a-f]{64}$'
      AND p_payload->>'approved_configuration_digest' <> p_payload->>'observed_configuration_digest'
      AND EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.printer_id = p_printer AND p.owner_id = p_owner
        AND coalesce(p.project_id, '') = coalesce(p_project, '') AND p.pool_id IS NOT DISTINCT FROM p_pool), false);
  END IF;
  CASE p_source
  WHEN 'job_admission' THEN
    subject := (p_payload->>'job_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.job WHERE job_id = subject AND owner_id = p_owner AND project_key = coalesce(p_project, ''));
  WHEN 'job_plate' THEN
    subject := (p_payload->>'plate_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.plate WHERE plate_id = subject AND owner_id = p_owner AND project_key = coalesce(p_project, ''));
  WHEN 'manual_inspection','manual_prepare','run_observation','work_withdrawal','configuration_drift','managed_usage','manual_dispatch','manual_reconcile' THEN
    subject := (p_payload->>'attempt_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id = subject AND owner_id = p_owner AND project_key = coalesce(p_project, ''));
  ELSE RETURN p_printer IS NOT NULL OR p_pool IS NOT NULL;
  END CASE;
EXCEPTION WHEN invalid_text_representation THEN RETURN false;
END $$;

CREATE OR REPLACE FUNCTION ctx.production_automation_latch_status(p_scope_kind text, p_scope_id text)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  res jsonb;
BEGIN
  IF ctx.kind() IS DISTINCT FROM 'user'
    OR (NOT ctx.has('production.fleet.view', 1::smallint)
        AND NOT ctx.has('production.automation.disarm', 2::smallint)
        AND NOT ctx.has('production.automation.arm', 2::smallint)) THEN
    RETURN NULL;
  END IF;

  PERFORM set_config('app.pm_op_scope', coalesce(ctx._op_scope_mac(), ''), true);
  BEGIN
    SELECT jsonb_build_object(
      'latches', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'scope_kind', al.scope_kind,
          'scope_id', CASE WHEN al.scope_kind = 'pool' THEN al.pool_id ELSE al.scope_id END,
          'owner_id', al.owner_id,
          'project_key', al.project_key,
          'pool_id', al.pool_id,
          'armed', al.armed,
          'latch_generation', al.latch_generation,
          'active_grant_id', al.active_grant_id,
          'disarmed_at', al.disarmed_at,
          'disarmed_by', al.disarmed_by,
          'disarm_reason', al.disarm_reason,
          'grant', CASE WHEN ag.grant_id IS NULL THEN NULL ELSE jsonb_build_object(
            'grant_id', ag.grant_id,
            'allowed_actions', ag.allowed_actions,
            'job_class', ag.job_class,
            'armed_by', ag.armed_by,
            'arm_generation', ag.arm_generation,
            'policy_revision', ag.policy_revision,
            'qualification_id', ag.qualification_id,
            'exclusion_qualification_id', ag.exclusion_qualification_id,
            'window_start', ag.window_start,
            'window_end', ag.window_end,
            'armed_at', ag.armed_at,
            'revoked_at', ag.revoked_at
          ) END
        ) ORDER BY al.scope_kind, al.owner_id, al.scope_id)
        FROM production.automation_latch al
        LEFT JOIN production.automation_grant ag ON ag.grant_id = al.active_grant_id
        WHERE (p_scope_kind IS NULL OR al.scope_kind = p_scope_kind)
          AND (p_scope_id IS NULL OR (CASE WHEN al.scope_kind = 'pool' THEN al.pool_id ELSE al.scope_id END) = p_scope_id)
          AND ctx.production_operator_scope_match(al.owner_id, nullif(al.project_key, ''), al.pool_id)
      ), '[]'::jsonb),
      'admitted_commands', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'command_id', ci.command_id,
          'attempt_id', ci.attempt_id,
          'printer_id', a.printer_id,
          'action', ci.action,
          'state', ci.state,
          'grant_id', ci.grant_id,
          'latch_generation', ci.latch_generation,
          'send_admitted_at', co.send_admitted_at,
          'acknowledged_at', co.acknowledged_at
        ) ORDER BY ci.created_at ASC, ci.command_id ASC)
        FROM production.command_intent ci
        JOIN production.command_outbox co ON co.command_id = ci.command_id
        JOIN production.attempt a ON a.attempt_id = ci.attempt_id
        JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
        WHERE ci.origin = 'automation'
          AND ci.state IN ('send_admitted', 'acknowledged', 'uncertain')
          AND ctx.production_operator_scope_match(ci.owner_id, nullif(ci.project_key, ''), pr.pool_id)
          AND (p_scope_kind IS NULL OR p_scope_id IS NULL
               OR (p_scope_kind = 'site' AND ci.owner_id = p_scope_id)
               OR (p_scope_kind = 'pool' AND pr.pool_id = p_scope_id)
               OR (p_scope_kind = 'printer' AND a.printer_id = p_scope_id))
      ), '[]'::jsonb)
    ) INTO res;
  EXCEPTION WHEN OTHERS THEN
    PERFORM set_config('app.pm_op_scope', '', true);
    RAISE;
  END;
  PERFORM set_config('app.pm_op_scope', '', true);
  RETURN res;
END $$;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE OR REPLACE FUNCTION api.production_automation_arm(
  p_scope_kind text,
  p_scope_id text,
  p_actions text[],
  p_window_start timestamptz,
  p_window_end timestamptz,
  p_policy_rev bigint,
  p_qualification_id uuid,
  p_exclusion_id uuid,
  p_job_class text,
  p_owner text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pr production.printer_profile%ROWTYPE;
  pq production.profile_qualification%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  existing_latch production.automation_latch%ROWTYPE;
  v_owner text;
  physical_key text;
  scope_matches bigint;
  v_project text := '';
  v_pool text;
  v_printer text;
  new_gen bigint;
  v_grant_id uuid;
  now_at timestamptz := clock_timestamp();
BEGIN
  IF p_scope_kind NOT IN ('site', 'pool', 'printer')
    OR p_scope_id IS NULL OR length(btrim(p_scope_id)) NOT BETWEEN 1 AND 160
    OR p_actions IS NULL OR NOT (p_actions <@ ARRAY['stage', 'start']) OR cardinality(p_actions) < 1
    OR p_window_start IS NULL OR p_window_end IS NULL OR p_window_end <= p_window_start
    OR p_policy_rev IS NULL OR p_policy_rev <= 0
    OR p_job_class IS NULL OR length(btrim(p_job_class)) NOT BETWEEN 1 AND 64 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  actor := ctx.production_automation_actor('arm', NULL, NULL, NULL, NULL);
  IF actor IS NULL THEN
    RETURN '{"outcome":"denied"}';
  END IF;

  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold AND admission_open FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;

  IF p_scope_kind = 'printer' THEN
    SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_scope_id FOR SHARE;
    IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
    v_owner := pr.owner_id;
    v_project := coalesce(pr.project_id, '');
    v_pool := pr.pool_id;
    v_printer := pr.printer_id;
  ELSIF p_scope_kind = 'pool' THEN
    SELECT count(*), min(candidate.owner_id), min(candidate.project_key)
      INTO scope_matches, v_owner, v_project
      FROM production.automation_pool_scope('arm', p_scope_id, p_owner) candidate;
    IF scope_matches = 0 THEN RETURN '{"outcome":"denied"}'; END IF;
    IF scope_matches <> 1 THEN RETURN '{"outcome":"conflict"}'; END IF;
    v_pool := p_scope_id;
  ELSE
    v_owner := p_scope_id;
  END IF;

  IF p_owner IS NOT NULL AND v_owner IS DISTINCT FROM p_owner THEN RETURN '{"outcome":"denied"}'; END IF;
  actor := ctx.production_automation_actor('arm', v_owner, v_project, v_pool, v_printer);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;

  IF p_qualification_id IS NOT NULL THEN
    SELECT * INTO pq FROM production.profile_qualification WHERE qualification_id = p_qualification_id;
    IF NOT FOUND OR NOT EXISTS (
      SELECT 1 FROM production.printer_profile p
      WHERE p.printer_id = pq.printer_id AND p.owner_id = v_owner
        AND (p_scope_kind <> 'pool' OR (p.pool_id = v_pool AND coalesce(p.project_id, '') = v_project))
        AND (v_printer IS NULL OR p.printer_id = v_printer)
    ) THEN RETURN '{"outcome":"conflict"}'; END IF;
  ELSIF v_printer IS NOT NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  IF 'start' = ANY(p_actions) THEN
    IF p_exclusion_id IS NULL THEN RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}'; END IF;
    SELECT * INTO eq FROM production.external_exclusion_qualification WHERE exclusion_id = p_exclusion_id;
    IF NOT FOUND OR eq.invalidated_at IS NOT NULL
      OR eq.mode NOT IN ('conditional_device_guard', 'external_exclusion')
      OR (eq.mode = 'external_exclusion'
          AND NOT (eq.resident_queue_verified AND eq.startup_macro_verified AND eq.delayed_action_verified)) THEN
      RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.printer_profile p
      WHERE p.printer_id = eq.printer_id AND p.owner_id = v_owner
        AND (p_scope_kind <> 'pool' OR (p.pool_id = v_pool AND coalesce(p.project_id, '') = v_project))
        AND (v_printer IS NULL OR p.printer_id = v_printer)
    ) THEN RETURN '{"outcome":"conflict"}'; END IF;
  END IF;

  SELECT * INTO existing_latch FROM production.automation_latch
    WHERE owner_id = v_owner AND scope_kind = p_scope_kind
      AND (CASE WHEN p_scope_kind = 'pool' THEN pool_id ELSE scope_id END) = p_scope_id
    FOR UPDATE;
  IF FOUND AND existing_latch.project_key IS DISTINCT FROM v_project THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  -- The control lock serializes allocation and conflict handling. Keep old
  -- keys for legacy grants and allocate an unambiguous key for each new pool.
  physical_key := CASE WHEN FOUND THEN existing_latch.scope_id
                       WHEN p_scope_kind = 'pool' THEN gen_random_uuid()::text ELSE p_scope_id END;
  IF NOT FOUND AND p_scope_kind <> 'pool' AND EXISTS (
    SELECT 1 FROM production.automation_latch WHERE scope_kind = p_scope_kind AND scope_id = physical_key
  ) THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF FOUND THEN
    new_gen := existing_latch.latch_generation + 1;
    IF existing_latch.active_grant_id IS NOT NULL THEN
      UPDATE production.automation_grant
        SET revoked_at = now_at, revoked_by = actor, revoke_reason = 'superseded_by_rearm'
        WHERE grant_id = existing_latch.active_grant_id AND revoked_at IS NULL;
    END IF;
  ELSE
    new_gen := 1;
  END IF;

  INSERT INTO production.automation_grant(
    owner_id, project_key, scope_kind, scope_id, pool_id, printer_id,
    allowed_actions, job_class, armed_by, arm_generation, policy_revision,
    qualification_id, exclusion_qualification_id, window_start, window_end, armed_at
  ) VALUES (
    v_owner, v_project, p_scope_kind, physical_key, v_pool, v_printer,
    p_actions, p_job_class, actor, new_gen, p_policy_rev,
    p_qualification_id, p_exclusion_id, p_window_start, p_window_end, now_at
  ) RETURNING grant_id INTO v_grant_id;

  INSERT INTO production.automation_latch(
    scope_kind, scope_id, owner_id, project_key, pool_id, armed, latch_generation, active_grant_id
  ) VALUES (
    p_scope_kind, physical_key, v_owner, v_project, v_pool, true, new_gen, v_grant_id
  )
  ON CONFLICT (scope_kind, scope_id) DO UPDATE SET
    project_key = EXCLUDED.project_key,
    pool_id = EXCLUDED.pool_id,
    armed = true,
    latch_generation = new_gen,
    active_grant_id = v_grant_id,
    disarmed_at = NULL,
    disarmed_by = NULL,
    disarm_reason = NULL;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('automation.armed', v_owner, nullif(v_project, ''), v_pool, v_printer, now_at,
      'automation_latch', v_grant_id::text || '/armed',
      jsonb_build_object('grant_id', v_grant_id, 'scope_kind', p_scope_kind, 'scope_id', p_scope_id,
        'latch_generation', new_gen, 'actions', p_actions, 'armed_by', actor,
        'window_start', p_window_start, 'window_end', p_window_end));

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'grant_id', v_grant_id,
    'scope_kind', p_scope_kind,
    'scope_id', p_scope_id,
    'owner_id', v_owner,
    'armed', true,
    'latch_generation', new_gen
  );
END $$;

CREATE OR REPLACE FUNCTION api.production_automation_disarm(
  p_scope_kind text, p_scope_id text, p_reason text, p_owner text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  al production.automation_latch%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  cmd record;
  v_owner text;
  scope_matches bigint;
  v_project text := '';
  v_pool text;
  v_printer text;
  new_gen bigint;
  cancelled_ids uuid[] := '{}'::uuid[];
  admitted_cmds jsonb := '[]'::jsonb;
  now_at timestamptz := clock_timestamp();
  res jsonb;
BEGIN
  IF p_scope_kind NOT IN ('site', 'pool', 'printer')
    OR p_scope_id IS NULL OR length(btrim(p_scope_id)) NOT BETWEEN 1 AND 160
    OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  IF ctx.production_automation_actor('disarm', NULL, NULL, NULL, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}';
  END IF;

  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;

  IF p_scope_kind <> 'site' THEN
    PERFORM ctx.production_set_operator_scope(true);
  END IF;
  BEGIN
    IF p_scope_kind = 'printer' THEN
      SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_scope_id;
      IF NOT FOUND THEN res := '{"outcome":"not_found"}'; END IF;
      v_owner := pr.owner_id;
      v_project := coalesce(pr.project_id, '');
      v_pool := pr.pool_id;
      v_printer := pr.printer_id;
    ELSIF p_scope_kind = 'pool' THEN
      SELECT count(*), min(candidate.owner_id), min(candidate.project_key)
        INTO scope_matches, v_owner, v_project
        FROM production.automation_pool_scope('disarm', p_scope_id, p_owner) candidate;
      IF scope_matches = 0 THEN
        res := '{"outcome":"denied"}';
      ELSIF scope_matches <> 1 THEN
        res := '{"outcome":"conflict"}';
      END IF;
      v_pool := p_scope_id;
    ELSE
      v_owner := p_scope_id;
    END IF;

    IF res IS NULL AND p_owner IS NOT NULL AND v_owner IS DISTINCT FROM p_owner THEN
      res := '{"outcome":"denied"}';
    END IF;

    IF res IS NULL AND p_scope_kind = 'site' AND NOT coalesce(ctx.production_visible(v_owner), false) THEN
      res := '{"outcome":"denied"}';
    END IF;

    IF res IS NULL THEN
      actor := ctx.production_automation_actor('disarm', v_owner, v_project, v_pool, v_printer);
      IF actor IS NULL THEN res := '{"outcome":"denied"}'; END IF;
    END IF;

    IF res IS NULL THEN
      SELECT * INTO al FROM production.automation_latch
        WHERE owner_id = v_owner AND scope_kind = p_scope_kind
          AND (CASE WHEN p_scope_kind = 'pool' THEN pool_id ELSE scope_id END) = p_scope_id
        FOR UPDATE;
      IF al.scope_kind IS NOT NULL AND al.project_key IS DISTINCT FROM v_project THEN
        PERFORM ctx.production_set_operator_scope(false);
        RETURN '{"outcome":"conflict"}';
      END IF;
      IF al.scope_kind IS NOT NULL THEN
        new_gen := al.latch_generation + 1;
        IF al.active_grant_id IS NOT NULL THEN
          UPDATE production.automation_grant
            SET revoked_at = now_at, revoked_by = actor, revoke_reason = p_reason
            WHERE grant_id = al.active_grant_id AND revoked_at IS NULL;
        END IF;
        UPDATE production.automation_latch
          SET armed = false,
              active_grant_id = NULL,
              latch_generation = new_gen,
              disarmed_at = now_at,
              disarmed_by = actor,
              disarm_reason = p_reason
          WHERE scope_kind = p_scope_kind AND owner_id = v_owner AND scope_id = al.scope_id;
      ELSE
        new_gen := 1;
        INSERT INTO production.automation_latch(
          scope_kind, scope_id, owner_id, project_key, pool_id,
          armed, latch_generation, active_grant_id, disarmed_at, disarmed_by, disarm_reason
        ) VALUES (
          p_scope_kind, CASE WHEN p_scope_kind = 'pool' THEN gen_random_uuid()::text ELSE p_scope_id END,
          v_owner, v_project, v_pool,
          false, new_gen, NULL, now_at, actor, p_reason
        );
      END IF;

      -- Cancel unadmitted automated commands in scope; leave send_admitted/acknowledged/uncertain intact.
      FOR cmd IN
        SELECT ci.*, co.send_admitted_at, co.acknowledged_at, a.printer_id AS cmd_printer_id, pr0.pool_id AS cmd_pool_id
        FROM production.command_intent ci
        JOIN production.command_outbox co ON co.command_id = ci.command_id
        JOIN production.attempt a ON a.attempt_id = ci.attempt_id
        JOIN production.printer_profile pr0 ON pr0.printer_id = a.printer_id
        WHERE ci.owner_id = v_owner
          AND (p_scope_kind = 'site' OR ci.project_key = v_project)
          AND ci.origin = 'automation'
          AND ci.state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
          AND ((p_scope_kind = 'site' AND ci.owner_id = p_scope_id)
            OR (p_scope_kind = 'pool' AND pr0.pool_id = p_scope_id)
            OR (p_scope_kind = 'printer' AND a.printer_id = p_scope_id))
        ORDER BY ci.command_id
        FOR UPDATE OF ci
      LOOP
        IF cmd.state IN ('pending', 'claimed') AND cmd.send_admitted_at IS NULL AND cmd.acknowledged_at IS NULL THEN
          PERFORM production.dispatch_fact(
            'command', cmd.command_id, cmd.state, 'cancelled', cmd.revision + 1, actor,
            ARRAY['intent_withdrawal_authorized', 'no_prior_send_admission'],
            jsonb_build_object('reason', p_reason, 'disarmed_by', actor, 'scope_kind', p_scope_kind, 'scope_id', p_scope_id)
          );
          UPDATE production.command_intent SET state = 'cancelled', revision = revision + 1 WHERE command_id = cmd.command_id;
          UPDATE production.command_outbox
            SET lease_owner = NULL, lease_until = NULL, result_detail = jsonb_build_object('reason', 'automation_disarmed')
            WHERE command_id = cmd.command_id;
          cancelled_ids := array_append(cancelled_ids, cmd.command_id);
        ELSE
          admitted_cmds := admitted_cmds || jsonb_build_array(jsonb_build_object(
            'command_id', cmd.command_id,
            'attempt_id', cmd.attempt_id,
            'printer_id', cmd.cmd_printer_id,
            'action', cmd.action,
            'state', cmd.state,
            'send_admitted_at', cmd.send_admitted_at,
            'acknowledged_at', cmd.acknowledged_at
          ));
        END IF;
      END LOOP;

      INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
        VALUES ('automation.disarmed', v_owner, nullif(v_project, ''), v_pool, v_printer, now_at,
          'automation_latch', p_scope_kind || ':' || p_scope_id || ':' || new_gen::text || '/disarmed',
          jsonb_build_object('scope_kind', p_scope_kind, 'scope_id', p_scope_id, 'latch_generation', new_gen,
            'disarmed_by', actor, 'reason', p_reason, 'cancelled_commands', cancelled_ids, 'admitted_commands', admitted_cmds));

      res := jsonb_build_object(
        'outcome', 'ok',
        'scope_kind', p_scope_kind,
        'scope_id', p_scope_id,
        'owner_id', v_owner,
        'armed', false,
        'latch_generation', new_gen,
        'disarmed_at', now_at,
        'cancelled_commands', cancelled_ids,
        'admitted_commands', admitted_cmds
      );
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM ctx.production_set_operator_scope(false);
    RAISE;
  END;
  PERFORM ctx.production_set_operator_scope(false);
  RETURN res;
END $$;


-- Retain the older SQL signatures; both generations use the scoped functions.
CREATE OR REPLACE FUNCTION api.production_automation_arm(
  p_scope_kind text, p_scope_id text, p_actions text[], p_window_start timestamptz,
  p_window_end timestamptz, p_policy_rev bigint, p_qualification_id uuid,
  p_exclusion_id uuid, p_job_class text DEFAULT 'standard'
) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT api.production_automation_arm(p_scope_kind, p_scope_id, p_actions, p_window_start,
    p_window_end, p_policy_rev, p_qualification_id, p_exclusion_id, p_job_class, NULL::text)
$$;

CREATE OR REPLACE FUNCTION api.production_automation_disarm(
  p_scope_kind text, p_scope_id text, p_reason text
) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT api.production_automation_disarm(p_scope_kind, p_scope_id, p_reason, NULL::text)
$$;

REVOKE ALL ON FUNCTION api.production_automation_arm(text, text, text[], timestamptz, timestamptz, bigint, uuid, uuid, text, text),
  api.production_automation_disarm(text, text, text, text) FROM PUBLIC;
ALTER FUNCTION api.production_automation_arm(text, text, text[], timestamptz, timestamptz, bigint, uuid, uuid, text, text) OWNER TO sw_owner;
ALTER FUNCTION api.production_automation_disarm(text, text, text, text) OWNER TO sw_owner;
GRANT EXECUTE ON FUNCTION api.production_automation_arm(text, text, text[], timestamptz, timestamptz, bigint, uuid, uuid, text, text),
  api.production_automation_disarm(text, text, text, text) TO sw_service_w;

CREATE OR REPLACE FUNCTION api.production_admit_command_send(
  p_command uuid, p_expected_gen bigint, p_worker text, p_epoch uuid,
  p_observed_config text, p_circuit uuid, p_circuit_revision bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ctrl production.control%ROWTYPE;
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  ag production.automation_grant%ROWTYPE;
  al production.automation_latch%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  now_at timestamptz;
  evt_id uuid;
  reject_reason text;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_command IS NULL OR p_expected_gen IS NULL OR p_worker IS NULL
    OR length(btrim(p_worker)) NOT BETWEEN 1 AND 160 OR p_epoch IS NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  SELECT * INTO ctrl FROM production.control WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
  SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF NOT ctrl.admission_open AND ci.action NOT IN ('pause', 'cancel') THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  SELECT * INTO co FROM production.command_outbox WHERE command_id = p_command;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = ci.attempt_id;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;

  -- Canonical lock order: control -> automation_latch -> circuit_guard -> printer_guard -> plate -> attempt -> command
  IF ci.origin = 'automation' THEN
    PERFORM 1 FROM production.automation_latch
      WHERE owner_id = a.owner_id
      AND ((scope_kind = 'site' AND scope_id = a.owner_id)
        OR (scope_kind = 'pool' AND pool_id = pr.pool_id AND project_key = a.project_key)
        OR (scope_kind = 'printer' AND scope_id = a.printer_id AND project_key = a.project_key))
      ORDER BY scope_kind, scope_id
      FOR SHARE;
  END IF;

  PERFORM production.lock_manual_guards(
    ARRAY(SELECT DISTINCT x FROM unnest(ARRAY[p_circuit, co.expected_circuit_id]) AS x WHERE x IS NOT NULL),
    ARRAY[a.printer_id], a.plate_id, a.attempt_id, '[]'::jsonb, p_command
  );
  now_at := clock_timestamp();
  SELECT * INTO STRICT ci FROM production.command_intent WHERE command_id = p_command;
  SELECT * INTO STRICT co FROM production.command_outbox WHERE command_id = p_command;
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = ci.attempt_id;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
  SELECT * INTO claim FROM production.execution_claim WHERE claim_id = ci.claim_id;
  IF ci.state IS DISTINCT FROM 'claimed' OR co.send_admitted_at IS NOT NULL OR co.delivery_epoch IS DISTINCT FROM p_epoch
    OR co.lease_generation IS DISTINCT FROM p_expected_gen OR co.lease_owner IS DISTINCT FROM p_worker
    OR co.lease_until IS NULL OR co.lease_until <= now_at
    OR claim.claim_id IS NULL OR claim.state IS DISTINCT FROM 'active'
    OR claim.generation IS DISTINCT FROM ci.claim_generation OR claim.lease_until <= now_at THEN
    RETURN '{"outcome":"conflict"}';
  END IF;

  IF NOT ctx.production_actor_authorized_for_dispatch(ci.actor_id, ci.action, ci.owner_id, nullif(ci.project_key, ''), pr.pool_id, a.printer_id) THEN
    reject_reason := 'actor_unauthorized';
  ELSIF ci.origin = 'automation' THEN
    IF ci.grant_id IS NULL OR ci.latch_generation IS NULL THEN
      reject_reason := 'automation_disarmed';
    ELSE
      SELECT * INTO ag FROM production.automation_grant WHERE grant_id = ci.grant_id;
      IF NOT FOUND OR ag.revoked_at IS NOT NULL
        OR now_at < ag.window_start OR now_at > ag.window_end
        OR NOT (ci.action = ANY(ag.allowed_actions))
        OR ag.owner_id IS DISTINCT FROM a.owner_id
        OR (ag.scope_kind <> 'site' AND ag.project_key IS DISTINCT FROM a.project_key)
        OR (ag.scope_kind = 'site' AND ag.scope_id IS DISTINCT FROM a.owner_id)
        OR (ag.scope_kind = 'pool' AND (pr.pool_id IS NULL OR ag.pool_id IS DISTINCT FROM pr.pool_id))
        OR (ag.scope_kind = 'printer' AND ag.scope_id IS DISTINCT FROM a.printer_id) THEN
        reject_reason := 'automation_disarmed';
      ELSE
        SELECT * INTO al FROM production.automation_latch
          WHERE owner_id = ag.owner_id AND project_key = ag.project_key
            AND scope_kind = ag.scope_kind AND scope_id = ag.scope_id;
        IF NOT FOUND OR NOT al.armed
          OR al.active_grant_id IS DISTINCT FROM ag.grant_id
          OR al.latch_generation IS DISTINCT FROM ci.latch_generation THEN
          reject_reason := 'automation_disarmed';
        ELSIF EXISTS (
          SELECT 1 FROM production.automation_latch other_l
          WHERE other_l.owner_id = a.owner_id
            AND ((other_l.scope_kind = 'site' AND other_l.scope_id = a.owner_id)
              OR (other_l.scope_kind = 'pool' AND other_l.pool_id = pr.pool_id AND other_l.project_key = a.project_key)
              OR (other_l.scope_kind = 'printer' AND other_l.scope_id = a.printer_id AND other_l.project_key = a.project_key))
            AND NOT other_l.armed
            AND other_l.disarmed_at IS NOT NULL
            AND other_l.disarmed_at >= ag.armed_at
        ) THEN
          reject_reason := 'automation_disarmed';
        ELSIF NOT EXISTS (
          SELECT 1 FROM identity.app_user u
          JOIN policy.function f ON f.canonical_key = 'production.automation.arm'
          JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u.role_id
          WHERE u.id = ag.armed_by AND u.active AND g.level >= 2
        ) THEN
          reject_reason := 'automation_disarmed';
        ELSIF ci.action = 'start' THEN
          IF ag.scope_kind = 'printer' THEN
            IF ag.exclusion_qualification_id IS NULL THEN
              reject_reason := 'external_exclusion_unqualified';
            ELSE
              SELECT * INTO eq FROM production.external_exclusion_qualification
                WHERE exclusion_id = ag.exclusion_qualification_id;
              IF NOT FOUND OR eq.printer_id IS DISTINCT FROM a.printer_id
                OR eq.invalidated_at IS NOT NULL
                OR eq.mode NOT IN ('conditional_device_guard', 'external_exclusion')
                OR (eq.mode = 'external_exclusion'
                    AND NOT (eq.resident_queue_verified AND eq.startup_macro_verified AND eq.delayed_action_verified)) THEN
                reject_reason := 'external_exclusion_unqualified';
              END IF;
            END IF;
          ELSE
            SELECT * INTO eq FROM production.external_exclusion_qualification
              WHERE printer_id = a.printer_id
                AND invalidated_at IS NULL
                AND mode IN ('conditional_device_guard', 'external_exclusion')
                AND (mode <> 'external_exclusion'
                     OR (resident_queue_verified AND startup_macro_verified AND delayed_action_verified))
              ORDER BY reviewed_at DESC, exclusion_id DESC
              LIMIT 1;
            IF NOT FOUND THEN
              reject_reason := 'external_exclusion_unqualified';
            END IF;
          END IF;
        END IF;
      END IF;
    END IF;
  END IF;

  IF reject_reason IS NOT NULL THEN
    NULL;
  ELSIF ci.action IN ('stage', 'start', 'resume') AND production.artifact_blob_held(a.artifact_id) THEN
    reject_reason := 'missing_blob';
  ELSIF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    reject_reason := 'recovery_hold';
  ELSIF coalesce(pg.maintenance_locked, false) THEN
    reject_reason := 'maintenance_locked';
  ELSIF pr.configuration_floor > a.configuration_revision OR a.configuration_digest IS DISTINCT FROM pr.config_digest THEN
    reject_reason := 'configuration_drift';
  ELSIF co.expected_configuration_revision IS NOT NULL
    AND a.configuration_revision IS DISTINCT FROM co.expected_configuration_revision THEN
    reject_reason := 'configuration_drift';
  ELSIF p_observed_config IS NOT NULL
    AND (p_observed_config !~ '^[0-9a-f]{64}$' OR pr.config_digest IS DISTINCT FROM p_observed_config OR a.configuration_digest IS DISTINCT FROM p_observed_config) THEN
    reject_reason := 'configuration_drift';
  ELSIF ci.action = 'stage' AND (a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned') THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action = 'start' AND (a.state <> 'staged' OR pl.state <> 'assigned' OR co.readiness_id IS NULL
    OR (co.expected_circuit_id IS NOT NULL AND (p_circuit IS DISTINCT FROM co.expected_circuit_id OR p_circuit_revision IS DISTINCT FROM co.expected_circuit_revision))) THEN
    reject_reason := 'readiness_or_circuit_invalid';
  ELSIF ci.action = 'resume' AND (
    co.expected_circuit_id IS NULL OR co.expected_circuit_revision IS NULL
    OR p_circuit IS DISTINCT FROM co.expected_circuit_id OR p_circuit_revision IS DISTINCT FROM co.expected_circuit_revision
    OR NOT production.static_circuit(a.printer_id, co.expected_circuit_id, co.expected_circuit_revision)
  ) THEN
    reject_reason := 'readiness_or_circuit_invalid';
  ELSIF ci.action = 'resume' AND (a.state <> 'paused' OR pl.state <> 'executing' OR NOT co.confirm_intervention OR co.observation_id IS NULL) THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action = 'pause' AND (a.state <> 'running' OR pl.state <> 'executing' OR co.confirm_intervention OR co.observation_id IS NULL) THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action = 'cancel' AND (a.state NOT IN ('running', 'paused') OR pl.state <> 'executing' OR co.confirm_intervention OR co.observation_id IS NULL) THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action IN ('resume', 'pause', 'cancel') AND NOT EXISTS (
    SELECT 1
    FROM production.run_observation o
    JOIN production.observation_checkpoint c ON c.printer_id = a.printer_id
    JOIN production.endpoint_target_revision v ON v.kind = 'physical' AND v.target_id = a.printer_id
    WHERE o.observation_id = co.observation_id
      AND o.attempt_id = a.attempt_id
      AND o.identity_proof IN ('correlated_run', 'reconciled_run')
      AND o.run_identity = a.run_identity
      AND o.observed_state = a.state
      AND c.connectivity = 'online'
      AND c.event_epoch = ctrl.event_epoch
      AND o.event_epoch = c.event_epoch
      AND o.enrollment = v.generation
      AND c.registry_generation = pr.registry_generation
      AND o.generation = pr.registry_generation
      AND c.last_state = CASE WHEN a.state = 'running' THEN 'printing' ELSE 'paused' END
      AND o.occurred_at = c.last_report
      AND c.last_report BETWEEN now_at - interval '15 seconds' AND now_at
      AND NOT EXISTS (
        SELECT 1 FROM production.run_observation newer
        WHERE newer.attempt_id = a.attempt_id
          AND newer.observation_id <> co.observation_id
          AND newer.occurred_at >= o.occurred_at
      )
  ) THEN
    reject_reason := 'state_mismatch';
  END IF;

  IF reject_reason IS NULL AND ci.action = 'start' THEN
    IF NOT production.consume_start_readiness(p_command, co.readiness_id, p_epoch) THEN
      reject_reason := 'readiness_invalid';
    END IF;
  END IF;

  IF reject_reason IS NOT NULL THEN
    PERFORM production.dispatch_fact(
      'command', p_command, 'claimed', 'rejected', ci.revision + 1, p_worker,
      ARRAY['current_gate_rejection_recorded', 'no_prior_send_admission'],
      jsonb_build_object('reason', reject_reason, 'worker', p_worker)
    );
    UPDATE production.command_intent SET state = 'rejected', revision = revision + 1 WHERE command_id = p_command;
    UPDATE production.command_outbox
      SET lease_owner = NULL, lease_until = NULL, result_detail = jsonb_build_object('reason', reject_reason)
      WHERE command_id = p_command;
    RETURN jsonb_build_object('outcome', 'rejected', 'command_id', p_command, 'reason_code', reject_reason, 'revision', ci.revision + 1);
  END IF;

  IF ci.action = 'stage' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'allocated', 'staging', a.revision + 1, p_worker,
      ARRAY['current_stage_authority', 'claim_and_commitments_valid', 'no_recovery_hold'],
      jsonb_build_object('command_id', p_command, 'worker', p_worker)
    );
    UPDATE production.attempt SET state = 'staging', previous_known_state = 'allocated', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
  ELSIF ci.action = 'start' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'staged', 'starting', a.revision + 1, p_worker,
      ARRAY['send_admission_committed_for_current_start', 'readiness_consumed_atomically'],
      jsonb_build_object('command_id', p_command, 'readiness_id', co.readiness_id, 'worker', p_worker)
    );
    UPDATE production.attempt SET state = 'starting', previous_known_state = 'staged', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
    PERFORM production.dispatch_fact(
      'plate', pl.plate_id, 'assigned', 'executing', pl.revision + 1, p_worker,
      ARRAY['send_admission_committed_for_current_start', 'coupled_attempt_starting'],
      jsonb_build_object('command_id', p_command, 'attempt_id', a.attempt_id, 'worker', p_worker)
    );
    UPDATE production.plate SET state = 'executing', revision = revision + 1 WHERE plate_id = pl.plate_id;
  END IF;

  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.admitted', ci.owner_id, nullif(ci.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_dispatch', p_command::text || '/admitted',
      jsonb_build_object('command_id', p_command, 'attempt_id', a.attempt_id, 'action', ci.action,
        'actor_id', ci.actor_id, 'worker', p_worker, 'lease_generation', co.lease_generation,
        'origin', ci.origin, 'grant_id', ci.grant_id, 'latch_generation', ci.latch_generation));

  PERFORM production.dispatch_fact(
    'command', p_command, 'claimed', 'send_admitted', ci.revision + 1, p_worker,
    ARRAY['current_action_authority', 'all_action_specific_gates', 'durable_positive_audit', 'canonical_locks', 'generation_current'],
    jsonb_build_object('event_id', evt_id, 'worker', p_worker, 'lease_generation', co.lease_generation)
  );
  UPDATE production.command_intent SET state = 'send_admitted', revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox SET send_admitted_at = now_at, admitted_event_id = evt_id WHERE command_id = p_command;

  RETURN jsonb_build_object('outcome', 'ok', 'command_id', p_command, 'state', 'send_admitted',
    'revision', ci.revision + 1, 'admitted_event_id', evt_id, 'send_admitted_at', now_at,
    'exclusion_mode', eq.mode);
END $$;

CREATE OR REPLACE FUNCTION api.production_enqueue_automated_command(
  p_attempt uuid,
  p_action text,
  p_attempt_revision bigint,
  p_operation uuid,
  p_epoch uuid,
  p_readiness uuid,
  p_circuit uuid,
  p_circuit_revision bigint,
  p_config_revision bigint,
  p_grant_id uuid,
  p_latch_generation bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  existing_cmd production.command_intent%ROWTYPE;
  ag production.automation_grant%ROWTYPE;
  al production.automation_latch%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  cmd_id uuid;
  evt_id uuid;
  now_at timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_automation' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_action NOT IN ('stage', 'start') THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF p_attempt IS NULL OR p_attempt_revision IS NULL OR p_operation IS NULL OR p_epoch IS NULL
    OR p_grant_id IS NULL OR p_latch_generation IS NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  PERFORM 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch AND admission_open
    FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;

  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;

  SELECT * INTO existing_cmd FROM production.command_intent WHERE operation_key = p_operation;
  IF FOUND THEN
    IF existing_cmd.attempt_id = p_attempt AND existing_cmd.action = p_action THEN
      RETURN jsonb_build_object('outcome', 'existing', 'command_id', existing_cmd.command_id,
        'state', existing_cmd.state, 'revision', existing_cmd.revision);
    END IF;
    RETURN '{"outcome":"conflict"}';
  END IF;

  PERFORM 1 FROM production.automation_latch
    WHERE owner_id = a.owner_id
      AND ((scope_kind = 'site' AND scope_id = a.owner_id)
        OR (scope_kind = 'pool' AND pool_id = pr.pool_id AND project_key = a.project_key)
        OR (scope_kind = 'printer' AND scope_id = a.printer_id AND project_key = a.project_key))
    ORDER BY scope_kind, scope_id
    FOR SHARE;

  PERFORM production.lock_manual_guards(
    CASE WHEN p_circuit IS NOT NULL THEN ARRAY[p_circuit] ELSE '{}'::uuid[] END,
    ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, NULL
  );

  now_at := clock_timestamp();
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  IF a.revision IS DISTINCT FROM p_attempt_revision THEN RETURN '{"outcome":"conflict"}'; END IF;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;

  SELECT * INTO ag FROM production.automation_grant WHERE grant_id = p_grant_id;
  IF NOT FOUND OR ag.revoked_at IS NOT NULL
    OR now_at < ag.window_start OR now_at > ag.window_end
    OR NOT (p_action = ANY(ag.allowed_actions)) THEN
    RETURN '{"outcome":"held","reason_code":"automation_disarmed"}';
  END IF;

  IF ag.owner_id IS DISTINCT FROM a.owner_id OR NOT (
    (ag.scope_kind = 'site' AND ag.scope_id = a.owner_id)
    OR (ag.scope_kind = 'pool' AND pr.pool_id IS NOT NULL AND ag.pool_id = pr.pool_id AND ag.project_key = a.project_key)
    OR (ag.scope_kind = 'printer' AND ag.scope_id = a.printer_id AND ag.project_key = a.project_key)
  ) THEN
    RETURN '{"outcome":"denied"}';
  END IF;

  SELECT * INTO al FROM production.automation_latch
    WHERE owner_id = ag.owner_id AND project_key = ag.project_key
      AND scope_kind = ag.scope_kind AND scope_id = ag.scope_id;
  IF NOT FOUND OR NOT al.armed
    OR al.active_grant_id IS DISTINCT FROM ag.grant_id
    OR al.latch_generation IS DISTINCT FROM p_latch_generation THEN
    RETURN '{"outcome":"held","reason_code":"automation_disarmed"}';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM identity.app_user u
    JOIN policy.function f ON f.canonical_key = 'production.automation.arm'
    JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u.role_id
    WHERE u.id = ag.armed_by AND u.active AND g.level >= 2
  ) THEN
    RETURN '{"outcome":"held","reason_code":"automation_disarmed"}';
  END IF;

  SELECT * INTO claim FROM production.execution_claim
    WHERE attempt_id = p_attempt AND state = 'active' AND lease_until > now_at;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF EXISTS (
    SELECT 1 FROM production.command_intent
    WHERE attempt_id = p_attempt AND state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
  ) THEN RETURN '{"outcome":"conflict"}'; END IF;

  IF production.artifact_blob_held(a.artifact_id) THEN
    RETURN '{"outcome":"held","reason_code":"missing_blob"}';
  END IF;
  IF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  IF coalesce(pg.maintenance_locked, false) THEN
    RETURN '{"outcome":"held","reason_code":"maintenance_locked"}';
  END IF;
  IF pr.configuration_floor > a.configuration_revision OR a.configuration_digest IS DISTINCT FROM pr.config_digest
    OR (p_config_revision IS NOT NULL AND a.configuration_revision IS DISTINCT FROM p_config_revision) THEN
    RETURN '{"outcome":"held","reason_code":"configuration_drift"}';
  END IF;

  IF p_action = 'stage' THEN
    IF a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned' THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
  ELSE
    IF ag.scope_kind = 'printer' THEN
      IF ag.exclusion_qualification_id IS NULL THEN
        RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
      END IF;
      SELECT * INTO eq FROM production.external_exclusion_qualification
        WHERE exclusion_id = ag.exclusion_qualification_id;
      IF NOT FOUND OR eq.printer_id IS DISTINCT FROM a.printer_id
        OR eq.invalidated_at IS NOT NULL
        OR eq.mode NOT IN ('conditional_device_guard', 'external_exclusion')
        OR (eq.mode = 'external_exclusion'
            AND NOT (eq.resident_queue_verified AND eq.startup_macro_verified AND eq.delayed_action_verified)) THEN
        RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
      END IF;
    ELSE
      SELECT * INTO eq FROM production.external_exclusion_qualification
        WHERE printer_id = a.printer_id
          AND invalidated_at IS NULL
          AND mode IN ('conditional_device_guard', 'external_exclusion')
          AND (mode <> 'external_exclusion'
               OR (resident_queue_verified AND startup_macro_verified AND delayed_action_verified))
        ORDER BY reviewed_at DESC, exclusion_id DESC
        LIMIT 1;
      IF NOT FOUND THEN
        RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
      END IF;
    END IF;
    IF a.state <> 'staged' OR pl.state <> 'assigned' OR p_readiness IS NULL THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.readiness r
      WHERE r.readiness_id = p_readiness AND r.plate_id = a.plate_id AND r.printer_id = a.printer_id
        AND r.invalidated_at IS NULL AND r.consumed_at IS NULL AND r.expires_at > now_at AND r.checklist IS NOT NULL
    ) THEN RETURN '{"outcome":"conflict"}'; END IF;
    IF pg.printer_id IS NULL OR NOT EXISTS (
      SELECT 1 FROM production.operator_task t
      WHERE t.printer_id = a.printer_id
        AND t.task_kind = 'bed_clearance'
        AND t.state = 'completed'
        AND t.invalidated_at IS NULL
        AND t.printer_generation = pg.generation
        AND t.idle_epoch = pg.idle_epoch
        AND t.config_revision = a.configuration_revision
    ) THEN RETURN '{"outcome":"held","reason_code":"bed_clearance_required"}'; END IF;
    IF p_circuit IS NOT NULL AND NOT production.static_circuit(a.printer_id, p_circuit, p_circuit_revision) THEN
      RETURN '{"outcome":"held","reason_code":"circuit_invalid"}';
    END IF;
  END IF;

  cmd_id := gen_random_uuid();
  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.queued', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_dispatch', cmd_id::text,
      jsonb_build_object('command_id', cmd_id, 'attempt_id', p_attempt, 'action', p_action,
        'actor_id', ag.armed_by, 'origin', 'automation', 'grant_id', p_grant_id, 'latch_generation', p_latch_generation));

  INSERT INTO production.command_intent(
    command_id, attempt_id, owner_id, project_key, actor_id, claim_id, claim_generation,
    operation_key, action, state, event_id, created_at,
    grant_id, latch_generation, origin, delegated_by
  ) VALUES (
    cmd_id, p_attempt, a.owner_id, a.project_key, ag.armed_by, claim.claim_id, claim.generation,
    p_operation, p_action, 'pending', evt_id, now_at,
    p_grant_id, p_latch_generation, 'automation', ag.armed_by
  );

  INSERT INTO production.command_outbox(
    command_id, delivery_epoch, lease_generation, readiness_id, observation_id, confirm_intervention,
    expected_circuit_id, expected_circuit_revision, expected_configuration_revision
  ) VALUES (
    cmd_id, p_epoch, 0, p_readiness, NULL, false,
    p_circuit, p_circuit_revision, p_config_revision
  );

  RETURN jsonb_build_object('outcome', 'ok', 'command_id', cmd_id, 'state', 'pending', 'revision', 1);
END $$;

CREATE OR REPLACE FUNCTION api.production_claim_command(
  p_command uuid, p_worker text, p_epoch uuid, p_lease_s integer
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
  a production.attempt%ROWTYPE;
  art production.artifact%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  ag production.automation_grant%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  now_at timestamptz;
  new_gen bigint;
  until_at timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_command IS NULL OR p_worker IS NULL OR length(btrim(p_worker)) NOT BETWEEN 1 AND 160
    OR p_epoch IS NULL OR p_lease_s IS NULL OR p_lease_s NOT BETWEEN 1 AND 300 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
  SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF NOT EXISTS (
    SELECT 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch
      AND (admission_open OR ci.action IN ('pause', 'cancel'))
  ) THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  SELECT * INTO co FROM production.command_outbox WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = ci.attempt_id;
  SELECT * INTO STRICT art FROM production.artifact WHERE artifact_id = a.artifact_id;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  IF ci.origin = 'automation' AND ci.grant_id IS NOT NULL THEN
    SELECT * INTO ag FROM production.automation_grant WHERE grant_id = ci.grant_id;
    IF FOUND THEN
      IF ag.scope_kind = 'printer' THEN
        IF ag.exclusion_qualification_id IS NOT NULL THEN
          SELECT * INTO eq FROM production.external_exclusion_qualification WHERE exclusion_id = ag.exclusion_qualification_id;
        END IF;
      ELSE
        SELECT * INTO eq FROM production.external_exclusion_qualification
          WHERE printer_id = a.printer_id
            AND invalidated_at IS NULL
            AND mode IN ('conditional_device_guard', 'external_exclusion')
            AND (mode <> 'external_exclusion'
                 OR (resident_queue_verified AND startup_macro_verified AND delayed_action_verified))
          ORDER BY reviewed_at DESC, exclusion_id DESC
          LIMIT 1;
      END IF;
    END IF;
  END IF;
  IF ci.state IS DISTINCT FROM 'pending' OR co.delivery_epoch IS DISTINCT FROM p_epoch OR co.send_admitted_at IS NOT NULL THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  new_gen := co.lease_generation + 1;
  now_at := clock_timestamp();
  until_at := now_at + make_interval(secs => p_lease_s);
  PERFORM production.dispatch_fact(
    'command', p_command, 'pending', 'claimed', ci.revision + 1, p_worker,
    ARRAY['eligible_intent', 'lease_generation_claimed_atomically', 'no_prior_send_admission'],
    jsonb_build_object('worker', p_worker, 'lease_generation', new_gen, 'epoch', p_epoch)
  );
  UPDATE production.command_intent SET state = 'claimed', revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox
    SET lease_owner = p_worker, lease_until = until_at, lease_generation = new_gen
    WHERE command_id = p_command;
  RETURN jsonb_build_object(
    'outcome', 'ok',
    'command_id', p_command,
    'attempt_id', ci.attempt_id,
    'printer_id', a.printer_id,
    'action', ci.action,
    'state', 'claimed',
    'revision', ci.revision + 1,
    'lease_generation', new_gen,
    'lease_until', until_at,
    'artifact_digest', art.digest,
    'byte_count', art.byte_length,
    'configuration_digest', a.configuration_digest,
    'configuration_revision', a.configuration_revision,
    'circuit_id', co.expected_circuit_id,
    'circuit_revision', co.expected_circuit_revision,
    'origin', ci.origin,
    'grant_id', ci.grant_id,
    'latch_generation', ci.latch_generation,
    'exclusion_mode', eq.mode,
    'armed_at', ag.armed_at,
    'grant_scope_kind', ag.scope_kind,
    'grant_scope_id', CASE WHEN ag.scope_kind = 'pool' THEN ag.pool_id ELSE ag.scope_id END,
    'owner_id', a.owner_id,
    'pool_id', pr.pool_id
  );
END $$;
