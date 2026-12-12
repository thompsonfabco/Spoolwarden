-- kind: expand
-- Webhook and other service-side checks ask whether the caller's project and pool scope covers a project.
-- The scope function was granted to the owner role only; the service and web roles may now ask it about
-- their own session (it answers a boolean from the caller's own scope and reveals nothing else).

GRANT EXECUTE ON FUNCTION ctx.production_gateway_scope_match(text, text, text) TO sw_service_r, sw_service_w, sw_web_r;

-- RTA-X0023: a batch with a non-object element is refused before any row is written (all or none).
CREATE OR REPLACE FUNCTION api.production_ingest_samples(p_batch jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_total integer;
  v_inserted integer := 0;
  v_now timestamptz := clock_timestamp();
  v_item jsonb;
  v_row_id uuid;
  v_dropped bigint;
  v_late bigint;
  v_gap bigint;
  v_win timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_telemetry_ingest' THEN
    RAISE insufficient_privilege;
  END IF;
  IF p_batch IS NULL OR jsonb_typeof(p_batch) <> 'array' THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  v_total := jsonb_array_length(p_batch);
  IF v_total > 100 THEN
    RETURN '{"outcome":"over_quota"}'::jsonb;
  END IF;
  -- The batch is all or none: a non-object anywhere refuses it before any row is written.
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_batch) e WHERE jsonb_typeof(e) <> 'object') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  FOR v_item IN SELECT value FROM jsonb_array_elements(p_batch) LOOP
    v_row_id := NULL;
    INSERT INTO production.telemetry_sample (
      owner_id, project_key, pool_id, source_kind, source_id, provider,
      acquisition_id, boot_epoch, source_sequence, sequence_origin,
      observed_at_utc, received_at_utc, time_origin, quantity, unit,
      numeric_value, counter_wh, power_w, quality, null_reason,
      calibration_revision, binding_revision, attempt_id, schema_version, retain_until
    ) VALUES (
      v_item->>'owner_id',
      coalesce(v_item->>'project_key', ''),
      nullif(v_item->>'pool_id', ''),
      v_item->>'source_kind',
      v_item->>'source_id',
      v_item->>'provider',
      v_item->>'acquisition_id',
      v_item->>'boot_epoch',
      (v_item->>'source_sequence')::bigint,
      v_item->>'sequence_origin',
      (v_item->>'observed_at_utc')::timestamptz,
      v_now,
      v_item->>'time_origin',
      v_item->>'quantity',
      v_item->>'unit',
      nullif(v_item->>'numeric_value', '')::numeric,
      nullif(v_item->>'counter_wh', '')::numeric,
      nullif(v_item->>'power_w', '')::numeric,
      v_item->>'quality',
      nullif(v_item->>'null_reason', ''),
      v_item->>'calibration_revision',
      nullif(v_item->>'binding_revision', '')::bigint,
      nullif(v_item->>'attempt_id', '')::uuid,
      coalesce(nullif(v_item->>'schema_version', '')::smallint, 1),
      v_now + interval '30 days'
    )
    ON CONFLICT (owner_id, source_kind, source_id, boot_epoch, source_sequence, quantity) DO NOTHING
    RETURNING sample_id INTO v_row_id;

    IF v_row_id IS NOT NULL THEN
      v_inserted := v_inserted + 1;

      v_dropped := coalesce(nullif(v_item->>'dropped_count', '')::bigint, 0);
      v_late := coalesce(nullif(v_item->>'late_count', '')::bigint, 0);
      v_gap := coalesce(nullif(v_item->>'gap_count', '')::bigint, 0);
      IF v_dropped > 0 OR v_late > 0 OR v_gap > 0 THEN
        v_win := date_trunc('hour', coalesce((v_item->>'observed_at_utc')::timestamptz, v_now));
        INSERT INTO production.telemetry_ingest_loss (
          owner_id, project_key, source_kind, source_id, window_start,
          dropped_count, late_count, gap_count, updated_at
        ) VALUES (
          v_item->>'owner_id',
          coalesce(v_item->>'project_key', ''),
          v_item->>'source_kind',
          v_item->>'source_id',
          v_win,
          v_dropped,
          v_late,
          v_gap,
          v_now
        )
        ON CONFLICT (owner_id, source_kind, source_id, window_start) DO UPDATE SET
          dropped_count = production.telemetry_ingest_loss.dropped_count + excluded.dropped_count,
          late_count = production.telemetry_ingest_loss.late_count + excluded.late_count,
          gap_count = production.telemetry_ingest_loss.gap_count + excluded.gap_count,
          updated_at = v_now;
      END IF;
    END IF;
  END LOOP;

  RETURN jsonb_build_object('outcome', 'ok', 'inserted', v_inserted, 'deduped', v_total - v_inserted);
