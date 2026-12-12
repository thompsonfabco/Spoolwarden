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

-- RTA-X0049: provisional load plan writes for one plate and printer are serialized.
CREATE OR REPLACE FUNCTION api.production_provisional_load_plan_upsert(
  p_plate uuid, p_printer text, p_authority_id text, p_authority_generation bigint,
  p_channels jsonb, p_expires_at timestamptz
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pl production.plate%ROWTYPE;
  v_id uuid;
BEGIN
  IF ctx.production_assignment_actor(NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  -- One writer at a time per plate and printer: two sessions can no longer both leave a provisional plan.
  PERFORM pg_advisory_xact_lock(hashtextextended('provisional_load_plan:' || p_plate::text || '/' || coalesce(p_printer, ''), 0));
  SELECT * INTO pl FROM production.plate WHERE plate_id = p_plate FOR SHARE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_assignment_actor(pl.owner_id);
  IF actor IS NULL
     OR NOT ctx.production_scope_printer(pl.owner_id, p_printer)
     OR NOT EXISTS (
       SELECT 1 FROM production.printer_profile pr
       WHERE pr.printer_id = p_printer
         AND pr.owner_id = pl.owner_id
         AND coalesce(pr.project_id, '') = pl.project_key
     ) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF p_channels IS NULL OR jsonb_typeof(p_channels) <> 'array'
     OR jsonb_array_length(p_channels) NOT BETWEEN 1 AND 32
     OR p_expires_at IS NULL OR p_expires_at <= clock_timestamp() THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  UPDATE production.provisional_load_plan
  SET status = 'cancelled'
  WHERE plate_id = p_plate AND printer_id = p_printer AND status = 'provisional';

  INSERT INTO production.provisional_load_plan (
    plate_id, owner_id, project_key, printer_id, authority_id, authority_generation,
    channels, status, expires_at
  ) VALUES (
    p_plate, pl.owner_id, pl.project_key, p_printer, p_authority_id, p_authority_generation,
    p_channels, 'provisional', p_expires_at
  ) RETURNING load_plan_id INTO v_id;

  RETURN jsonb_build_object('outcome', 'ok', 'load_plan_id', v_id, 'status', 'provisional');
END $$;

-- RTA-X0049: the primary spool is the reviewed one, a further spool matches the colour.
CREATE OR REPLACE FUNCTION api.production_assign_plate_multi(
  p_plate uuid, p_printer text, p_qual uuid, p_approval uuid, p_attempt uuid, p_revision bigint,
  p_review uuid, p_circuit uuid, p_circuit_revision bigint, p_epoch uuid,
  p_sources jsonb, p_allocations jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  plan jsonb;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  load production.material_load_review%ROWTYPE;
  q production.profile_qualification%ROWTYPE;
  entry jsonb;
  requirements jsonb;
  channel jsonb;
  alloc jsonb;
  guard production.spool_guard%ROWTYPE;
  requirements_g numeric;
  alloc_sum_g numeric;
  by_spool jsonb := '{}';
  allocations jsonb := '[]';
  keys jsonb;
  basis jsonb;
  item record;
  now_at timestamptz;
  actor text;
  claim uuid;
  v_group uuid := gen_random_uuid();
  v_seq smallint;
  v_primary_hex text;
BEGIN
  IF ctx.production_assignment_actor(NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_allocations IS NULL OR jsonb_typeof(p_allocations) <> 'array' OR jsonb_array_length(p_allocations) = 0 THEN
    RETURN api.production_assign_plate(
      p_plate, p_printer, p_qual, p_approval, p_attempt, p_revision,
      p_review, p_circuit, p_circuit_revision, p_epoch, p_sources
    );
  END IF;

  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_allocations) v
    WHERE jsonb_typeof(v) <> 'object'
       OR CASE
            WHEN jsonb_typeof(v->'channel') <> 'number' THEN true
            ELSE (v->>'channel')::numeric < 0
              OR (v->>'channel')::numeric > 2147483647
              OR (v->>'channel')::numeric <> trunc((v->>'channel')::numeric)
          END
       OR CASE
            WHEN NOT (v ? 'spool_sequence') OR jsonb_typeof(v->'spool_sequence') = 'null' THEN false
            WHEN jsonb_typeof(v->'spool_sequence') <> 'number' THEN true
            ELSE (v->>'spool_sequence')::numeric < 0
              OR (v->>'spool_sequence')::numeric > 2147483647
              OR (v->>'spool_sequence')::numeric <> trunc((v->>'spool_sequence')::numeric)
          END
       OR v->>'spool_id' IS NULL OR length(btrim(v->>'spool_id')) = 0
       OR v->>'marker' IS NULL OR length(btrim(v->>'marker')) = 0
       OR CASE
            WHEN jsonb_typeof(v->'grams') <> 'number' THEN true
            ELSE (v->>'grams')::numeric <= 0
          END
  ) THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF (SELECT count(*) FROM jsonb_array_elements(p_allocations))
     <> (SELECT count(DISTINCT ((v->>'channel')::int, v->>'spool_id')) FROM jsonb_array_elements(p_allocations) v) THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  PERFORM 1 FROM production.control
  WHERE singleton AND admission_open AND NOT recovery_hold AND admission_epoch = p_epoch FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}'::jsonb;
  END IF;
  SELECT * INTO load FROM production.material_load_review WHERE review_id = p_review;
  IF NOT FOUND THEN
    RETURN '{"outcome":"held","reason_code":"mapping_required"}'::jsonb;
  END IF;

  SELECT jsonb_agg(DISTINCT jsonb_build_object(
    'authority_id', load.authority_id,
    'spool_id', v->>'spool_id',
    'registration_marker', v->>'marker'
  ))
  INTO keys
  FROM jsonb_array_elements(p_allocations) v;

  PERFORM production.lock_manual_guards(ARRAY[p_circuit], ARRAY[p_printer], p_plate, p_attempt, keys, NULL);
  plan := api.production_assignment_plan(p_plate, p_printer, p_qual, p_approval, p_attempt, p_revision);
  IF plan->>'outcome' <> 'ok' THEN
    RETURN plan;
  END IF;
  IF (plan->>'review')::uuid <> p_review
     OR (plan->>'circuit')::uuid <> p_circuit
     OR (plan->>'circuit_revision')::bigint <> p_circuit_revision THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = p_plate;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO STRICT q FROM production.profile_qualification WHERE qualification_id = p_qual;
  actor := ctx.production_assignment_actor(pl.owner_id);
  now_at := clock_timestamp();

  IF EXISTS (
    SELECT 1 FROM production.attempt
    WHERE attempt_id = p_attempt OR (plate_id = p_plate AND state NOT IN ('completed', 'failed', 'cancelled'))
  ) THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  SELECT v->'material_channels' INTO requirements
  FROM jsonb_array_elements(j.request_payload->'plates') v
  WHERE (v->>'plate_index')::int = pl.source_index;
  IF jsonb_typeof(requirements) IS DISTINCT FROM 'array' OR jsonb_array_length(requirements) = 0 THEN
    RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
  END IF;

  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_allocations) a_el
    WHERE NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(requirements) r_el
      WHERE (r_el->>'channel')::int = (a_el->>'channel')::int
    )
  ) THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  FOR channel IN SELECT value FROM jsonb_array_elements(requirements) LOOP
    SELECT value INTO entry FROM jsonb_array_elements(load.channels)
    WHERE (value->>'channel')::int = (channel->>'channel')::int;
    IF entry IS NULL
       OR channel->>'material' IS NULL
       OR jsonb_typeof(channel->'estimated_print_g') IS DISTINCT FROM 'number'
       OR jsonb_typeof(channel->'estimated_purge_g') IS DISTINCT FROM 'number' THEN
      RETURN '{"outcome":"held","reason_code":"mapping_required"}'::jsonb;
    END IF;
    IF (channel->>'estimated_print_g')::numeric < 0 OR (channel->>'estimated_purge_g')::numeric < 0 THEN
      RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
    END IF;
    requirements_g := (channel->>'estimated_print_g')::numeric + (channel->>'estimated_purge_g')::numeric;
    IF requirements_g <= 0 THEN
      RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
    END IF;
    requirements_g := ceil(greatest(requirements_g * 1.10, requirements_g + 10) * 1000) / 1000;

    alloc_sum_g := 0;
    v_seq := 0;
    v_primary_hex := NULL;
    FOR alloc IN
      SELECT value FROM jsonb_array_elements(p_allocations)
      WHERE (value->>'channel')::int = (channel->>'channel')::int
      ORDER BY coalesce((value->>'spool_sequence')::int, 0), value->>'spool_id'
    LOOP
      SELECT * INTO guard FROM production.spool_guard
      WHERE authority_id = load.authority_id
        AND spool_id = alloc->>'spool_id'
        AND registration_marker = alloc->>'marker';
      IF NOT FOUND OR guard.stock_generation IS DISTINCT FROM load.authority_generation
         OR guard.observed_at IS NULL OR guard.observed_at NOT BETWEEN now_at - interval '15 seconds' AND now_at
         OR guard.stock_revision IS DISTINCT FROM (p_sources->>guard.spool_id)
         OR guard.stock->>'lower_g' IS NULL
         OR ((v_seq = 0 OR guard.spool_id = entry->>'spool_id') AND guard.stock->>'location' IS DISTINCT FROM entry->>'location')
         OR guard.stock->>'material' IS DISTINCT FROM channel->>'material'
         OR (channel ? 'color' AND (channel->>'color' IS DISTINCT FROM entry->>'color'
              OR (entry->>'color_hex' IS NOT NULL AND guard.stock->>'color_hex' IS DISTINCT FROM entry->>'color_hex')))
         OR (channel ? 'color_hex' AND (
              upper(ltrim(coalesce(channel->>'color_hex', ''), '#')) IS DISTINCT FROM guard.stock->>'color_hex'
              OR (entry->>'color_hex' IS NOT NULL AND upper(ltrim(coalesce(channel->>'color_hex', ''), '#')) IS DISTINCT FROM entry->>'color_hex')))
         OR (alloc->>'grams')::numeric <= 0
         -- the primary spool is the reviewed one (same id and registration marker)
         OR (v_seq = 0 AND (guard.spool_id IS DISTINCT FROM entry->>'spool_id'
              OR guard.registration_marker IS DISTINCT FROM entry->>'marker'))
         -- a further spool matches the reviewed colour, or the primary's when the review recorded none
         OR (v_seq > 0 AND guard.stock->>'color_hex' IS DISTINCT FROM coalesce(entry->>'color_hex', v_primary_hex)) THEN
        RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
      END IF;
      IF v_seq = 0 THEN
        v_primary_hex := guard.stock->>'color_hex';
      END IF;
      alloc_sum_g := alloc_sum_g + (alloc->>'grams')::numeric;
      by_spool := jsonb_set(
        by_spool,
        ARRAY[guard.spool_id],
        to_jsonb(coalesce((by_spool->>guard.spool_id)::numeric, 0) + (alloc->>'grams')::numeric)
      );
      allocations := allocations || jsonb_build_array(jsonb_build_object(
        'channel', (channel->>'channel')::int,
        'spool_sequence', v_seq,
        'spool_id', guard.spool_id,
        'marker', guard.registration_marker,
        'lower', guard.stock->'lower_g',
        'grams', (alloc->>'grams')::numeric,
        'revision', guard.stock_revision,
        'basis', guard.stock->'basis'
      ));
      v_seq := v_seq + 1;
    END LOOP;

    IF alloc_sum_g < requirements_g THEN
      RETURN '{"outcome":"held","reason_code":"material_shortage"}'::jsonb;
    END IF;
  END LOOP;

  FOR item IN SELECT key, value FROM jsonb_each_text(by_spool) ORDER BY key LOOP
    SELECT * INTO STRICT guard FROM production.spool_guard
    WHERE authority_id = load.authority_id
      AND spool_id = item.key
      AND registration_marker = (
        SELECT v->>'marker' FROM jsonb_array_elements(allocations) v WHERE v->>'spool_id' = item.key LIMIT 1
      );
    IF guard.uncertain_count > 0 OR (guard.stock->>'lower_g')::numeric - guard.outstanding_g < item.value::numeric THEN
      RETURN '{"outcome":"held","reason_code":"material_shortage"}'::jsonb;
    END IF;
  END LOOP;

  PERFORM production.assignment_fact(
    'plate', p_plate, 'queued', 'assigned', pl.revision + 1, actor,
    ARRAY['current_actor_authorized', 'preflight_valid', 'claim_and_commitments_valid', 'no_recovery_hold'],
    jsonb_build_object('attempt_id', p_attempt, 'load_review', p_review, 'circuit_revision', p_circuit_revision, 'allocation_group', v_group)
  );
  UPDATE production.plate SET state = 'assigned', revision = revision + 1 WHERE plate_id = p_plate;

  basis := allocations->0->'basis';
  INSERT INTO production.cost_basis_snapshot (
    attempt_id, plate_id, owner_id, project_key, captured_at, effective_at, authority_id,
    source_spool_id, registration_marker, source_revision, source_price, source_unit, priced_grams,
    currency, missing_reason, usage_input_id, rate_evidence, currency_revision, retain_until
  ) VALUES (
    p_attempt, p_plate, pl.owner_id, pl.project_key, now_at, (basis->>'effective_at')::timestamptz,
    load.authority_id, allocations->0->>'spool_id', allocations->0->>'marker', basis->>'source_revision',
    (basis->>'price')::numeric, basis->>'unit', (basis->>'priced_grams')::numeric, basis->>'currency',
    basis->>'missing_reason', basis->>'usage_input_id', basis->'rates', basis->>'currency_revision',
    now_at + interval '13 months'
  );

  INSERT INTO production.attempt (
    attempt_id, plate_id, artifact_id, approval_id, owner_id, project_key, printer_id,
    qualification_id, configuration_digest, configuration_revision
  ) VALUES (
    p_attempt, p_plate, pl.artifact_id, p_approval, pl.owner_id, pl.project_key, p_printer,
    p_qual, q.configuration_digest, q.configuration_revision
  );

  INSERT INTO production.execution_claim (
    attempt_id, printer_id, generation, lease_owner, lease_until, state
  ) VALUES (
    p_attempt, p_printer, q.registration_generation, actor,
    least(load.valid_until, now_at + interval '15 minutes'), 'active'
  ) RETURNING claim_id INTO claim;

  FOR entry IN SELECT value FROM jsonb_array_elements(allocations) LOOP
    v_seq := (entry->>'spool_sequence')::smallint;
    INSERT INTO production.material_reservation (
      attempt_id, owner_id, project_key, channel, spool_sequence, allocation_group,
      authority_id, spool_id, registration_marker, authority_generation, mapping_revision,
      source_revision, remaining_lower_g, reserved_g, expires_at, state, review_id,
      source_review_id, source_basis, circuit_id, circuit_revision
    ) VALUES (
      p_attempt, pl.owner_id, pl.project_key, (entry->>'channel')::int, v_seq,
      v_group, load.authority_id, entry->>'spool_id', entry->>'marker', load.authority_generation,
      load.revision, entry->>'revision', (entry->>'lower')::numeric, (entry->>'grams')::numeric,
      least(load.valid_until, now_at + interval '15 minutes'), 'held',
      CASE WHEN v_seq = 0 THEN p_review ELSE NULL END,
      p_review, entry->'basis', p_circuit, p_circuit_revision
    );
  END LOOP;

  INSERT INTO production.private_event (kind, owner_id, project_id, printer_id, occurred_at, source, source_key, payload)
  VALUES
    ('attempt.state_changed', pl.owner_id, nullif(pl.project_key, ''), p_printer, now_at,
     'manual_prepare', p_attempt::text, jsonb_build_object('attempt_id', p_attempt, 'state', 'not_started')),
    ('reservation.changed', pl.owner_id, nullif(pl.project_key, ''), p_printer, now_at,
     'job_plate', p_plate::text || '/' || (pl.revision + 1)::text,
     jsonb_build_object('plate_id', p_plate, 'attempt_id', p_attempt, 'state', 'assigned', 'allocation_group', v_group));

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'attempt_id', p_attempt,
    'claim_id', claim,
    'plate_id', p_plate,
    'revision', pl.revision + 1,
    'allocation_group', v_group
  );
END $$;
