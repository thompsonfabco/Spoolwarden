-- kind: expand
-- Add artifact blob quarantine hold tracking, dispatch/assignment/preflight gates, and scoped queue/drain/command readers.

CREATE TABLE production.artifact_blob_hold (
  digest text PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),
  expected_byte_length bigint CHECK (expected_byte_length >= 0),
  reason text NOT NULL CHECK (reason IN ('missing_blob','size_mismatch','digest_mismatch','unreadable_blob')),
  detected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  resolved_at timestamptz,
  resolved_by text,
  evidence text,
  CHECK (
    (resolved_at IS NULL AND resolved_by IS NULL)
    OR (resolved_at IS NOT NULL AND length(btrim(resolved_by)) BETWEEN 1 AND 160 AND length(btrim(coalesce(evidence,''))) BETWEEN 1 AND 1000)
  )
);

CREATE FUNCTION production.artifact_blob_held(p_artifact uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT EXISTS (
    SELECT 1
    FROM production.artifact a
    JOIN production.artifact_blob_hold h ON h.digest = a.digest
    WHERE a.artifact_id = p_artifact
      AND h.resolved_at IS NULL
  )
$$;
REVOKE ALL ON FUNCTION production.artifact_blob_held(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION production.artifact_blob_held(uuid) TO sw_ctx;

CREATE OR REPLACE FUNCTION production.job_preflight(p_job uuid) RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS(SELECT 1 FROM production.job j JOIN production.artifact_reference r ON r.reference_id=j.reference_id
    JOIN production.idempotency_receipt x ON x.job_id=j.job_id JOIN production.admission_context c ON c.context_id=x.context_id
    WHERE j.job_id=p_job AND NOT j.recovery_held AND j.recovery_disposition IS DISTINCT FROM 'already_fulfilled'
      AND NOT production.artifact_blob_held(j.artifact_id)
      AND (r.owner_id,r.project_key,r.artifact_id)=(j.owner_id,j.project_key,j.artifact_id)
      AND NOT r.quarantined AND r.parser_manifest->>'disposition'='validated'
      AND (j.request_payload->>'executable_policy_revision' IS NULL OR j.request_payload->>'executable_policy_revision'=r.policy_revision)
      AND (j.destination='hub' AND j.project_key='' AND NOT (j.request_payload ?| ARRAY['effective_configuration_revision','profile_revision'])
        OR EXISTS(SELECT 1 FROM production.endpoint_target_revision tr JOIN production.printer_profile p
          ON (tr.kind='physical' AND p.printer_id=tr.target_id) OR (tr.kind='pool' AND p.pool_id=tr.target_id)
          WHERE tr.target_id=j.destination AND tr.generation=c.target_generation
          GROUP BY tr.kind HAVING bool_and(coalesce(p.owner_id=j.owner_id AND coalesce(p.project_id,'')=j.project_key AND
            EXISTS(SELECT 1 FROM production.profile_qualification q WHERE q.printer_id=p.printer_id
              AND q.registration_generation=p.registry_generation AND q.configuration_digest=p.config_digest AND q.profile_revision=p.revision
              AND (j.request_payload->>'profile_revision' IS NULL OR q.profile_revision::text=j.request_payload->>'profile_revision')
              AND (j.request_payload->>'effective_configuration_revision' IS NULL OR q.configuration_revision::text=j.request_payload->>'effective_configuration_revision')),false)))))
$$;

CREATE OR REPLACE FUNCTION production.note_scope_submission() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_TABLE_NAME='admission_context' THEN
    -- Restore, retention and migrations cannot turn an ambiguous old context into a fresh unused context.
    IF pg_catalog.has_function_privilege('ctx.production_submit_actor()', ('exec' || 'ute'))
       AND NOT pg_catalog.pg_has_role(session_user, 'sw_owner', 'MEMBER') THEN
      IF ctx.production_submit_actor()=NEW.owner_id THEN
        INSERT INTO production.scope_context_resolution(context_id,owner_id,project_key,submission_key)
          VALUES(NEW.context_id,NEW.owner_id,NEW.project_key,NEW.submission_key);
      END IF;
    END IF;
  ELSE
    UPDATE production.scope_context_resolution SET submitted_job=NEW.job_id
      WHERE context_id=NEW.context_id AND (owner_id,project_key,submission_key)=(NEW.owner_id,NEW.project_key,NEW.submission_key)
        AND submitted_job IS NULL;
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION api.production_assignment_plan(p_plate uuid,p_printer text,p_qualification uuid,p_approval uuid,p_attempt uuid,p_revision bigint)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text; pl production.plate%ROWTYPE; j production.job%ROWTYPE; q production.profile_qualification%ROWTYPE;
  profile production.printer_profile%ROWTYPE; load production.material_load_review%ROWTYPE; g production.printer_guard%ROWTYPE;
  circuit production.circuit_guard%ROWTYPE; current_claim production.execution_claim%ROWTYPE;
BEGIN
 IF ctx.production_assignment_actor(NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
 SELECT * INTO pl FROM production.plate WHERE plate_id=p_plate;
 actor:=ctx.production_assignment_actor(pl.owner_id);
 SELECT * INTO profile FROM production.printer_profile WHERE printer_id=p_printer AND owner_id=pl.owner_id AND coalesce(project_id,'')=pl.project_key;
 IF pl.plate_id IS NULL OR actor IS NULL OR profile.printer_id IS NULL OR NOT ctx.production_scope_printer(pl.owner_id,p_printer)
   THEN RETURN '{"outcome":"not_found"}'; END IF;
 SELECT * INTO j FROM production.job WHERE job_id=pl.job_id;
 IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
 IF NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND admission_open AND NOT recovery_hold)
    THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
 IF production.artifact_blob_held(pl.artifact_id)
    THEN RETURN '{"outcome":"held","reason_code":"missing_blob"}'; END IF;
 IF j.recovery_held
    THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
 IF pl.state='assigned' AND EXISTS(SELECT 1 FROM production.attempt a WHERE a.attempt_id=p_attempt AND a.plate_id=p_plate
     AND a.qualification_id=p_qualification AND a.approval_id=p_approval AND a.printer_id=p_printer) THEN
   SELECT * INTO current_claim FROM production.execution_claim WHERE attempt_id=p_attempt AND state='active';
   IF FOUND THEN RETURN jsonb_build_object('outcome','existing','attempt_id',p_attempt,'plate_id',p_plate,
     'claim_id',current_claim.claim_id,'revision',pl.revision); END IF;
 END IF;
 IF pl.state<>'queued' OR pl.revision<>p_revision OR NOT production.job_preflight(j.job_id)
    OR (j.destination NOT IN ('hub',p_printer) AND j.destination IS DISTINCT FROM profile.pool_id)
    OR NOT EXISTS(SELECT 1 FROM production.job_review r WHERE r.job_id=j.job_id AND r.action='approve' AND r.digest=j.request_digest
      AND r.actor<>j.owner_id AND r.expires_at>clock_timestamp() AND NOT EXISTS(SELECT 1 FROM production.job_review n
        WHERE n.job_id=r.job_id AND n.revision>r.revision AND n.action IN ('release','hold','cancel')))
    THEN RETURN '{"outcome":"held","reason_code":"job_ineligible"}'; END IF;
 SELECT * INTO q FROM production.profile_qualification WHERE qualification_id=p_qualification AND printer_id=p_printer
   AND profile_revision=profile.revision AND configuration_digest=profile.config_digest AND configuration_revision>=profile.configuration_floor
   AND registration_generation=profile.registry_generation;
 IF NOT FOUND OR NOT EXISTS(SELECT 1 FROM production.artifact_approval a JOIN production.artifact_reference f USING(reference_id)
   WHERE a.approval_id=p_approval AND a.artifact_id=j.artifact_id AND a.reference_id=j.reference_id AND a.owner_id=j.owner_id
    AND a.project_key=j.project_key AND a.configuration_digest=q.configuration_digest AND a.configuration_revision=q.configuration_revision
    AND a.expires_at>clock_timestamp() AND NOT f.quarantined) THEN RETURN '{"outcome":"held","reason_code":"qualification_required"}'; END IF;
 SELECT * INTO load FROM production.material_load_review WHERE qualification_id=p_qualification AND artifact_id=j.artifact_id
   AND source_index=pl.source_index ORDER BY revision DESC LIMIT 1;
 IF load.review_id IS NULL OR load.valid_until<=clock_timestamp()
   OR NOT EXISTS(SELECT 1 FROM production.inventory_authority WHERE verified AND authority_id=load.authority_id AND generation=load.authority_generation)
    THEN RETURN '{"outcome":"held","reason_code":"mapping_required"}'; END IF;
 SELECT * INTO g FROM production.printer_guard WHERE printer_id=p_printer;
 IF NOT FOUND OR g.maintenance_locked OR g.unsettled_claim IS NOT NULL OR g.generation<>q.registration_generation
   OR g.ready_report IS NULL OR g.ready_report NOT BETWEEN clock_timestamp()-interval '15 seconds' AND clock_timestamp()
   OR g.ready_snapshot IS NULL OR g.ready_snapshot<>load.snapshot OR g.ready_snapshot->>'configuration'<>q.configuration_digest
   OR g.ready_enrollment IS DISTINCT FROM (SELECT generation FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=p_printer)
   THEN RETURN '{"outcome":"held","reason_code":"printer_ineligible"}'; END IF;
 SELECT cg.* INTO circuit FROM production.circuit_guard cg JOIN production.circuit_binding b USING(circuit_id,revision)
   WHERE b.printer_id=p_printer AND b.active;
 IF NOT FOUND OR NOT production.static_circuit(p_printer,circuit.circuit_id,circuit.revision)
    THEN RETURN '{"outcome":"held","reason_code":"circuit_ineligible"}'; END IF;
 RETURN jsonb_build_object('outcome','ok','review',load.review_id,'channels',load.channels,'authority',load.authority_id,
  'generation',load.authority_generation,'circuit',circuit.circuit_id,'circuit_revision',circuit.revision,
  'epoch',(SELECT admission_epoch FROM production.control WHERE singleton));
END $$;

CREATE OR REPLACE FUNCTION api.production_enqueue_command(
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
  IF p_action IN ('stage', 'start', 'resume') AND production.artifact_blob_held(a.artifact_id) THEN
    RETURN '{"outcome":"held","reason_code":"missing_blob"}';
  END IF;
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

INSERT INTO production.lifecycle_edge(machine, from_state, to_state, guard) VALUES
  ('attempt', 'allocated', 'uncertain', 'observation_uncertain AND claim_retained'),
  ('attempt', 'staged', 'uncertain', 'observation_uncertain AND claim_retained')
ON CONFLICT (machine, from_state, to_state) DO NOTHING;

CREATE OR REPLACE FUNCTION production.edge_source_valid(p_machine text,p_id uuid,p_from text,p_to text,p_revision bigint,
  p_actor text,p_facts text[],p_evidence jsonb) RETURNS boolean LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE pl production.plate%ROWTYPE; j production.job%ROWTYPE; a production.attempt%ROWTYPE;
  c production.command_intent%ROWTYPE; obs production.run_observation%ROWTYPE; qa production.run_inspection%ROWTYPE;
  current_state text; current_revision bigint; global_hold boolean; restore_path boolean; reviewer boolean; manager boolean;
  start_cmd production.command_intent%ROWTYPE; outbox production.command_outbox%ROWTYPE;
BEGIN
  IF p_actor IS NULL OR p_evidence IS NULL THEN RETURN false; END IF;
  SELECT recovery_hold INTO global_hold FROM production.control WHERE singleton;
  IF p_machine='command' THEN
    SELECT * INTO c FROM production.command_intent WHERE command_id=p_id;
    SELECT * INTO a FROM production.attempt WHERE attempt_id=c.attempt_id;
    current_state:=c.state;current_revision:=c.revision;
  ELSIF p_machine='attempt' THEN
    SELECT * INTO a FROM production.attempt WHERE attempt_id=p_id;
    current_state:=production.attempt_phase(a.state,a.no_start_proven);current_revision:=a.revision;
  ELSIF p_machine<>'plate' THEN RETURN false; END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id=CASE WHEN p_machine='plate' THEN p_id ELSE a.plate_id END;
  IF NOT FOUND THEN RETURN false; END IF;
  SELECT * INTO j FROM production.job WHERE job_id=pl.job_id;
  IF p_machine='plate' THEN current_state:=pl.state;current_revision:=pl.revision; END IF;
  IF current_state IS DISTINCT FROM p_from OR p_revision IS DISTINCT FROM current_revision+1 THEN RETURN false; END IF;
  restore_path:=global_hold AND j.recovery_held AND p_evidence->>'reason'='guarded_restore'
    AND NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND admission_open);
  IF p_actor='guarded_restore' THEN
    IF NOT coalesce(restore_path,false) THEN RETURN false; END IF;
    IF p_machine='attempt' THEN RETURN p_to='uncertain' AND (
      EXISTS(SELECT 1 FROM production.execution_claim WHERE attempt_id=a.attempt_id AND state<>'released')
      OR EXISTS(SELECT 1 FROM production.material_reservation WHERE attempt_id=a.attempt_id AND state IN ('held','uncertain'))
      OR EXISTS(SELECT 1 FROM production.work_guard WHERE printer_id=a.printer_id)
      OR EXISTS(SELECT 1 FROM production.command_intent WHERE attempt_id=a.attempt_id AND state NOT IN ('confirmed','rejected','cancelled'))); END IF;
    IF p_machine='command' THEN
      SELECT * INTO outbox FROM production.command_outbox WHERE command_id=c.command_id;
      RETURN (p_to='cancelled' AND outbox.command_id IS NOT NULL AND outbox.send_admitted_at IS NULL AND outbox.acknowledged_at IS NULL)
        OR (p_to='uncertain' AND p_from IN ('send_admitted','acknowledged'));
    END IF;
    RETURN false;
  END IF;
  manager:=coalesce(ctx.production_job_actor('production.jobs.manage',pl.owner_id)=p_actor,false);
  reviewer:=coalesce(ctx.production_job_actor('production.submissions.reconcile',pl.owner_id)=p_actor,false)
    AND j.recovery_held AND p_evidence ? 'recovery_resolution';
  IF 'no_recovery_hold'=ANY(p_facts) AND (global_hold OR j.recovery_held) THEN RETURN false; END IF;
  IF 'preflight_valid'=ANY(p_facts) AND NOT production.job_preflight(j.job_id) THEN RETURN false; END IF;
  IF p_machine='plate' THEN
    IF p_from='draft' THEN
      RETURN coalesce(ctx.production_submit_actor()=p_actor AND p_actor=pl.owner_id AND EXISTS(
        SELECT 1 FROM production.idempotency_receipt x WHERE x.job_id=j.job_id AND to_jsonb(x.context_id)=p_evidence),false);
    ELSIF p_from='validating' THEN
      IF p_to='held' THEN RETURN reviewer OR NOT production.job_preflight(j.job_id); END IF;
      IF p_to='awaiting_approval' THEN RETURN production.job_preflight(j.job_id); END IF;
    ELSIF p_to='queued' AND p_from='awaiting_approval' THEN
      RETURN coalesce(ctx.production_job_actor('production.jobs.approve',pl.owner_id)=p_actor AND p_actor<>pl.owner_id
        AND EXISTS(SELECT 1 FROM production.job_review r WHERE r.job_id=j.job_id AND r.action='approve' AND r.actor=p_actor
          AND r.revision=j.revision+1 AND r.digest=j.request_digest AND r.expires_at>clock_timestamp()),false);
    ELSIF p_to IN ('validating','held','cancelled') AND p_from IN ('held','awaiting_approval','queued','assigned','rework_required') THEN
      RETURN production.job_effects_settled(j.job_id) AND (reviewer OR (manager AND EXISTS(
        SELECT 1 FROM production.job_review r WHERE r.job_id=j.job_id AND r.revision=j.revision+1 AND r.actor=p_actor
          AND r.digest=j.request_digest AND r.action IN ('hold','release','validate','cancel'))));
    ELSIF p_from='quality_review' THEN
      SELECT * INTO qa FROM production.run_inspection WHERE to_jsonb(inspection_id)=p_evidence AND plate_id=p_id AND revision=p_revision;
      RETURN FOUND AND coalesce(ctx.production_job_actor('production.quality.record',pl.owner_id)=qa.actor AND qa.actor=p_actor
        AND ((p_to='accepted')=(qa.accepted=pl.expected_quantity)),false);
    END IF;
  END IF;
  IF manager AND p_evidence->>'action' IN ('hold','cancel') AND EXISTS(SELECT 1 FROM production.job_review r
    WHERE r.job_id=j.job_id AND r.actor=p_actor AND r.revision=j.revision+1 AND r.action=p_evidence->>'action') THEN
    IF p_machine='attempt' AND p_from='allocated' AND p_to='not_started' THEN
      RETURN NOT EXISTS(SELECT 1 FROM production.command_intent ci LEFT JOIN production.command_outbox o USING(command_id)
        WHERE ci.attempt_id=a.attempt_id AND (ci.state<>'cancelled' OR o.command_id IS NULL
          OR o.send_admitted_at IS NOT NULL OR o.acknowledged_at IS NOT NULL));
    ELSIF p_machine='command' AND p_from IN ('pending','claimed') AND p_to='cancelled' THEN
      RETURN EXISTS(SELECT 1 FROM production.command_outbox WHERE command_id=c.command_id
        AND send_admitted_at IS NULL AND acknowledged_at IS NULL);
    END IF;
  END IF;
  IF ctx.task()='production_run_observe' AND p_actor='production_run_observe' AND p_evidence ? 'observation' THEN
    SELECT * INTO obs FROM production.run_observation WHERE observation_id=(p_evidence->>'observation')::uuid
      AND plate_id=pl.plate_id AND artifact_digest=p_evidence->>'artifact_digest';
    IF NOT FOUND THEN RETURN false; END IF;
    IF p_machine='attempt' THEN RETURN a.attempt_id=obs.attempt_id AND obs.observed_state=p_to; END IF;
    IF p_machine='command' THEN RETURN c.attempt_id=obs.attempt_id AND (
      (c.action='start' AND c.operation_key=obs.operation_id
        AND (p_to='rejected' AND obs.observed_state='not_started' OR p_to='confirmed'
          AND obs.observed_state IN ('running','paused','completed','failed','cancelled')))
      OR (p_to='confirmed' AND (
        (c.action='resume' AND obs.observed_state='running')
        OR (c.action='pause' AND obs.observed_state='paused')
        OR (c.action='cancel' AND obs.observed_state IN ('cancelled','failed','not_started'))
      ) AND (c.operation_key=obs.operation_id OR EXISTS(
        SELECT 1 FROM production.command_intent sc
        WHERE sc.attempt_id=obs.attempt_id AND sc.action='start' AND sc.operation_key=obs.operation_id
          AND sc.claim_id=c.claim_id AND sc.claim_generation=c.claim_generation
      )))
    ); END IF;
    RETURN p_from='executing' AND (p_to='quality_review' AND obs.observed_state='completed'
      OR p_to='rework_required' AND obs.observed_state IN ('failed','cancelled','not_started'));
  END IF;
  RETURN false;
END $$;

CREATE OR REPLACE FUNCTION production.fence_managed_recovery() RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE a record; cmd record; facts text[]; target text; from_phase text; evidence jsonb:=jsonb_build_object('reason','guarded_restore');
BEGIN
  IF NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND recovery_hold AND NOT admission_open FOR UPDATE) THEN
    RAISE EXCEPTION 'recovery fence required' USING ERRCODE='23514'; END IF;
  UPDATE production.job SET recovery_held=true WHERE request_payload IS NOT NULL;
  FOR cmd IN SELECT i.*,o.command_id AS delivery,o.send_admitted_at,o.acknowledged_at FROM production.command_intent i
    JOIN production.attempt a0 USING(attempt_id) JOIN production.plate p ON p.plate_id=a0.plate_id JOIN production.job j ON j.job_id=p.job_id
    LEFT JOIN production.command_outbox o ON o.command_id=i.command_id WHERE j.request_payload IS NOT NULL
      AND i.state IN ('pending','claimed','send_admitted','acknowledged') ORDER BY i.command_id FOR UPDATE OF i LOOP
    IF cmd.state IN ('pending','claimed') AND cmd.delivery IS NOT NULL AND cmd.send_admitted_at IS NULL AND cmd.acknowledged_at IS NULL THEN
      target:='cancelled';facts:=ARRAY['intent_withdrawal_authorized','no_prior_send_admission'];
    ELSIF cmd.state IN ('send_admitted','acknowledged') THEN target:='uncertain';
      facts:=ARRAY[CASE WHEN cmd.state='acknowledged' THEN 'command_response_or_effect_uncertain' ELSE 'command_response_uncertain' END,'no_retry'];
    ELSE CONTINUE; END IF;
    PERFORM production.record_edge('command',cmd.command_id,cmd.state,target,cmd.revision+1,'guarded_restore',facts,evidence);
    UPDATE production.command_intent SET state=target,revision=revision+1 WHERE command_id=cmd.command_id;
  END LOOP;
  FOR a IN SELECT a0.* FROM production.attempt a0 JOIN production.plate p USING(plate_id) JOIN production.job j USING(job_id)
    WHERE j.request_payload IS NOT NULL AND NOT a0.no_start_proven AND (
      (a0.state IN ('staging','starting','running','paused')
        AND EXISTS(SELECT 1 FROM production.execution_claim c WHERE c.attempt_id=a0.attempt_id AND c.state<>'released'))
      OR (a0.state IN ('not_started','staged')
        AND (EXISTS(SELECT 1 FROM production.execution_claim c WHERE c.attempt_id=a0.attempt_id AND c.state<>'released')
          OR EXISTS(SELECT 1 FROM production.material_reservation m WHERE m.attempt_id=a0.attempt_id AND m.state IN ('held','uncertain'))
          OR EXISTS(SELECT 1 FROM production.work_guard w WHERE w.printer_id=a0.printer_id)
          OR EXISTS(SELECT 1 FROM production.command_intent ci WHERE ci.attempt_id=a0.attempt_id AND ci.state NOT IN ('confirmed','rejected','cancelled'))))
    )
    ORDER BY a0.attempt_id FOR UPDATE OF a0 LOOP
    from_phase:=production.attempt_phase(a.state,a.no_start_proven);
    facts:=ARRAY[CASE WHEN from_phase='staging' THEN 'stage_outcome_ambiguous' ELSE 'observation_uncertain' END,'claim_retained'];
    PERFORM production.record_edge('attempt',a.attempt_id,from_phase,'uncertain',a.revision+1,'guarded_restore',facts,evidence);
    UPDATE production.attempt SET previous_known_state=from_phase,state='uncertain',revision=revision+1 WHERE attempt_id=a.attempt_id;
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION api.production_observe_attempt(p_id uuid,p_attempt uuid,p_printer text,p_generation bigint,p_run text,
  p_state text,p_digest text,p_plate uuid,p_operation uuid,p_seen timestamptz,p_proof text,p_epoch uuid,p_enrollment bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE a production.attempt%ROWTYPE; pl production.plate%ROWTYPE; claim production.execution_claim%ROWTYPE;
  cmd production.command_intent%ROWTYPE; ctrl_cmd production.command_intent%ROWTYPE; ob production.run_observation%ROWTYPE; sent timestamptz; old_phase text;
  facts text[]; evidence jsonb; terminal boolean; stored text; currently_held boolean;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_run_observe' THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  IF p_id IS NULL OR p_operation IS NULL OR p_plate IS NULL OR p_generation IS NULL OR p_printer IS NULL OR p_run IS NULL
    OR p_digest IS NULL OR p_seen IS NULL OR p_seen>clock_timestamp() OR length(btrim(p_run)) NOT BETWEEN 1 AND 160
    OR p_state IS NULL OR p_state NOT IN ('running','paused','completed','failed','cancelled','uncertain','not_started')
    OR p_proof IS NULL OR p_proof NOT IN ('correlated_run','reconciled_run','confirmed_no_start','reconciled_no_start','ambiguous')
    THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  SELECT recovery_hold INTO currently_held FROM production.control WHERE singleton AND event_epoch=p_epoch FOR UPDATE;
  IF NOT FOUND OR NOT EXISTS(SELECT 1 FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=p_printer
    AND generation=p_enrollment AND changed_at<=p_seen) THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  SELECT * INTO ob FROM production.run_observation WHERE observation_id=p_id;
  IF FOUND THEN
    IF (ob.attempt_id,ob.printer_id,ob.generation,ob.run_identity,ob.observed_state,ob.identity_proof,ob.operation_id,ob.occurred_at,ob.artifact_digest,ob.plate_id,ob.event_epoch,ob.enrollment)
      IS NOT DISTINCT FROM (p_attempt,p_printer,p_generation,p_run,p_state,p_proof,p_operation,p_seen,p_digest,p_plate,p_epoch,p_enrollment)
      THEN RETURN jsonb_build_object('outcome','existing','observation_id',p_id); END IF;
    RETURN jsonb_build_object('outcome','conflict');
  END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id=p_plate FOR UPDATE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id=p_attempt AND plate_id=pl.plate_id AND printer_id=p_printer FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  SELECT * INTO claim FROM production.execution_claim WHERE attempt_id=p_attempt AND printer_id=p_printer AND state IN ('active','uncertain') FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  SELECT * INTO cmd FROM production.command_intent WHERE operation_key=p_operation AND attempt_id=p_attempt
    AND action IN ('start','pause','resume','cancel')
    AND claim_id=claim.claim_id AND claim_generation=claim.generation AND state IN ('send_admitted','acknowledged','confirmed','uncertain') FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  SELECT send_admitted_at INTO sent FROM production.command_outbox WHERE command_id=cmd.command_id FOR UPDATE;
  IF sent IS NULL OR p_seen<sent OR EXISTS(SELECT 1 FROM production.run_observation WHERE attempt_id=p_attempt AND occurred_at>p_seen)
    OR (a.run_identity IS NOT NULL AND a.run_identity<>p_run)
    OR NOT EXISTS(SELECT 1 FROM production.artifact WHERE artifact_id=a.artifact_id AND digest=p_digest)
    OR NOT EXISTS(SELECT 1 FROM production.profile_qualification q JOIN production.printer_profile p ON p.printer_id=q.printer_id
      WHERE q.qualification_id=a.qualification_id AND q.registration_generation=p_generation AND p.registry_generation=p_generation
        AND p.owner_id=a.owner_id AND coalesce(p.project_id,'')=a.project_key)
    THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  old_phase:=production.attempt_phase(a.state,a.no_start_proven);
  terminal:=p_state IN ('completed','failed','cancelled','not_started');
  IF p_state='not_started' AND (a.run_identity IS NOT NULL OR a.previous_known_state IN ('running','paused')) THEN
    RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF old_phase='uncertain' THEN
    IF p_state='not_started' AND p_proof='reconciled_no_start' THEN facts:=ARRAY['reconciliation_no_start_effect_proven'];
    ELSIF p_state<>'not_started' AND p_proof='reconciled_run' THEN
      facts:=ARRAY['reconciliation_'||p_state||'_evidence','exact_run_identity','terminal_identity_proven'];
    ELSE RETURN jsonb_build_object('outcome','conflict'); END IF;
  ELSIF p_state='uncertain' AND p_proof='ambiguous' THEN facts:=ARRAY['observation_uncertain','claim_retained'];
  ELSIF p_state='not_started' AND p_proof='confirmed_no_start' THEN facts:=ARRAY['no_start_effect_proven'];
  ELSIF p_state NOT IN ('uncertain','not_started') AND p_proof='correlated_run' THEN
    facts:=ARRAY['correlated_run_'||p_state,'terminal_identity_proven'];
  ELSE RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF NOT EXISTS(SELECT 1 FROM production.lifecycle_edge WHERE machine='attempt' AND from_state=old_phase AND to_state=p_state)
    THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  evidence:=jsonb_build_object('observation',p_id,'operation',p_operation,'artifact_digest',p_digest,'plate_id',p_plate);
  INSERT INTO production.run_observation(observation_id,attempt_id,printer_id,generation,run_identity,observed_state,identity_proof,operation_id,occurred_at,artifact_digest,plate_id,event_epoch,enrollment)
    VALUES(p_id,p_attempt,p_printer,p_generation,p_run,p_state,p_proof,p_operation,p_seen,p_digest,p_plate,p_epoch,p_enrollment);
  PERFORM production.record_edge('attempt',p_attempt,old_phase,p_state,a.revision+1,'production_run_observe',facts,evidence);
  stored:=CASE WHEN p_state='not_started' THEN 'cancelled' ELSE p_state END;
  UPDATE production.attempt SET state=stored,no_start_proven=(p_state='not_started'),revision=revision+1,
    run_identity=CASE WHEN p_state='uncertain' THEN run_identity ELSE p_run END,
    previous_known_state=CASE WHEN p_state='uncertain' THEN old_phase ELSE previous_known_state END WHERE attempt_id=p_attempt;
  IF p_state='uncertain' THEN UPDATE production.execution_claim SET state='uncertain' WHERE claim_id=claim.claim_id;
  ELSIF terminal THEN
    UPDATE production.execution_claim SET state='released' WHERE claim_id=claim.claim_id;
    UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE plate_id=p_plate AND invalidated_at IS NULL;
    IF pl.state='executing' THEN
      PERFORM production.move_plate(p_plate,CASE WHEN p_state='completed' THEN 'quality_review' ELSE 'rework_required' END,
        'production_run_observe',CASE WHEN p_state='completed' THEN ARRAY['attempt_completed_evidence','qa_inspection_pending']
        ELSE ARRAY['attempt_failed_cancelled_or_not_started_evidence','demand_still_open'] END,evidence);
    END IF;
  END IF;
  IF cmd.state IN ('send_admitted','acknowledged','uncertain') AND p_state<>'uncertain' THEN
    IF cmd.action='start' THEN
      stored:=CASE WHEN p_state='not_started' THEN 'rejected' ELSE 'confirmed' END;
    ELSIF (cmd.action='resume' AND p_state='running')
       OR (cmd.action='pause' AND p_state='paused')
       OR (cmd.action='cancel' AND p_state IN ('cancelled','failed','not_started')) THEN
      stored:='confirmed';
    ELSE
      stored:=NULL;
    END IF;
    IF stored IS NOT NULL THEN
      facts:=ARRAY[CASE WHEN cmd.state='uncertain' THEN 'reconciliation_command_' ELSE 'command_' END||
        CASE WHEN stored='confirmed' THEN 'effect_proven' ELSE 'no_effect_proven' END,'exact_operation_identity'];
      PERFORM production.record_edge('command',cmd.command_id,cmd.state,stored,cmd.revision+1,'production_run_observe',facts,evidence);
      UPDATE production.command_intent SET state=stored,revision=revision+1 WHERE command_id=cmd.command_id;
      UPDATE production.command_outbox SET lease_owner=NULL,lease_until=NULL WHERE command_id=cmd.command_id;
    END IF;
  END IF;
  IF p_state<>'uncertain' THEN
    FOR ctrl_cmd IN
      SELECT * FROM production.command_intent
      WHERE attempt_id=p_attempt AND command_id<>cmd.command_id
        AND claim_id=claim.claim_id AND claim_generation=claim.generation
        AND state IN ('send_admitted','acknowledged','uncertain')
        AND ((action='resume' AND p_state='running')
          OR (action='pause' AND p_state='paused')
          OR (action='cancel' AND p_state IN ('cancelled','failed','not_started')))
      ORDER BY created_at,command_id FOR UPDATE
    LOOP
      facts:=ARRAY[CASE WHEN ctrl_cmd.state='uncertain' THEN 'reconciliation_command_' ELSE 'command_' END||
        'effect_proven','exact_operation_identity'];
      PERFORM production.record_edge('command',ctrl_cmd.command_id,ctrl_cmd.state,'confirmed',ctrl_cmd.revision+1,'production_run_observe',facts,evidence);
      UPDATE production.command_intent SET state='confirmed',revision=revision+1 WHERE command_id=ctrl_cmd.command_id;
      UPDATE production.command_outbox SET lease_owner=NULL,lease_until=NULL WHERE command_id=ctrl_cmd.command_id;
    END LOOP;
  END IF;
  UPDATE production.job SET revision=revision+1 WHERE job_id=pl.job_id;
  INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload)
    VALUES('attempt.state_changed',a.owner_id,nullif(a.project_key,''),a.printer_id,p_seen,'run_observation',p_id::text,
      jsonb_build_object('attempt_id',p_attempt,'state',p_state));
  RETURN jsonb_build_object('outcome','ok','state',p_state,'revision',a.revision+1);
END $$;

CREATE OR REPLACE FUNCTION api.production_record_command_outcome(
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
  IF ci.state = 'confirmed' AND p_outcome = 'confirmed' AND co.lease_generation = p_expected_gen THEN
    RETURN jsonb_build_object('outcome', 'ok', 'command_id', p_command, 'state', 'confirmed', 'revision', ci.revision);
  END IF;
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

GRANT SELECT ON production.artifact_blob_hold, production.job_review TO sw_ctx;
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE FUNCTION ctx.production_artifact_blob_status(p_artifact uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT h.reason
  FROM production.artifact a
  LEFT JOIN production.artifact_blob_hold h
    ON h.digest = a.digest AND h.resolved_at IS NULL
  WHERE a.artifact_id = p_artifact
    AND ctx.kind() = 'user'
    AND ctx.has('production.jobs.view', 1::smallint)
    AND ctx.production_visible(a.owner_id)
    AND ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), NULL)
$$;

CREATE FUNCTION ctx.production_jobs_queue(p_status text, p_offset integer, p_limit integer) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_offset integer := greatest(coalesce(p_offset, 0), 0);
  v_limit integer := greatest(1, least(coalesce(p_limit, 50), 200));
  v_total integer;
  v_jobs jsonb;
BEGIN
  IF ctx.kind() IS DISTINCT FROM 'user' OR NOT ctx.has('production.jobs.view', 1::smallint) THEN
    RETURN NULL;
  END IF;
  IF p_status IS NOT NULL AND p_status NOT IN (
    'all', 'awaiting_approval', 'held', 'queued', 'assigned', 'executing',
    'quality_review', 'rework_required', 'uncertain', 'recovery_held', 'accepted', 'cancelled'
  ) THEN
    RETURN NULL;
  END IF;

  SELECT count(*)::integer INTO v_total
  FROM production.job j
  JOIN production.artifact a ON a.artifact_id = j.artifact_id
  WHERE ctx.production_visible(j.owner_id)
    AND ctx.production_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
    AND (
      p_status IS NULL OR p_status = 'all'
      OR (p_status = 'recovery_held' AND j.recovery_held)
      OR (p_status = 'uncertain' AND EXISTS (
        SELECT 1 FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        WHERE p.job_id = j.job_id
          AND (att.state = 'uncertain' OR EXISTS (
            SELECT 1 FROM production.command_intent ci
            WHERE ci.attempt_id = att.attempt_id AND ci.state = 'uncertain'
          ))
      ))
      OR (p_status = 'held' AND (
        EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'held')
        OR production.artifact_blob_held(j.artifact_id)
      ))
      OR (p_status IN ('awaiting_approval', 'queued', 'assigned', 'executing', 'quality_review', 'rework_required', 'accepted', 'cancelled')
          AND EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = p_status))
    );

  SELECT coalesce(jsonb_agg(row_obj), '[]'::jsonb) INTO v_jobs
  FROM (
    SELECT jsonb_build_object(
      'id', j.job_id,
      'job_id', j.job_id,
      'artifact_id', j.artifact_id,
      'artifact_digest_suffix', right(a.digest, 12),
      'created_at', j.created_at,
      'destination', j.destination,
      'revision', j.revision,
      'recovery_held', j.recovery_held,
      'recovery_disposition', j.recovery_disposition,
      'counts', coalesce(
        (SELECT jsonb_object_agg(s.state, s.cnt)
         FROM (
           SELECT p.state, count(*)::integer AS cnt
           FROM production.plate p
           WHERE p.job_id = j.job_id
           GROUP BY p.state
         ) s),
        '{}'::jsonb
      ),
      'hold_reason', coalesce(
        (SELECT CASE WHEN jr.action = 'hold' THEN nullif(jr.reason, '') ELSE NULL END
         FROM production.job_review jr
         WHERE jr.job_id = j.job_id
         ORDER BY jr.revision DESC
         LIMIT 1),
        (SELECT h.reason FROM production.artifact_blob_hold h WHERE h.digest = a.digest AND h.resolved_at IS NULL),
        CASE WHEN j.recovery_held THEN 'recovery_hold' END,
        CASE WHEN EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'held') THEN 'preflight_hold' END
      ),
      'requested_quantity', coalesce((SELECT sum(p.expected_quantity)::integer FROM production.plate p WHERE p.job_id = j.job_id), 0),
      'accepted_quantity', coalesce((SELECT sum(p.expected_quantity)::integer FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'accepted'), 0),
      'unresolved_attempts_count', coalesce((
        SELECT count(*)::integer
        FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        WHERE p.job_id = j.job_id AND att.state NOT IN ('completed', 'failed', 'cancelled')
      ), 0),
      'uncertain_count', coalesce((
        SELECT count(*)::integer
        FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        WHERE p.job_id = j.job_id
          AND (att.state = 'uncertain' OR EXISTS (
            SELECT 1 FROM production.command_intent ci
            WHERE ci.attempt_id = att.attempt_id AND ci.state = 'uncertain'
          ))
      ), 0),
      'latest_command', (
        SELECT jsonb_build_object(
          'command_id', ci.command_id,
          'attempt_id', ci.attempt_id,
          'plate_id', att.plate_id,
          'printer_id', att.printer_id,
          'action', ci.action,
          'state', ci.state,
          'revision', ci.revision,
          'created_at', ci.created_at
        )
        FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        JOIN production.command_intent ci ON ci.attempt_id = att.attempt_id
        WHERE p.job_id = j.job_id
        ORDER BY ci.created_at DESC, ci.command_id DESC
        LIMIT 1
      )
    ) AS row_obj
    FROM production.job j
    JOIN production.artifact a ON a.artifact_id = j.artifact_id
    WHERE ctx.production_visible(j.owner_id)
      AND ctx.production_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
      AND (
        p_status IS NULL OR p_status = 'all'
        OR (p_status = 'recovery_held' AND j.recovery_held)
        OR (p_status = 'uncertain' AND EXISTS (
          SELECT 1 FROM production.plate p
          JOIN production.attempt att ON att.plate_id = p.plate_id
          WHERE p.job_id = j.job_id
            AND (att.state = 'uncertain' OR EXISTS (
              SELECT 1 FROM production.command_intent ci
              WHERE ci.attempt_id = att.attempt_id AND ci.state = 'uncertain'
            ))
        ))
        OR (p_status = 'held' AND (
          EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'held')
          OR production.artifact_blob_held(j.artifact_id)
        ))
        OR (p_status IN ('awaiting_approval', 'queued', 'assigned', 'executing', 'quality_review', 'rework_required', 'accepted', 'cancelled')
            AND EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = p_status))
      )
    ORDER BY j.created_at DESC, j.job_id DESC
    OFFSET v_offset LIMIT v_limit
  ) rows;

  RETURN jsonb_build_object(
    'jobs', v_jobs,
    'count', jsonb_array_length(v_jobs),
    'total', v_total,
    'more', (v_offset + jsonb_array_length(v_jobs)) < v_total
  );