END $$;

-- RTA-X0026: the native gateway command route forwards the observation proof and the confirmation flag
-- (new overload; the ten-argument function stays as it was and still enqueues stage and start).
CREATE FUNCTION api.production_gateway_enqueue_command(
  p_endpoint_id uuid,
  p_attempt uuid,
  p_action text,
  p_attempt_revision bigint,
  p_operation uuid,
  p_epoch uuid,
  p_readiness uuid,
  p_circuit uuid,
  p_circuit_revision bigint,
  p_config_revision bigint,
  p_observation uuid,
  p_confirm boolean
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  eff record;
  req_grant text;
  has_exec boolean := false;
  ep production.gateway_endpoint%ROWTYPE;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  existing_cmd production.command_intent%ROWTYPE;
  cmd_id uuid;
  evt_id uuid;
  now_at timestamptz;
BEGIN
  IF p_action NOT IN ('stage', 'start', 'resume', 'pause', 'cancel') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF p_endpoint_id IS NULL OR p_attempt IS NULL OR p_attempt_revision IS NULL OR p_operation IS NULL OR p_epoch IS NULL THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  -- Resume, pause and cancel carry the observation proof the final send admission checks; resume is the only
  -- action that confirms an intervention, and the others must not.
  IF p_action IN ('resume', 'pause', 'cancel') AND p_observation IS NULL THEN
    RETURN '{"outcome":"invalid","reason_code":"observation_required"}'::jsonb;
  END IF;
  IF p_action NOT IN ('resume', 'pause', 'cancel') AND p_observation IS NOT NULL THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF coalesce(p_confirm, false) IS DISTINCT FROM (p_action = 'resume') THEN
    RETURN '{"outcome":"invalid","reason_code":"confirmation_mismatch"}'::jsonb;
  END IF;

  SELECT * INTO eff FROM ctx.production_effective_actor(
    'production.gateway.control', 2::smallint, p_endpoint_id, NULL, NULL, 'control'
  ) LIMIT 1;
  IF eff.actor_id IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  req_grant := CASE p_action
    WHEN 'stage' THEN 'production.execution.stage'
    WHEN 'start' THEN 'production.execution.start'
    WHEN 'resume' THEN 'production.execution.start'
    WHEN 'pause' THEN 'production.execution.pause_cancel'
    WHEN 'cancel' THEN 'production.execution.pause_cancel'
  END;
  IF eff.principal_kind = 'user' THEN
    has_exec := EXISTS (
      SELECT 1 FROM ctx.production_effective_actor(
        req_grant, 2::smallint, NULL, NULL, NULL, NULL
      )
    );
  ELSE
    SELECT EXISTS (
      SELECT 1
        FROM identity.service_account s
        JOIN policy.function f ON f.canonical_key = req_grant
        JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = s.role_id
       WHERE s.id = eff.principal_id
         AND g.level >= 2
    ) INTO has_exec;
  END IF;
  IF NOT has_exec THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  PERFORM 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch
      AND (admission_open OR p_action IN ('pause', 'cancel'))
    FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}'::jsonb;
  END IF;

  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;

  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint_id;
  IF NOT FOUND OR (ep.owner_id IS DISTINCT FROM eff.actor_id AND NOT ctx.production_visible(ep.owner_id)) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF NOT ep.enabled THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF ep.owner_id IS DISTINCT FROM a.owner_id THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF ep.kind = 'physical' THEN
    IF NOT EXISTS (
      SELECT 1 FROM production.endpoint_binding eb
       WHERE eb.endpoint_id = ep.physical_binding_id
         AND eb.printer_id = a.printer_id
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  ELSIF ep.kind = 'pool' THEN
    IF pr.pool_id IS DISTINCT FROM ep.pool_id THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  ELSE
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF NOT ctx.production_gateway_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF eff.principal_kind = 'service_account' AND NOT EXISTS (
    SELECT 1
      FROM production.gateway_client_binding b
     WHERE b.service_account_id = eff.principal_id
       AND b.enabled
       AND b.revoked_at IS NULL
       AND (cardinality(b.allowed_projects) = 0 OR a.project_key = ANY(b.allowed_projects))
  ) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  SELECT * INTO existing_cmd FROM production.command_intent WHERE operation_key = p_operation;
  IF FOUND THEN
    IF existing_cmd.attempt_id = p_attempt AND existing_cmd.action = p_action THEN
      RETURN jsonb_build_object(
        'outcome', 'existing',
        'command_id', existing_cmd.command_id,
        'state', existing_cmd.state,
        'revision', existing_cmd.revision
      );
    END IF;
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  PERFORM production.lock_manual_guards(
    CASE WHEN p_circuit IS NOT NULL THEN ARRAY[p_circuit] ELSE '{}'::uuid[] END,
    ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, NULL
  );
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  IF a.revision IS DISTINCT FROM p_attempt_revision THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF p_observation IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM production.run_observation o
     WHERE o.observation_id = p_observation AND o.attempt_id = p_attempt
  ) THEN
    RETURN '{"outcome":"conflict","reason_code":"observation_mismatch"}'::jsonb;
  END IF;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
  now_at := clock_timestamp();

  SELECT * INTO claim FROM production.execution_claim
    WHERE attempt_id = p_attempt AND state = 'active' AND lease_until > now_at;
  IF NOT FOUND THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF EXISTS (
    SELECT 1 FROM production.command_intent
    WHERE attempt_id = p_attempt AND state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
  ) THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF p_action IN ('stage', 'start', 'resume') AND production.artifact_blob_held(a.artifact_id) THEN
    RETURN '{"outcome":"held","reason_code":"missing_blob"}'::jsonb;
  END IF;
  IF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}'::jsonb;
  END IF;

  IF p_action = 'stage' THEN
    IF a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned' OR coalesce(pg.maintenance_locked, false) THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'start' THEN
    IF a.state <> 'staged' OR pl.state <> 'assigned' OR coalesce(pg.maintenance_locked, false) OR p_readiness IS NULL THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.readiness r
      WHERE r.readiness_id = p_readiness AND r.plate_id = a.plate_id AND r.printer_id = a.printer_id
        AND r.invalidated_at IS NULL AND r.consumed_at IS NULL AND r.expires_at > now_at AND r.checklist IS NOT NULL
    ) THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'pause' THEN
    IF pl.state <> 'executing' OR a.state <> 'running' THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'cancel' THEN
    IF pl.state <> 'executing' OR a.state NOT IN ('running', 'paused') THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'resume' THEN
    IF pl.state <> 'executing' OR a.state <> 'paused' OR coalesce(pg.maintenance_locked, false) THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  END IF;

  cmd_id := gen_random_uuid();
  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.queued', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'gateway_dispatch', cmd_id::text,
      jsonb_build_object('command_id', cmd_id, 'attempt_id', p_attempt, 'action', p_action, 'actor_id', eff.actor_id, 'endpoint_id', p_endpoint_id));
  INSERT INTO production.command_intent(
    command_id, attempt_id, owner_id, project_key, actor_id, claim_id, claim_generation,
    operation_key, action, state, event_id, created_at
  ) VALUES (
    cmd_id, p_attempt, a.owner_id, a.project_key, eff.actor_id, claim.claim_id, claim.generation,
    p_operation, p_action, 'pending', evt_id, now_at
  );
  INSERT INTO production.command_outbox(
    command_id, delivery_epoch, lease_generation, readiness_id, observation_id, confirm_intervention,
    expected_circuit_id, expected_circuit_revision, expected_configuration_revision
  ) VALUES (
    cmd_id, p_epoch, 0, p_readiness, p_observation, (p_action = 'resume'),
    p_circuit, p_circuit_revision, p_config_revision
  );
  RETURN jsonb_build_object('outcome', 'ok', 'command_id', cmd_id, 'state', 'pending', 'revision', 1);
END $$;
REVOKE ALL ON FUNCTION api.production_gateway_enqueue_command(
  uuid, uuid, text, bigint, uuid, uuid, uuid, uuid, bigint, bigint, uuid, boolean
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.production_gateway_enqueue_command(
  uuid, uuid, text, bigint, uuid, uuid, uuid, uuid, bigint, bigint, uuid, boolean
) TO sw_service_w;
