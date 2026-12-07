-- kind: expand
-- Expand command_outbox for leased dispatch, readiness/observation binding, and outcome detail.
ALTER TABLE production.command_outbox
  ADD COLUMN lease_generation bigint NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
  ADD COLUMN readiness_id uuid REFERENCES production.readiness(readiness_id),
  ADD COLUMN observation_id uuid REFERENCES production.run_observation(observation_id),
  ADD COLUMN confirm_intervention boolean NOT NULL DEFAULT false,
  ADD COLUMN expected_circuit_id uuid,
  ADD COLUMN expected_circuit_revision bigint,
  ADD COLUMN expected_configuration_revision bigint,
  ADD COLUMN admitted_event_id uuid,
  ADD COLUMN result_detail jsonb CHECK (result_detail IS NULL OR jsonb_typeof(result_detail) = 'object');

INSERT INTO ops.task(name) VALUES ('production_dispatch');
INSERT INTO ops.task_grant(process, task) VALUES ('service_w', 'production_dispatch');

GRANT SELECT ON production.printer_guard, production.command_outbox TO sw_ctx;
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE FUNCTION ctx.production_printer_control_state(p_printer text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.task() IS DISTINCT FROM 'status' THEN NULL
    ELSE coalesce(
      (SELECT CASE
         WHEN c.recovery_hold OR coalesce(g.maintenance_locked, false) THEN 'blocked'
         WHEN NOT c.admission_open THEN 'drain_only'
         ELSE 'managed'
       END
       FROM production.printer_profile p
       CROSS JOIN production.control c
       LEFT JOIN production.printer_guard g ON g.printer_id = p.printer_id
       WHERE p.printer_id = p_printer AND c.singleton),
      'unmanaged'
    )
  END
$$;

CREATE FUNCTION ctx.production_execution_actor(p_action text, p_owner text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx.user_id()
  WHERE ctx.kind() = 'user'
    AND (p_owner IS NULL OR ctx.production_visible(p_owner))
    AND p_action IN ('stage', 'start', 'resume', 'pause', 'cancel', 'reconcile')
    AND ctx.has(
      CASE p_action
        WHEN 'stage' THEN 'production.execution.stage'
        WHEN 'start' THEN 'production.execution.start'
        WHEN 'resume' THEN 'production.execution.start'
        WHEN 'pause' THEN 'production.execution.pause_cancel'
        WHEN 'cancel' THEN 'production.execution.pause_cancel'
        WHEN 'reconcile' THEN 'production.execution.reconcile'
      END,
      2::smallint
    )
$$;

CREATE FUNCTION ctx.production_actor_authorized_for_dispatch(
  p_actor text, p_action text, p_owner text, p_project text, p_pool text, p_printer text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  canonical text;
  u_role text;
  u_active boolean;
  scope_enabled boolean;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN false; END IF;
  IF p_actor IS NULL OR p_owner IS NULL THEN RETURN false; END IF;
  canonical := CASE p_action
    WHEN 'stage' THEN 'production.execution.stage'
    WHEN 'start' THEN 'production.execution.start'
    WHEN 'resume' THEN 'production.execution.start'
    WHEN 'pause' THEN 'production.execution.pause_cancel'
    WHEN 'cancel' THEN 'production.execution.pause_cancel'
    WHEN 'reconcile' THEN 'production.execution.reconcile'
    ELSE NULL
  END;
  IF canonical IS NULL THEN RETURN false; END IF;
  SELECT role_id, active INTO u_role, u_active FROM identity.app_user WHERE id = p_actor;
  IF NOT FOUND OR NOT u_active THEN RETURN false; END IF;
  IF NOT EXISTS (
    SELECT 1 FROM policy.function f
    JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u_role
    WHERE f.canonical_key = canonical AND g.level >= 2
  ) THEN RETURN false; END IF;
  IF p_actor <> p_owner AND NOT EXISTS (
    SELECT 1 FROM policy.function f
    JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u_role
    WHERE f.canonical_key = 'production.jobs.manage_all' AND g.level >= 2
  ) THEN RETURN false; END IF;
  SELECT enabled INTO scope_enabled FROM production.scope_deployment WHERE singleton;
  IF FOUND THEN
    IF NOT scope_enabled THEN RETURN false; END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.scope_project_map m
      JOIN production.scope_membership person USING (department_key, site_key, project_scope)
      WHERE m.owner_id = p_owner AND m.project_key = coalesce(p_project, '')
        AND person.user_id = p_actor AND person.pool_scope = ''
        AND (p_pool IS NULL OR EXISTS (
          SELECT 1 FROM production.scope_pool_map pm
          JOIN production.scope_membership member
            ON member.pool_scope = pm.pool_scope
           AND member.department_key = m.department_key
           AND member.site_key = m.site_key
           AND member.project_scope = m.project_scope
           AND member.user_id = person.user_id
          WHERE pm.owner_id = m.owner_id AND pm.project_key = m.project_key AND pm.pool_id = p_pool
        ))
    ) THEN RETURN false; END IF;
    IF p_printer IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.printer_profile pr
      WHERE pr.printer_id = p_printer AND pr.owner_id = p_owner
        AND coalesce(pr.project_id, '') = coalesce(p_project, '')
        AND pr.pool_id IS NOT DISTINCT FROM p_pool
    ) THEN RETURN false; END IF;
  END IF;
  RETURN true;
END $$;

CREATE FUNCTION ctx.production_command_get(p_command uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT jsonb_build_object(
    'command_id', ci.command_id,
    'attempt_id', ci.attempt_id,
    'action', ci.action,
    'state', ci.state,
    'revision', ci.revision,
    'actor_id', ci.actor_id,
    'created_at', ci.created_at,
    'send_admitted_at', co.send_admitted_at,
    'acknowledged_at', co.acknowledged_at,
    'result_detail', co.result_detail,
    'attempt_state', a.state,
    'attempt_revision', a.revision,
    'claim_state', ec.state
  )
  FROM production.command_intent ci
  JOIN production.command_outbox co ON co.command_id = ci.command_id
  JOIN production.attempt a ON a.attempt_id = ci.attempt_id
  JOIN production.printer_profile p ON p.printer_id = a.printer_id
  JOIN production.execution_claim ec ON ec.claim_id = ci.claim_id
  WHERE ci.command_id = p_command
    AND ctx.kind() = 'user'
    AND ctx.has('production.jobs.view', 1::smallint)
    AND ctx.production_visible(ci.owner_id)
    AND ctx.production_scope_match(ci.owner_id, nullif(ci.project_key, ''), p.pool_id)
    AND ctx.production_scope_related('attempt', ci.attempt_id)
$$;

CREATE OR REPLACE FUNCTION ctx.production_scope_event(p_owner text, p_project text, p_pool text, p_printer text, p_source text, p_payload jsonb)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE mode integer := ctx.production_scope_mode(); subject uuid;
BEGIN
  IF mode <> 1 THEN RETURN mode = 0; END IF;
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

REVOKE ALL ON FUNCTION
  ctx.production_printer_control_state(text),
  ctx.production_execution_actor(text, text),
  ctx.production_actor_authorized_for_dispatch(text, text, text, text, text, text),
  ctx.production_command_get(uuid),
  ctx.production_scope_event(text, text, text, text, text, jsonb)
FROM PUBLIC;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION api.production_maintenance_clear(p_printer text, p_reason text, p_revision bigint, p_completion_id uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  p production.printer_profile%ROWTYPE;
  actor text;
  guard production.printer_guard%ROWTYPE;
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_revision IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512 OR p_completion_id IS NULL
    THEN RETURN '{"outcome":"invalid"}'; END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO p FROM production.printer_profile WHERE printer_id = p_printer FOR SHARE;
  actor := ctx.production_readiness_actor('production.maintenance.manage', p.owner_id);
  IF p.printer_id IS NULL OR actor IS NULL THEN RETURN '{"outcome":"not_found"}'; END IF;
  INSERT INTO production.printer_guard(printer_id, generation) VALUES (p_printer, p.registry_generation) ON CONFLICT DO NOTHING;
  SELECT * INTO STRICT guard FROM production.printer_guard WHERE printer_id = p_printer FOR UPDATE;
  IF p_revision IS DISTINCT FROM guard.maintenance_revision OR guard.unsettled_claim IS NOT NULL
    THEN RETURN '{"outcome":"conflict"}'; END IF;
  UPDATE production.printer_guard
    SET maintenance_locked = false,
        maintenance_revision = maintenance_revision + 1,
        ready_snapshot = NULL,
        idle_epoch = idle_epoch + 1
    WHERE printer_id = p_printer;
  UPDATE production.readiness SET invalidated_at = clock_timestamp()
    WHERE printer_id = p_printer AND consumed_at IS NULL AND invalidated_at IS NULL;
  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('maintenance.changed', p.owner_id, p.project_id, p.pool_id, p_printer, clock_timestamp(), 'manual_maintenance',
      gen_random_uuid()::text, jsonb_build_object('locked', false, 'actor', actor, 'reason', p_reason,
        'revision', guard.maintenance_revision + 1, 'completion_ref', p_completion_id::text));
  RETURN jsonb_build_object('outcome', 'ok', 'maintenance_locked', false, 'revision', guard.maintenance_revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_maintenance_clear(text, text, bigint, uuid) FROM PUBLIC;

CREATE FUNCTION production.dispatch_fact(
  p_machine text, p_subject uuid, p_from text, p_to text, p_rev bigint, p_actor text, p_facts text[], p_evidence jsonb
) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NOT (
    (p_machine = 'command' AND (p_from, p_to) IN (
      ('pending', 'claimed'), ('pending', 'cancelled'),
      ('claimed', 'pending'), ('claimed', 'send_admitted'), ('claimed', 'rejected'), ('claimed', 'cancelled'),
      ('send_admitted', 'acknowledged'), ('send_admitted', 'uncertain'), ('send_admitted', 'confirmed'), ('send_admitted', 'rejected'),
      ('acknowledged', 'confirmed'), ('acknowledged', 'uncertain'), ('acknowledged', 'rejected'),
      ('uncertain', 'confirmed'), ('uncertain', 'rejected')
    ))
    OR (p_machine = 'attempt' AND (p_from, p_to) IN (
      ('allocated', 'staging'), ('allocated', 'not_started'),
      ('staging', 'staged'), ('staging', 'uncertain'), ('staging', 'not_started'),
      ('staged', 'starting'), ('staged', 'not_started'),
      ('starting', 'running'), ('starting', 'paused'), ('starting', 'uncertain'),
      ('starting', 'completed'), ('starting', 'failed'), ('starting', 'cancelled'), ('starting', 'not_started'),
      ('running', 'paused'), ('running', 'completed'), ('running', 'failed'), ('running', 'cancelled'), ('running', 'uncertain'),
      ('paused', 'running'), ('paused', 'failed'), ('paused', 'cancelled'), ('paused', 'completed'), ('paused', 'uncertain'),
      ('uncertain', 'running'), ('uncertain', 'paused'), ('uncertain', 'completed'),
      ('uncertain', 'failed'), ('uncertain', 'cancelled'), ('uncertain', 'not_started')
    ))
    OR (p_machine = 'plate' AND (p_from, p_to) IN (
      ('assigned', 'queued'), ('assigned', 'executing'),
      ('executing', 'quality_review'), ('executing', 'rework_required'), ('executing', 'cancelled')
    ))
  ) OR NOT production.edge_matches(p_machine, p_from, p_to, p_facts) THEN
    RAISE check_violation;
  END IF;
  INSERT INTO production.lifecycle_fact(machine, subject_id, from_state, to_state, revision, actor, evidence)
    VALUES (p_machine, p_subject, p_from, p_to, p_rev, p_actor,
      jsonb_build_object('facts', p_facts, 'source', coalesce(p_evidence, '{}'::jsonb)));
END $$;
REVOKE ALL ON FUNCTION production.dispatch_fact(text, uuid, text, text, bigint, text, text[], jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION api.production_manual_control_eligible(
  p_action text, p_attempt uuid, p_revision bigint,
  p_observation uuid, p_confirm_intervention boolean, p_epoch uuid
) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT EXISTS(SELECT FROM production.attempt a JOIN production.plate pl USING(plate_id)
    JOIN production.job j ON j.job_id=pl.job_id JOIN production.run_observation o ON o.attempt_id=a.attempt_id
    JOIN production.observation_checkpoint c ON c.printer_id=a.printer_id
    JOIN production.printer_profile p ON p.printer_id=a.printer_id
    JOIN production.endpoint_target_revision v ON v.kind='physical' AND v.target_id=p.printer_id
    JOIN production.control gate ON gate.singleton
    WHERE a.attempt_id=p_attempt AND a.revision=p_revision AND pl.state='executing'
      AND p.owner_id=a.owner_id AND coalesce(p.project_id,'')=a.project_key
      AND ctx.production_readiness_actor(CASE WHEN p_action='resume' THEN 'production.execution.start'
        ELSE 'production.execution.pause_cancel' END,a.owner_id) IS NOT NULL
      AND p_action IN ('resume','pause','cancel') AND o.observation_id=p_observation
      AND o.identity_proof IN ('correlated_run','reconciled_run') AND o.run_identity=a.run_identity
      AND o.observed_state=a.state AND a.state IN ('running','paused') AND c.connectivity='online'
      AND c.event_epoch=gate.event_epoch AND o.event_epoch=c.event_epoch AND o.enrollment=v.generation
      AND c.registry_generation=p.registry_generation AND o.generation=p.registry_generation
      AND c.last_state=CASE WHEN a.state='running' THEN 'printing' ELSE 'paused' END
      AND o.occurred_at=c.last_report AND c.last_report BETWEEN clock_timestamp()-interval '15 seconds' AND clock_timestamp()
      AND NOT EXISTS(SELECT FROM production.run_observation newer WHERE newer.attempt_id=a.attempt_id
        AND newer.observation_id<>p_observation AND newer.occurred_at>=o.occurred_at)
      AND (gate.admission_open OR p_action IN ('pause','cancel')) AND NOT gate.recovery_hold AND gate.admission_epoch=p_epoch
      AND (p_action='pause' AND a.state='running' AND NOT p_confirm_intervention
        OR p_action='cancel' AND NOT p_confirm_intervention
        OR p_action='resume' AND a.state='paused' AND p_confirm_intervention AND NOT j.recovery_held
          AND NOT EXISTS(SELECT FROM production.printer_guard g WHERE g.printer_id=p.printer_id AND g.maintenance_locked)))
$$;
REVOKE ALL ON FUNCTION api.production_manual_control_eligible(text, uuid, bigint, uuid, boolean, uuid) FROM PUBLIC;

CREATE FUNCTION api.production_enqueue_command(
  p_attempt uuid, p_action text, p_attempt_revision bigint, p_operation uuid, p_epoch uuid,
  p_readiness uuid, p_observation uuid, p_confirm_intervention boolean,
  p_circuit uuid, p_circuit_revision bigint, p_config_revision bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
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
  IF p_action NOT IN ('stage', 'start', 'resume', 'pause', 'cancel') THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF ctx.production_execution_actor(p_action, NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_attempt IS NULL OR p_attempt_revision IS NULL OR p_operation IS NULL OR p_epoch IS NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch
      AND (admission_open OR p_action IN ('pause', 'cancel'))
    FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;
  actor := ctx.production_execution_actor(p_action, a.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  SELECT * INTO existing_cmd FROM production.command_intent WHERE operation_key = p_operation;
  IF FOUND THEN
    IF existing_cmd.attempt_id = p_attempt AND existing_cmd.action = p_action THEN
      RETURN jsonb_build_object('outcome', 'existing', 'command_id', existing_cmd.command_id,
        'state', existing_cmd.state, 'revision', existing_cmd.revision);
    END IF;
    RETURN '{"outcome":"conflict"}';
  END IF;
  PERFORM production.lock_manual_guards(
    CASE WHEN p_circuit IS NOT NULL THEN ARRAY[p_circuit] ELSE '{}'::uuid[] END,
    ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, NULL
  );
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  IF a.revision IS DISTINCT FROM p_attempt_revision THEN RETURN '{"outcome":"conflict"}'; END IF;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
  now_at := clock_timestamp();
  SELECT * INTO claim FROM production.execution_claim
    WHERE attempt_id = p_attempt AND state = 'active' AND lease_until > now_at;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF EXISTS (
    SELECT 1 FROM production.command_intent
    WHERE attempt_id = p_attempt AND state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
  ) THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  IF p_action = 'stage' THEN
    IF a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned' OR coalesce(pg.maintenance_locked, false) THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
  ELSIF p_action = 'start' THEN
    IF a.state <> 'staged' OR pl.state <> 'assigned' OR coalesce(pg.maintenance_locked, false) OR p_readiness IS NULL THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.readiness r
      WHERE r.readiness_id = p_readiness AND r.plate_id = a.plate_id AND r.printer_id = a.printer_id
        AND r.invalidated_at IS NULL AND r.consumed_at IS NULL AND r.expires_at > now_at AND r.checklist IS NOT NULL
    ) THEN RETURN '{"outcome":"conflict"}'; END IF;
  ELSE
    IF p_observation IS NULL OR NOT api.production_manual_control_eligible(
      p_action, p_attempt, p_attempt_revision, p_observation, coalesce(p_confirm_intervention, false), p_epoch
    ) THEN RETURN '{"outcome":"conflict"}'; END IF;
  END IF;
  cmd_id := gen_random_uuid();
  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.queued', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_dispatch', cmd_id::text,
      jsonb_build_object('command_id', cmd_id, 'attempt_id', p_attempt, 'action', p_action, 'actor_id', actor));
  INSERT INTO production.command_intent(
    command_id, attempt_id, owner_id, project_key, actor_id, claim_id, claim_generation,
    operation_key, action, state, event_id, created_at
  ) VALUES (
    cmd_id, p_attempt, a.owner_id, a.project_key, actor, claim.claim_id, claim.generation,
    p_operation, p_action, 'pending', evt_id, now_at
  );
  INSERT INTO production.command_outbox(
    command_id, delivery_epoch, lease_generation, readiness_id, observation_id, confirm_intervention,
    expected_circuit_id, expected_circuit_revision, expected_configuration_revision
  ) VALUES (
    cmd_id, p_epoch, 0, p_readiness, p_observation, coalesce(p_confirm_intervention, false),
    p_circuit, p_circuit_revision, p_config_revision
  );
  RETURN jsonb_build_object('outcome', 'ok', 'command_id', cmd_id, 'state', 'pending', 'revision', 1);
END $$;
REVOKE ALL ON FUNCTION api.production_enqueue_command(uuid, text, bigint, uuid, uuid, uuid, uuid, boolean, uuid, bigint, bigint) FROM PUBLIC;

CREATE FUNCTION api.production_claim_command(p_command uuid, p_worker text, p_epoch uuid, p_lease_s integer) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
  a production.attempt%ROWTYPE;
  art production.artifact%ROWTYPE;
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
    'circuit_revision', co.expected_circuit_revision
  );
END $$;
REVOKE ALL ON FUNCTION api.production_claim_command(uuid, text, uuid, integer) FROM PUBLIC;

CREATE FUNCTION api.production_release_command_lease(p_command uuid, p_expected_gen bigint, p_worker text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_command IS NULL OR p_expected_gen IS NULL OR p_worker IS NULL OR length(btrim(p_worker)) NOT BETWEEN 1 AND 160 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO co FROM production.command_outbox WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF ci.state IS DISTINCT FROM 'claimed' OR co.send_admitted_at IS NOT NULL
    OR co.lease_generation IS DISTINCT FROM p_expected_gen OR co.lease_owner IS DISTINCT FROM p_worker THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  PERFORM production.dispatch_fact(
    'command', p_command, 'claimed', 'pending', ci.revision + 1, p_worker,
    ARRAY['lease_expired_or_released', 'no_prior_send_admission', 'generation_compare_and_set'],
    jsonb_build_object('worker', p_worker, 'lease_generation', p_expected_gen)
  );
  UPDATE production.command_intent SET state = 'pending', revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox SET lease_owner = NULL, lease_until = NULL WHERE command_id = p_command;
  RETURN jsonb_build_object('outcome', 'ok', 'command_id', p_command, 'state', 'pending',
    'revision', ci.revision + 1, 'lease_generation', co.lease_generation);
END $$;
REVOKE ALL ON FUNCTION api.production_release_command_lease(uuid, bigint, text) FROM PUBLIC;

CREATE FUNCTION api.production_admit_command_send(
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
        'actor_id', ci.actor_id, 'worker', p_worker, 'lease_generation', co.lease_generation));

  PERFORM production.dispatch_fact(
    'command', p_command, 'claimed', 'send_admitted', ci.revision + 1, p_worker,
    ARRAY['current_action_authority', 'all_action_specific_gates', 'durable_positive_audit', 'canonical_locks', 'generation_current'],
    jsonb_build_object('event_id', evt_id, 'worker', p_worker, 'lease_generation', co.lease_generation)
  );
  UPDATE production.command_intent SET state = 'send_admitted', revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox SET send_admitted_at = now_at, admitted_event_id = evt_id WHERE command_id = p_command;

  RETURN jsonb_build_object('outcome', 'ok', 'command_id', p_command, 'state', 'send_admitted',
    'revision', ci.revision + 1, 'admitted_event_id', evt_id, 'send_admitted_at', now_at);
END $$;
REVOKE ALL ON FUNCTION api.production_admit_command_send(uuid, bigint, text, uuid, text, uuid, bigint) FROM PUBLIC;

CREATE FUNCTION api.production_record_command_outcome(
  p_command uuid, p_expected_gen bigint, p_worker text, p_outcome text, p_detail jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  now_at timestamptz;
  evt_kind text;
  facts text[];
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_command IS NULL OR p_expected_gen IS NULL OR p_worker IS NULL OR length(btrim(p_worker)) NOT BETWEEN 1 AND 160
    OR p_outcome NOT IN ('acknowledged', 'confirmed', 'rejected', 'uncertain')
    OR (p_detail IS NOT NULL AND jsonb_typeof(p_detail) IS DISTINCT FROM 'object') THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO co FROM production.command_outbox WHERE command_id = p_command FOR UPDATE;
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = ci.attempt_id FOR UPDATE;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  IF co.lease_generation IS DISTINCT FROM p_expected_gen OR co.lease_owner IS DISTINCT FROM p_worker THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  now_at := clock_timestamp();
  IF p_outcome = 'acknowledged' THEN
    IF ci.state <> 'send_admitted' THEN RETURN '{"outcome":"conflict"}'; END IF;
    facts := ARRAY['qualified_correlated_ack_receipt'];
    evt_kind := 'command.acknowledged';
  ELSIF p_outcome = 'confirmed' THEN
    IF ci.state NOT IN ('send_admitted', 'acknowledged') THEN RETURN '{"outcome":"conflict"}'; END IF;
    facts := ARRAY['command_effect_proven', 'exact_operation_identity'];
    evt_kind := 'command.sent';
  ELSIF p_outcome = 'rejected' THEN
    IF ci.state NOT IN ('claimed', 'send_admitted', 'acknowledged') THEN RETURN '{"outcome":"conflict"}'; END IF;
    IF ci.state = 'claimed' THEN
      facts := ARRAY['current_gate_rejection_recorded', 'no_prior_send_admission'];
    ELSE
      facts := ARRAY['command_no_effect_proven', 'exact_operation_identity'];
    END IF;
    evt_kind := 'command.sent';
  ELSE
    IF ci.state NOT IN ('send_admitted', 'acknowledged') THEN RETURN '{"outcome":"conflict"}'; END IF;
    IF ci.state = 'send_admitted' THEN
      facts := ARRAY['command_response_uncertain', 'no_retry'];
    ELSE
      facts := ARRAY['command_response_or_effect_uncertain', 'no_retry'];
    END IF;
    evt_kind := 'command.uncertain';
  END IF;

  PERFORM production.dispatch_fact('command', p_command, ci.state, p_outcome, ci.revision + 1, p_worker, facts, p_detail);
  UPDATE production.command_intent SET state = p_outcome, revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox
    SET acknowledged_at = CASE WHEN p_outcome = 'acknowledged' THEN coalesce(acknowledged_at, now_at) ELSE acknowledged_at END,
        lease_owner = CASE WHEN p_outcome = 'acknowledged' THEN lease_owner ELSE NULL END,
        lease_until = CASE WHEN p_outcome = 'acknowledged' THEN lease_until ELSE NULL END,
        result_detail = coalesce(p_detail, result_detail)
    WHERE command_id = p_command;

  IF p_outcome = 'confirmed' AND ci.action = 'stage' AND a.state = 'staging' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'staging', 'staged', a.revision + 1, p_worker,
      ARRAY['stage_verified', 'no_start_admission_proven'], p_detail
    );
    UPDATE production.attempt SET state = 'staged', previous_known_state = 'staging', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
  ELSIF p_outcome = 'rejected' AND ci.action = 'stage' AND a.state = 'staging' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'staging', 'not_started', a.revision + 1, p_worker,
      ARRAY['prestart_withdrawal_authorized', 'no_start_effect_proven', 'remote_stage_reconciled'], p_detail
    );
    UPDATE production.attempt SET state = 'cancelled', no_start_proven = true, previous_known_state = 'staging', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
    UPDATE production.execution_claim SET state = 'released'
      WHERE attempt_id = a.attempt_id AND state <> 'released';
    UPDATE production.material_reservation SET state = 'released'
      WHERE attempt_id = a.attempt_id AND state IN ('held', 'uncertain');
    SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id FOR UPDATE;
    IF pl.state = 'assigned' THEN
      PERFORM production.dispatch_fact(
        'plate', pl.plate_id, 'assigned', 'queued', pl.revision + 1, p_worker,
        ARRAY['current_actor_authorized', 'safe_prestart_release', 'commitments_released_or_reviewed'], p_detail
      );
      UPDATE production.plate SET state = 'queued', revision = revision + 1 WHERE plate_id = pl.plate_id;
    END IF;
  ELSIF p_outcome = 'rejected' AND ci.action = 'start' AND a.state = 'starting' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'starting', 'not_started', a.revision + 1, p_worker,
      ARRAY['no_start_effect_proven'], p_detail
    );
    UPDATE production.attempt SET state = 'cancelled', no_start_proven = true, previous_known_state = 'starting', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
    UPDATE production.execution_claim SET state = 'released'
      WHERE attempt_id = a.attempt_id AND state <> 'released';
    UPDATE production.material_reservation SET state = 'released'
      WHERE attempt_id = a.attempt_id AND state IN ('held', 'uncertain');
    SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id FOR UPDATE;
    IF pl.state = 'executing' THEN
      PERFORM production.dispatch_fact(
        'plate', pl.plate_id, 'executing', 'rework_required', pl.revision + 1, p_worker,
        ARRAY['attempt_failed_cancelled_or_not_started_evidence', 'demand_still_open'], p_detail
      );
      UPDATE production.plate SET state = 'rework_required', revision = revision + 1 WHERE plate_id = pl.plate_id;
    END IF;
  ELSIF p_outcome = 'uncertain' THEN
    IF ci.action = 'stage' AND a.state = 'staging' THEN
      PERFORM production.dispatch_fact(
        'attempt', a.attempt_id, 'staging', 'uncertain', a.revision + 1, p_worker,
        ARRAY['stage_outcome_ambiguous', 'claim_retained'], p_detail
      );
      UPDATE production.attempt SET state = 'uncertain', previous_known_state = 'staging', revision = revision + 1
        WHERE attempt_id = a.attempt_id;
      UPDATE production.execution_claim SET state = 'uncertain' WHERE attempt_id = a.attempt_id AND state = 'active';
    ELSIF a.state IN ('starting', 'running', 'paused')
      AND (
        (ci.action = 'start' AND a.state = 'starting')
        OR (ci.action = 'resume' AND a.state = 'paused')
        OR (ci.action = 'pause' AND a.state = 'running')
        OR (ci.action = 'cancel' AND a.state IN ('running', 'paused'))
      ) THEN
      PERFORM production.dispatch_fact(
        'attempt', a.attempt_id, a.state, 'uncertain', a.revision + 1, p_worker,
        ARRAY['observation_uncertain', 'claim_retained'], p_detail
      );
      UPDATE production.attempt SET state = 'uncertain', previous_known_state = a.state, revision = revision + 1
        WHERE attempt_id = a.attempt_id;
      UPDATE production.execution_claim SET state = 'uncertain' WHERE attempt_id = a.attempt_id AND state = 'active';
    END IF;
  END IF;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_kind, ci.owner_id, nullif(ci.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_dispatch', p_command::text || '/' || p_outcome || '/' || (ci.revision + 1)::text,
      jsonb_build_object('command_id', p_command, 'attempt_id', a.attempt_id, 'action', ci.action,
        'outcome', p_outcome, 'detail', coalesce(p_detail, '{}'::jsonb)));

  RETURN jsonb_build_object('outcome', 'ok', 'command_id', p_command, 'state', p_outcome, 'revision', ci.revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_record_command_outcome(uuid, bigint, text, text, jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_reconcile_attempt(
  p_attempt uuid, p_revision bigint, p_target_state text, p_run_identity text,
  p_evidence text, p_command_id uuid, p_command_outcome text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  ci production.command_intent%ROWTYPE;
  facts text[];
  cmd_facts text[];
  now_at timestamptz;
BEGIN
  IF ctx.production_execution_actor('reconcile', NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_attempt IS NULL OR p_revision IS NULL
    OR p_target_state NOT IN ('running', 'paused', 'completed', 'failed', 'cancelled', 'not_started')
    OR p_evidence IS NULL OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 1000
    OR (p_command_id IS NOT NULL AND p_command_outcome NOT IN ('confirmed', 'rejected')) THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  IF p_target_state <> 'not_started' AND (p_run_identity IS NULL OR length(btrim(p_run_identity)) NOT BETWEEN 1 AND 160) THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;
  actor := ctx.production_execution_actor('reconcile', a.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  PERFORM production.lock_manual_guards('{}'::uuid[], ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, p_command_id);
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  IF a.revision IS DISTINCT FROM p_revision OR production.attempt_phase(a.state, a.no_start_proven) <> 'uncertain' THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF p_target_state <> 'not_started' AND a.run_identity IS NOT NULL AND a.run_identity IS DISTINCT FROM p_run_identity THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF p_target_state = 'not_started' AND (a.run_identity IS NOT NULL OR a.previous_known_state IN ('running', 'paused')) THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF p_command_id IS NOT NULL THEN
    SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command_id AND attempt_id = p_attempt;
    IF NOT FOUND OR ci.state <> 'uncertain' THEN RETURN '{"outcome":"conflict"}'; END IF;
  END IF;

  facts := CASE p_target_state
    WHEN 'running' THEN ARRAY['reconciliation_running_evidence', 'exact_run_identity']
    WHEN 'paused' THEN ARRAY['reconciliation_paused_evidence', 'exact_run_identity']
    WHEN 'completed' THEN ARRAY['reconciliation_completed_evidence', 'terminal_identity_proven']
    WHEN 'failed' THEN ARRAY['reconciliation_failed_evidence', 'terminal_identity_proven']
    WHEN 'cancelled' THEN ARRAY['reconciliation_cancelled_evidence', 'terminal_identity_proven']
    WHEN 'not_started' THEN ARRAY['reconciliation_no_start_effect_proven']
  END;
  now_at := clock_timestamp();
  PERFORM production.dispatch_fact(
    'attempt', p_attempt, 'uncertain', p_target_state, a.revision + 1, actor, facts,
    jsonb_build_object('evidence', p_evidence, 'run_identity', p_run_identity)
  );
  UPDATE production.attempt
    SET state = CASE WHEN p_target_state = 'not_started' THEN 'cancelled' ELSE p_target_state END,
        no_start_proven = (p_target_state = 'not_started'),
        run_identity = coalesce(run_identity, nullif(btrim(p_run_identity), '')),
        previous_known_state = 'uncertain',
        revision = revision + 1
    WHERE attempt_id = p_attempt;

  IF p_target_state IN ('completed', 'failed', 'cancelled', 'not_started') THEN
    UPDATE production.execution_claim SET state = 'released' WHERE attempt_id = p_attempt AND state <> 'released';
    IF pl.state = 'executing' THEN
      IF p_target_state = 'completed' THEN
        PERFORM production.dispatch_fact(
          'plate', pl.plate_id, 'executing', 'quality_review', pl.revision + 1, actor,
          ARRAY['attempt_completed_evidence', 'qa_inspection_pending'],
          jsonb_build_object('attempt_id', p_attempt, 'evidence', p_evidence)
        );
        UPDATE production.plate SET state = 'quality_review', revision = revision + 1 WHERE plate_id = pl.plate_id;
      ELSE
        PERFORM production.dispatch_fact(
          'plate', pl.plate_id, 'executing', 'rework_required', pl.revision + 1, actor,
          ARRAY['attempt_failed_cancelled_or_not_started_evidence', 'demand_still_open'],
          jsonb_build_object('attempt_id', p_attempt, 'evidence', p_evidence)
        );
        UPDATE production.plate SET state = 'rework_required', revision = revision + 1 WHERE plate_id = pl.plate_id;
      END IF;
    END IF;
  ELSE
    UPDATE production.execution_claim SET state = 'active' WHERE attempt_id = p_attempt AND state = 'uncertain';
  END IF;

  IF p_command_id IS NOT NULL THEN
    cmd_facts := CASE p_command_outcome
      WHEN 'confirmed' THEN ARRAY['reconciliation_command_effect_proven', 'exact_operation_identity']
      ELSE ARRAY['reconciliation_command_no_effect_proven', 'exact_operation_identity']
    END;
    PERFORM production.dispatch_fact(
      'command', p_command_id, 'uncertain', p_command_outcome, ci.revision + 1, actor, cmd_facts,
      jsonb_build_object('evidence', p_evidence)
    );
    UPDATE production.command_intent SET state = p_command_outcome, revision = revision + 1 WHERE command_id = p_command_id;
    UPDATE production.command_outbox
      SET result_detail = jsonb_build_object('reconciled_by', actor, 'evidence', p_evidence)
      WHERE command_id = p_command_id;
    INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
      VALUES ('command.reconciled', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
        'manual_reconcile', p_command_id::text || '/reconciled',
        jsonb_build_object('command_id', p_command_id, 'attempt_id', p_attempt, 'outcome', p_command_outcome, 'actor_id', actor));
  END IF;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('attempt.state_changed', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_reconcile', p_attempt::text || '/' || (a.revision + 1)::text,
      jsonb_build_object('attempt_id', p_attempt, 'state', p_target_state, 'actor_id', actor, 'evidence', p_evidence));

  RETURN jsonb_build_object('outcome', 'ok', 'attempt_id', p_attempt, 'state', p_target_state, 'revision', a.revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_attempt(uuid, bigint, text, text, text, uuid, text) FROM PUBLIC;

CREATE FUNCTION api.production_reap_stale_commands(p_epoch uuid, p_limit integer) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  rec record;
  now_at timestamptz;
  released_count integer := 0;
  uncertain_count integer := 0;
  facts text[];
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_epoch IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN RETURN '{"outcome":"invalid"}'; END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  now_at := clock_timestamp();
  FOR rec IN
    SELECT ci.command_id, ci.attempt_id, ci.owner_id, ci.project_key, ci.action, ci.state, ci.revision,
           co.lease_generation, a.printer_id, a.state AS attempt_state, a.revision AS attempt_revision, pr.pool_id
    FROM production.command_intent ci
    JOIN production.command_outbox co ON co.command_id = ci.command_id
    JOIN production.attempt a ON a.attempt_id = ci.attempt_id
    JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
    WHERE co.delivery_epoch = p_epoch
      AND ci.state IN ('claimed', 'send_admitted', 'acknowledged')
      AND co.lease_until IS NOT NULL AND co.lease_until <= now_at
    ORDER BY ci.created_at, ci.command_id
    LIMIT p_limit
    FOR UPDATE OF ci, co, a SKIP LOCKED
  LOOP
    IF rec.state = 'claimed' THEN
      PERFORM production.dispatch_fact(
        'command', rec.command_id, 'claimed', 'pending', rec.revision + 1, 'reaper',
        ARRAY['lease_expired_or_released', 'no_prior_send_admission', 'generation_compare_and_set'],
        jsonb_build_object('lease_generation', rec.lease_generation, 'epoch', p_epoch)
      );
      UPDATE production.command_intent SET state = 'pending', revision = revision + 1 WHERE command_id = rec.command_id;
      UPDATE production.command_outbox SET lease_owner = NULL, lease_until = NULL WHERE command_id = rec.command_id;
      released_count := released_count + 1;
    ELSE
      facts := CASE rec.state
        WHEN 'send_admitted' THEN ARRAY['command_response_uncertain', 'no_retry']
        ELSE ARRAY['command_response_or_effect_uncertain', 'no_retry']
      END;
      PERFORM production.dispatch_fact(
        'command', rec.command_id, rec.state, 'uncertain', rec.revision + 1, 'reaper', facts,
        jsonb_build_object('lease_generation', rec.lease_generation, 'epoch', p_epoch)
      );
      UPDATE production.command_intent SET state = 'uncertain', revision = revision + 1 WHERE command_id = rec.command_id;
      UPDATE production.command_outbox SET lease_owner = NULL, lease_until = NULL WHERE command_id = rec.command_id;
      IF rec.action = 'stage' AND rec.attempt_state = 'staging' THEN
        PERFORM production.dispatch_fact(
          'attempt', rec.attempt_id, 'staging', 'uncertain', rec.attempt_revision + 1, 'reaper',
          ARRAY['stage_outcome_ambiguous', 'claim_retained'],
          jsonb_build_object('command_id', rec.command_id, 'epoch', p_epoch)
        );
        UPDATE production.attempt SET state = 'uncertain', previous_known_state = 'staging', revision = revision + 1
          WHERE attempt_id = rec.attempt_id;
        UPDATE production.execution_claim SET state = 'uncertain' WHERE attempt_id = rec.attempt_id AND state = 'active';
      ELSIF rec.attempt_state IN ('starting', 'running', 'paused')
        AND (
          (rec.action = 'start' AND rec.attempt_state = 'starting')
          OR (rec.action = 'resume' AND rec.attempt_state = 'paused')
          OR (rec.action = 'pause' AND rec.attempt_state = 'running')
          OR (rec.action = 'cancel' AND rec.attempt_state IN ('running', 'paused'))
        ) THEN
        PERFORM production.dispatch_fact(
          'attempt', rec.attempt_id, rec.attempt_state, 'uncertain', rec.attempt_revision + 1, 'reaper',
          ARRAY['observation_uncertain', 'claim_retained'],
          jsonb_build_object('command_id', rec.command_id, 'epoch', p_epoch)
        );
        UPDATE production.attempt SET state = 'uncertain', previous_known_state = rec.attempt_state, revision = revision + 1
          WHERE attempt_id = rec.attempt_id;
        UPDATE production.execution_claim SET state = 'uncertain' WHERE attempt_id = rec.attempt_id AND state = 'active';
      END IF;
      INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
        VALUES ('command.uncertain', rec.owner_id, nullif(rec.project_key, ''), rec.pool_id, rec.printer_id, now_at,
          'manual_dispatch', rec.command_id::text || '/uncertain/' || (rec.revision + 1)::text,
          jsonb_build_object('command_id', rec.command_id, 'attempt_id', rec.attempt_id, 'action', rec.action, 'reason', 'lease_expired'));
      uncertain_count := uncertain_count + 1;
    END IF;
  END LOOP;
  RETURN jsonb_build_object('outcome', 'ok', 'released', released_count, 'uncertain', uncertain_count);
END $$;
REVOKE ALL ON FUNCTION api.production_reap_stale_commands(uuid, integer) FROM PUBLIC;