END $$;

CREATE FUNCTION ctx.production_job_commands(p_job uuid) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF p_job IS NULL OR ctx.kind() IS DISTINCT FROM 'user' OR NOT ctx.has('production.jobs.view', 1::smallint) THEN
    RETURN NULL;
  END IF;
  IF NOT EXISTS (
    SELECT 1
    FROM production.job j
    WHERE j.job_id = p_job
      AND ctx.production_visible(j.owner_id)
      AND ctx.production_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
      AND ctx.production_scope_related('job', p_job)
  ) THEN
    RETURN NULL;
  END IF;

  RETURN coalesce((
    SELECT jsonb_agg(
      jsonb_build_object(
        'command_id', ci.command_id,
        'attempt_id', ci.attempt_id,
        'plate_id', a.plate_id,
        'printer_id', a.printer_id,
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
      ORDER BY ci.created_at DESC, ci.command_id DESC
    )
    FROM production.plate pl
    JOIN production.attempt a ON a.plate_id = pl.plate_id
    JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
    JOIN production.command_intent ci ON ci.attempt_id = a.attempt_id
    JOIN production.command_outbox co ON co.command_id = ci.command_id
    JOIN production.execution_claim ec ON ec.claim_id = ci.claim_id
    WHERE pl.job_id = p_job
      AND ctx.production_visible(ci.owner_id)
      AND ctx.production_scope_match(ci.owner_id, nullif(ci.project_key, ''), pr.pool_id)
      AND ctx.production_scope_related('attempt', ci.attempt_id)
  ), '[]'::jsonb);
END $$;

CREATE FUNCTION ctx.production_drain_summary() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() IS DISTINCT FROM 'user'
      OR NOT (ctx.has('production.jobs.view', 1::smallint) OR ctx.has('production.fleet.view', 1::smallint))
    THEN NULL
    ELSE (
      SELECT jsonb_build_object(
        'admission_open', c.admission_open,
        'recovery_hold', c.recovery_hold,
        'pending_commands', coalesce((
          SELECT count(*)::integer
          FROM production.command_intent ci
          JOIN production.attempt a ON a.attempt_id = ci.attempt_id
          JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
          WHERE ci.state IN ('pending', 'claimed')
            AND ctx.production_visible(ci.owner_id)
            AND ctx.production_scope_match(ci.owner_id, nullif(ci.project_key, ''), pr.pool_id)
            AND ctx.production_scope_related('attempt', ci.attempt_id)
        ), 0),
        'admitted_commands', coalesce((
          SELECT count(*)::integer
          FROM production.command_intent ci
          JOIN production.attempt a ON a.attempt_id = ci.attempt_id
          JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
          WHERE ci.state IN ('send_admitted', 'acknowledged')
            AND ctx.production_visible(ci.owner_id)
            AND ctx.production_scope_match(ci.owner_id, nullif(ci.project_key, ''), pr.pool_id)
            AND ctx.production_scope_related('attempt', ci.attempt_id)
        ), 0),
        'uncertain_commands', coalesce((
          SELECT count(*)::integer
          FROM production.command_intent ci
          JOIN production.attempt a ON a.attempt_id = ci.attempt_id
          JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
          WHERE ci.state = 'uncertain'
            AND ctx.production_visible(ci.owner_id)
            AND ctx.production_scope_match(ci.owner_id, nullif(ci.project_key, ''), pr.pool_id)
            AND ctx.production_scope_related('attempt', ci.attempt_id)
        ), 0),
        'active_attempts', coalesce((
          SELECT count(*)::integer
          FROM production.attempt a
          JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
          WHERE a.state IN ('not_started', 'staging', 'staged', 'starting', 'running', 'paused')
            AND ctx.production_visible(a.owner_id)
            AND ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id)
            AND ctx.production_scope_related('attempt', a.attempt_id)
        ), 0),
        'uncertain_attempts', coalesce((
          SELECT count(*)::integer
          FROM production.attempt a
          JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
          WHERE a.state = 'uncertain'
            AND ctx.production_visible(a.owner_id)
            AND ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id)
            AND ctx.production_scope_related('attempt', a.attempt_id)
        ), 0)
      )
      FROM production.control c
      WHERE c.singleton
    )
  END
$$;

CREATE FUNCTION ctx.production_job_hold_reason(p_job uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT (
    SELECT CASE WHEN jr.action = 'hold' THEN jr.reason ELSE NULL END
    FROM production.job_review jr
    WHERE jr.job_id = j.job_id
    ORDER BY jr.revision DESC
    LIMIT 1
  )
  FROM production.job j
  WHERE j.job_id = p_job
    AND ctx.kind() = 'user'
    AND ctx.has('production.jobs.view', 1::smallint)
    AND ctx.production_visible(j.owner_id)
    AND ctx.production_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
$$;

REVOKE ALL ON FUNCTION
  ctx.production_artifact_blob_status(uuid),
  ctx.production_job_hold_reason(uuid),
  ctx.production_jobs_queue(text, integer, integer),
  ctx.production_job_commands(uuid),
  ctx.production_drain_summary()
FROM PUBLIC;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
