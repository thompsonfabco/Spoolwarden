-- kind: expand
ALTER TABLE production.job ADD COLUMN request_payload jsonb, ADD COLUMN request_digest text,
  ADD COLUMN reference_id uuid, ADD COLUMN destination text,
  ADD COLUMN revision bigint NOT NULL DEFAULT 1, ADD COLUMN recovery_held boolean NOT NULL DEFAULT false,
  ADD COLUMN recovery_disposition text CHECK(recovery_disposition IN ('retained_original','already_fulfilled','unresolved','explicit_new_order'));
ALTER TABLE production.plate ADD COLUMN source_index integer, ADD COLUMN expected_quantity integer NOT NULL DEFAULT 1 CHECK(expected_quantity>0);
ALTER TABLE production.attempt ADD COLUMN no_start_proven boolean NOT NULL DEFAULT false,
  ADD COLUMN run_identity text, ADD COLUMN previous_known_state text;
CREATE TABLE production.lifecycle_edge (
  machine text NOT NULL,from_state text NOT NULL,to_state text NOT NULL,guard text NOT NULL,
  PRIMARY KEY(machine,from_state,to_state)
);
-- Exact transition identities and predicates from the revision-eight transition catalogue.
INSERT INTO production.lifecycle_edge(machine,from_state,to_state,guard) VALUES
  ('plate','draft','validating','admission_valid AND current_actor_authorized'),
  ('plate','validating','held','preflight_blocker_recorded OR recovery_hold_required'),
  ('plate','validating','awaiting_approval','preflight_valid AND approval_required AND NOT approval_current'),
  ('plate','validating','queued','preflight_valid AND approval_current_or_not_required AND no_recovery_hold'),
  ('plate','held','validating','current_actor_authorized AND blocker_correction_recorded AND no_recovery_hold'),
  ('plate','held','cancelled','demand_cancel_authorized AND no_unresolved_attempt'),
  ('plate','awaiting_approval','queued','approval_current AND preflight_valid AND no_recovery_hold'),
  ('plate','awaiting_approval','held','approval_or_preflight_invalidated AND no_effect_admitted'),
  ('plate','awaiting_approval','cancelled','demand_cancel_authorized AND no_unresolved_attempt'),
  ('plate','queued','assigned','current_actor_authorized AND preflight_valid AND claim_and_commitments_valid AND no_recovery_hold'),
  ('plate','queued','held','hard_blocker_recorded AND no_effect_admitted'),
  ('plate','queued','cancelled','demand_cancel_authorized AND no_unresolved_attempt'),
  ('plate','assigned','queued','current_actor_authorized AND safe_prestart_release AND commitments_released_or_reviewed'),
  ('plate','assigned','held','hard_blocker_recorded AND safe_prestart_release AND commitments_released_or_reviewed'),
  ('plate','assigned','cancelled','demand_cancel_authorized AND safe_prestart_release AND commitments_released_or_reviewed'),
  ('plate','assigned','executing','send_admission_committed_for_current_start AND coupled_attempt_starting'),
  ('plate','executing','quality_review','attempt_completed_evidence AND qa_inspection_pending'),
  ('plate','executing','rework_required','attempt_failed_cancelled_or_not_started_evidence AND demand_still_open'),
  ('plate','executing','cancelled','terminal_attempt_evidence AND demand_cancel_authorized'),
  ('plate','quality_review','accepted','qa_record_committed AND accepted_quantity_satisfies_plate'),
  ('plate','quality_review','rework_required','qa_record_committed AND rejected_or_missing_quantity_requires_rework'),
  ('plate','rework_required','validating','rework_authorized AND prior_attempt_terminal AND commitments_resolved AND no_recovery_hold'),
  ('plate','rework_required','cancelled','demand_cancel_authorized AND no_unresolved_attempt'),
  ('attempt','allocated','staging','current_stage_authority AND claim_and_commitments_valid AND no_recovery_hold'),
  ('attempt','allocated','not_started','prestart_withdrawal_authorized AND no_start_admission_proven'),
  ('attempt','staging','staged','stage_verified AND no_start_admission_proven'),
  ('attempt','staging','uncertain','stage_outcome_ambiguous AND claim_retained'),
  ('attempt','staging','not_started','prestart_withdrawal_authorized AND no_start_effect_proven AND remote_stage_reconciled'),
  ('attempt','staged','starting','send_admission_committed_for_current_start AND readiness_consumed_atomically'),
  ('attempt','staged','not_started','prestart_withdrawal_authorized AND no_start_admission_proven AND remote_stage_reconciled'),
  ('attempt','starting','running','correlated_run_running'),
  ('attempt','starting','paused','correlated_run_paused'),
  ('attempt','starting','uncertain','observation_uncertain AND claim_retained'),
  ('attempt','starting','completed','correlated_run_completed AND terminal_identity_proven'),
  ('attempt','starting','failed','correlated_run_failed AND terminal_identity_proven'),
  ('attempt','starting','cancelled','correlated_run_cancelled AND terminal_identity_proven'),
  ('attempt','starting','not_started','no_start_effect_proven'),
  ('attempt','running','paused','correlated_run_paused'),
  ('attempt','running','completed','correlated_run_completed AND terminal_identity_proven'),
  ('attempt','running','failed','correlated_run_failed AND terminal_identity_proven'),
  ('attempt','running','cancelled','correlated_run_cancelled AND terminal_identity_proven'),
  ('attempt','running','uncertain','observation_uncertain AND claim_retained'),
  ('attempt','paused','running','correlated_run_running'),
  ('attempt','paused','failed','correlated_run_failed AND terminal_identity_proven'),
  ('attempt','paused','cancelled','correlated_run_cancelled AND terminal_identity_proven'),
  ('attempt','paused','completed','correlated_run_completed AND terminal_identity_proven'),
  ('attempt','paused','uncertain','observation_uncertain AND claim_retained'),
  ('attempt','uncertain','running','reconciliation_running_evidence AND exact_run_identity'),
  ('attempt','uncertain','paused','reconciliation_paused_evidence AND exact_run_identity'),
  ('attempt','uncertain','completed','reconciliation_completed_evidence AND terminal_identity_proven'),
  ('attempt','uncertain','failed','reconciliation_failed_evidence AND terminal_identity_proven'),
  ('attempt','uncertain','cancelled','reconciliation_cancelled_evidence AND terminal_identity_proven'),
  ('attempt','uncertain','not_started','reconciliation_no_start_effect_proven'),
  ('command','pending','claimed','eligible_intent AND lease_generation_claimed_atomically AND no_prior_send_admission'),
  ('command','pending','cancelled','intent_withdrawal_authorized AND no_prior_send_admission'),
  ('command','claimed','pending','lease_expired_or_released AND no_prior_send_admission AND generation_compare_and_set'),
  ('command','claimed','send_admitted','current_action_authority AND all_action_specific_gates AND durable_positive_audit AND canonical_locks AND generation_current'),
  ('command','claimed','rejected','current_gate_rejection_recorded AND no_prior_send_admission'),
  ('command','claimed','cancelled','intent_withdrawal_authorized AND no_prior_send_admission'),
  ('command','send_admitted','acknowledged','qualified_correlated_ack_receipt'),
  ('command','send_admitted','uncertain','command_response_uncertain AND no_retry'),
  ('command','send_admitted','confirmed','command_effect_proven AND exact_operation_identity'),
  ('command','send_admitted','rejected','command_no_effect_proven AND exact_operation_identity'),
  ('command','acknowledged','confirmed','command_effect_proven AND exact_operation_identity'),
  ('command','acknowledged','uncertain','command_response_or_effect_uncertain AND no_retry'),
  ('command','acknowledged','rejected','command_no_effect_proven AND exact_operation_identity'),
  ('command','uncertain','confirmed','reconciliation_command_effect_proven AND exact_operation_identity'),
  ('command','uncertain','rejected','reconciliation_command_no_effect_proven AND exact_operation_identity');
CREATE TABLE production.lifecycle_fact (
  fact_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),machine text NOT NULL,subject_id uuid NOT NULL,
  from_state text NOT NULL,to_state text NOT NULL,revision bigint NOT NULL,actor text NOT NULL,
  evidence jsonb NOT NULL,recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY(machine,from_state,to_state) REFERENCES production.lifecycle_edge(machine,from_state,to_state),
  UNIQUE(machine,subject_id,revision)
);
CREATE TABLE production.job_review (
  review_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),job_id uuid NOT NULL REFERENCES production.job(job_id),
  action text NOT NULL,actor text NOT NULL,reason text NOT NULL,digest text NOT NULL,revision bigint NOT NULL,
  evidence jsonb NOT NULL,recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),expires_at timestamptz,
  UNIQUE(job_id,revision)
);
-- Original receipt identities survive archival independently of private payload retention.
CREATE TABLE production.submission_archive (
  receipt_id uuid PRIMARY KEY,owner_id text NOT NULL,project_key text NOT NULL,submission_key uuid NOT NULL,
  context_id uuid NOT NULL,origin_epoch uuid NOT NULL,request_digest text NOT NULL,job_id uuid NOT NULL,
  original_outcome text NOT NULL,recovery_state text NOT NULL,recorded_at timestamptz NOT NULL,retain_until timestamptz NOT NULL,
  CHECK(retain_until>=recorded_at+interval '13 months'),UNIQUE(owner_id,project_key,submission_key)
);
CREATE TABLE production.submission_question (
  question_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),owner_id text NOT NULL,project_key text NOT NULL,
  submission_key uuid,created_at timestamptz NOT NULL DEFAULT clock_timestamp(), UNIQUE(owner_id,project_key,submission_key)
);
CREATE UNIQUE INDEX production_question_overflow ON production.submission_question(owner_id) WHERE submission_key IS NULL;
CREATE TABLE production.submission_review (
  review_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),context_id uuid REFERENCES production.admission_context(context_id), question_id uuid REFERENCES production.submission_question(question_id),
  CHECK(num_nonnulls(context_id,question_id)=1),actor text NOT NULL,resolution text NOT NULL CHECK(resolution IN ('retained_original','already_fulfilled','unresolved','explicit_new_order')),
  evidence text NOT NULL CHECK(length(btrim(evidence)) BETWEEN 1 AND 1000),recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE production.run_inspection (
  inspection_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),attempt_id uuid NOT NULL REFERENCES production.attempt(attempt_id),
  plate_id uuid NOT NULL REFERENCES production.plate(plate_id),revision bigint NOT NULL,actor text NOT NULL,
  accepted integer NOT NULL CHECK(accepted>=0),rejected integer NOT NULL CHECK(rejected>=0),
  reason text NOT NULL CHECK(length(btrim(reason)) BETWEEN 1 AND 1000),recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  correction_of uuid UNIQUE REFERENCES production.run_inspection(inspection_id),
  UNIQUE(attempt_id,revision)
);
CREATE TABLE production.run_observation (
  observation_id uuid PRIMARY KEY,attempt_id uuid NOT NULL REFERENCES production.attempt(attempt_id),
  printer_id text NOT NULL,generation bigint NOT NULL,run_identity text NOT NULL,observed_state text NOT NULL,
  identity_proof text NOT NULL,operation_id uuid,artifact_digest text NOT NULL,plate_id uuid NOT NULL,
  event_epoch uuid NOT NULL,enrollment bigint NOT NULL,occurred_at timestamptz NOT NULL,recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER lifecycle_fact_immutable BEFORE UPDATE OR DELETE ON production.lifecycle_fact FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER job_review_immutable BEFORE UPDATE OR DELETE ON production.job_review FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER submission_review_immutable BEFORE UPDATE OR DELETE ON production.submission_review FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER run_inspection_immutable BEFORE UPDATE OR DELETE ON production.run_inspection FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER run_observation_immutable BEFORE UPDATE OR DELETE ON production.run_observation FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER lifecycle_edge_immutable BEFORE UPDATE OR DELETE ON production.lifecycle_edge FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE FUNCTION production.edge_matches(p_machine text,p_from text,p_to text,p_facts text[]) RETURNS boolean
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE rule text; alternative text; atom text; satisfied boolean; accepted boolean:=false;
BEGIN
  SELECT guard INTO rule FROM production.lifecycle_edge WHERE (machine,from_state,to_state)=(p_machine,p_from,p_to);
  IF rule IS NOT NULL AND p_facts IS NOT NULL AND array_position(p_facts,NULL) IS NULL THEN
    FOREACH alternative IN ARRAY string_to_array(rule,' OR ') LOOP
      satisfied:=true;
      FOREACH atom IN ARRAY string_to_array(alternative,' AND ') LOOP
        IF left(atom,4)='NOT ' THEN satisfied:=satisfied AND NOT substring(atom FROM 5)=ANY(p_facts);
        ELSE satisfied:=satisfied AND atom=ANY(p_facts); END IF;
      END LOOP;
      accepted:=accepted OR satisfied;
    END LOOP;
  END IF;
  RETURN accepted;
END $$;
REVOKE ALL ON FUNCTION production.edge_matches(text,text,text,text[]) FROM PUBLIC;
CREATE FUNCTION production.record_edge(p_machine text,p_id uuid,p_from text,p_to text,p_revision bigint,
  p_actor text,p_facts text[],p_evidence jsonb) RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF NOT production.edge_matches(p_machine,p_from,p_to,p_facts) OR NOT production.edge_source_valid(
    p_machine,p_id,p_from,p_to,p_revision,p_actor,p_facts,p_evidence)
    THEN RAISE EXCEPTION 'lifecycle evidence required' USING ERRCODE='23514'; END IF;
  INSERT INTO production.lifecycle_fact(machine,subject_id,from_state,to_state,revision,actor,evidence)
    VALUES(p_machine,p_id,p_from,p_to,p_revision,p_actor,jsonb_build_object('facts',p_facts,'source',p_evidence));
END $$;
REVOKE ALL ON FUNCTION production.record_edge(text,uuid,text,text,bigint,text,text[],jsonb) FROM PUBLIC;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_job_actor(p_action text,p_owner text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.user_id() WHERE ctx.kind()='user' AND (p_owner IS NULL OR ctx.production_visible(p_owner))
    AND p_action IN ('production.jobs.view','production.jobs.manage','production.jobs.approve',
                     'production.submissions.reconcile','production.quality.record')
    AND ctx.has(p_action,(CASE WHEN p_action='production.jobs.view' THEN 1 ELSE 2 END)::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_job_actor(text,text) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION production.move_plate(p_id uuid,p_to text,p_actor text,p_facts text[],p_evidence jsonb)
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE p production.plate%ROWTYPE;
BEGIN
  SELECT * INTO STRICT p FROM production.plate WHERE plate_id=p_id FOR UPDATE;
  PERFORM production.record_edge('plate',p_id,p.state,p_to,p.revision+1,p_actor,p_facts,p_evidence);
  UPDATE production.plate SET state=p_to,revision=revision+1 WHERE plate_id=p_id;
  INSERT INTO production.private_event(kind,owner_id,project_id,occurred_at,source,source_key,payload)
    VALUES('plate.state_changed',p.owner_id,nullif(p.project_key,''),clock_timestamp(),'job_plate',
      p_id::text||'/'||(p.revision+1)::text,jsonb_build_object('plate_id',p_id,'state',p_to));
END $$;
REVOKE ALL ON FUNCTION production.move_plate(uuid,text,text,text[],jsonb) FROM PUBLIC;

CREATE FUNCTION production.job_fingerprint(p_payload jsonb,p_project text,p_destination text)
RETURNS text LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT encode(sha256(convert_to(jsonb_build_array('production-job-v2',p_project,p_destination,p_payload)::text,'UTF8')),'hex')
$$;
REVOKE ALL ON FUNCTION production.job_fingerprint(jsonb,text,text) FROM PUBLIC;

CREATE FUNCTION api.production_new_job_context(p_epoch uuid,p_project text,p_destination text,p_key uuid,p_payload jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE context_key uuid; prior production.admission_context%ROWTYPE; digest text; actor text:=ctx.production_submit_actor();
BEGIN
  IF p_epoch IS NULL OR p_key IS NULL THEN RETURN jsonb_build_object('outcome','submission_reconciliation_required'); END IF;
  IF actor IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  digest:=production.job_fingerprint(p_payload,p_project,p_destination);
  SELECT * INTO prior FROM production.admission_context WHERE owner_id=actor AND project_key=p_project AND operation='submit'
    AND submission_key=p_key ORDER BY issued_at LIMIT 1;
  IF FOUND THEN
    IF prior.request_digest<>digest THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
    IF prior.origin_epoch=p_epoch AND prior.expires_at>clock_timestamp() AND ctx.production_admission_actor(p_epoch)=actor
      AND prior.target_generation=ctx.production_destination_generation(p_project,p_destination) THEN
      RETURN jsonb_build_object('outcome','ok','admission_context_id',prior.context_id,'admission_epoch',prior.origin_epoch,'idempotency_key',p_key);
    END IF;
    RETURN jsonb_build_object('outcome','submission_reconciliation_required','reconciliation_id',prior.context_id);
  END IF;
  context_key:=api.production_issue_context(p_epoch,p_project,p_destination,p_key,
    production.job_fingerprint(p_payload,p_project,p_destination));
  IF context_key IS NULL THEN RETURN jsonb_build_object('outcome','submission_reconciliation_required'); END IF;
  RETURN jsonb_build_object('outcome','ok','admission_context_id',context_key,'admission_epoch',p_epoch,'idempotency_key',p_key);
END $$;
REVOKE ALL ON FUNCTION api.production_new_job_context(uuid,text,text,uuid,jsonb) FROM PUBLIC;

CREATE FUNCTION production.submission_question_id(p_actor text,p_project text,p_key uuid) RETURNS uuid
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE result uuid;
BEGIN
  SELECT question_id INTO result FROM production.submission_question WHERE owner_id=p_actor AND project_key=p_project AND submission_key=p_key;
  IF FOUND THEN RETURN result; END IF;
  IF (SELECT count(*) FROM production.submission_question WHERE owner_id=p_actor AND submission_key IS NOT NULL)>=64 THEN
    SELECT question_id INTO result FROM production.submission_question WHERE owner_id=p_actor AND submission_key IS NULL;
    IF FOUND THEN RETURN result; END IF;
    p_project:='';p_key:=NULL;
  END IF;
  INSERT INTO production.submission_question(owner_id,project_key,submission_key) VALUES(p_actor,p_project,p_key) RETURNING question_id INTO result;
  RETURN result;
END $$;
REVOKE ALL ON FUNCTION production.submission_question_id(text,text,uuid) FROM PUBLIC;
CREATE FUNCTION api.production_submit_job(p_context uuid,p_live uuid,p_claimed uuid,p_project text,p_destination text,
  p_key uuid,p_payload jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text:=ctx.production_submit_actor(); finger text; status record; ref production.artifact_reference%ROWTYPE;
  j uuid; rid uuid; unit jsonb; n integer:=0; i integer; ident uuid; captured timestamptz; target text; aid uuid; archive production.submission_archive%ROWTYPE;
BEGIN
  IF actor IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  finger:=production.job_fingerprint(p_payload,p_project,p_destination);
  SELECT * INTO archive FROM production.submission_archive WHERE owner_id=actor AND project_key=p_project AND submission_key=p_key;
  IF FOUND THEN
    IF archive.request_digest<>finger THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
    RETURN jsonb_build_object('outcome','existing','receipt_id',archive.receipt_id,'job_id',archive.job_id,
      'recovery_state',archive.recovery_state);
  END IF;
  SELECT * INTO status FROM ctx.production_submission_status(p_context,
    CASE WHEN p_live=p_claimed THEN p_live END,p_project,p_destination,p_key,finger);
  IF status.outcome='existing' THEN RETURN jsonb_build_object('outcome','existing','receipt_id',status.receipt,
    'job_id',status.job,'recovery_state',status.recovery_state); END IF;
  IF status.outcome='conflict' THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF status.outcome IS DISTINCT FROM 'eligible' OR NOT EXISTS(SELECT 1 FROM production.admission_context
    WHERE context_id=p_context AND expires_at>clock_timestamp()) THEN
    RETURN jsonb_strip_nulls(jsonb_build_object('outcome','submission_reconciliation_required','reconciliation_id',
      coalesce((SELECT context_id FROM production.admission_context WHERE context_id=p_context AND owner_id=actor AND project_key=p_project),
        production.submission_question_id(actor,p_project,p_key))));
  END IF;
  IF p_payload->>'schema_version' IS DISTINCT FROM '2' OR jsonb_typeof(p_payload->'plates') IS DISTINCT FROM 'array'
    OR jsonb_array_length(p_payload->'plates') NOT BETWEEN 1 AND 100 OR pg_column_size(p_payload)>131072
    THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  aid:=(p_payload->>'artifact_id')::uuid;
  SELECT * INTO ref FROM production.artifact_reference WHERE artifact_id=aid AND owner_id=actor AND project_key=p_project
    AND parser_manifest IS NOT NULL ORDER BY reference_id LIMIT 1;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  FOR unit IN SELECT value FROM jsonb_array_elements(p_payload->'plates') LOOP
    IF jsonb_typeof(unit->'copies') IS DISTINCT FROM 'number' OR (unit->>'copies') !~ '^[1-9][0-9]{0,2}$'
      OR jsonb_typeof(unit->'plate_index') IS DISTINCT FROM 'number' OR (unit->>'plate_index') !~ '^[1-9][0-9]{0,3}$'
      OR (unit ? 'expected_quantity' AND (unit->>'expected_quantity') !~ '^[1-9][0-9]{0,3}$')
      THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
    n:=n+(unit->>'copies')::int;
  END LOOP;
  IF n>100 THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  captured:=clock_timestamp();
  INSERT INTO production.job(artifact_id,owner_id,project_key,request_payload,request_digest,reference_id,destination)
    VALUES(aid,actor,p_project,p_payload,finger,ref.reference_id,p_destination) RETURNING job_id INTO j;
  INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,origin_epoch,context_id,
    request_digest,job_id,original_outcome,recorded_at,retain_until) VALUES(actor,p_project,'submit',p_key,p_live,
    p_context,finger,j,'held',captured,captured+interval '13 months') RETURNING receipt_id INTO rid;
  n:=0;
  -- Even inert artifacts require an independent reviewer. Executable/unqualified artifacts remain held.
  target:=CASE WHEN production.job_preflight(j) THEN 'awaiting_approval' ELSE 'held' END;
  FOR unit IN SELECT value FROM jsonb_array_elements(p_payload->'plates') LOOP
    FOR i IN 1..(unit->>'copies')::int LOOP
      INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,source_index,expected_quantity)
        VALUES(j,aid,actor,p_project,n,(unit->>'plate_index')::int,coalesce((unit->>'expected_quantity')::int,1))
        RETURNING plate_id INTO ident;
      n:=n+1;
      PERFORM production.move_plate(ident,'validating',actor,ARRAY['admission_valid','current_actor_authorized'],to_jsonb(p_context));
      PERFORM production.move_plate(ident,target,actor,CASE WHEN target='held' THEN ARRAY['preflight_blocker_recorded']
        ELSE ARRAY['preflight_valid','approval_required'] END,to_jsonb(ref.reference_id));
    END LOOP;
  END LOOP;
  INSERT INTO production.private_event(kind,owner_id,project_id,occurred_at,source,source_key,payload)
    VALUES('job.held',actor,nullif(p_project,''),captured,'job_admission',rid::text,jsonb_build_object('job_id',j,'state',target));
  RETURN jsonb_build_object('outcome','created','job_id',j,'revision',1,'receipt_id',rid,'approval_required',true,
    'counts',jsonb_build_object(target,n),'state',target,'recovery_state','held');
END $$;
REVOKE ALL ON FUNCTION api.production_submit_job(uuid,uuid,uuid,text,text,uuid,jsonb) FROM PUBLIC;

CREATE FUNCTION production.job_preflight(p_job uuid) RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS(SELECT 1 FROM production.job j JOIN production.artifact_reference r ON r.reference_id=j.reference_id
    JOIN production.idempotency_receipt x ON x.job_id=j.job_id JOIN production.admission_context c ON c.context_id=x.context_id
    WHERE j.job_id=p_job AND NOT j.recovery_held AND j.recovery_disposition IS DISTINCT FROM 'already_fulfilled' AND (r.owner_id,r.project_key,r.artifact_id)=(j.owner_id,j.project_key,j.artifact_id)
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
REVOKE ALL ON FUNCTION production.job_preflight(uuid) FROM PUBLIC;

CREATE FUNCTION api.production_change_job(p_id uuid,p_action text,p_revision bigint,p_reason text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE j production.job%ROWTYPE; p production.plate%ROWTYPE; actor text; valid boolean; target text; facts text[];
  evidence jsonb; grant_name text; next_rev bigint; states jsonb;
BEGIN
  IF p_action NOT IN ('hold','release','validate','approve','cancel') OR p_reason IS NULL OR length(p_reason)>1000
    THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  grant_name:=CASE WHEN p_action='approve' THEN 'production.jobs.approve' ELSE 'production.jobs.manage' END;
  IF ctx.production_job_actor(grant_name,NULL) IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO j FROM production.job WHERE job_id=p_id AND request_payload IS NOT NULL FOR UPDATE;
  IF NOT FOUND OR ctx.production_job_actor(grant_name,j.owner_id) IS NULL THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  actor:=ctx.production_job_actor(grant_name,j.owner_id);
  IF j.request_digest IS NULL OR j.destination IS NULL OR j.request_digest IS DISTINCT FROM
    production.job_fingerprint(j.request_payload,j.project_key,j.destination)
    THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF p_revision IS DISTINCT FROM j.revision OR j.recovery_held OR j.recovery_disposition='already_fulfilled' OR (SELECT recovery_hold FROM production.control WHERE singleton)
    THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF p_action='approve' AND actor=j.owner_id THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  IF p_action IN ('hold','release','cancel') AND length(btrim(p_reason))=0 THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  valid:=production.job_preflight(j.job_id);
  IF p_action='approve' AND NOT valid THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  -- Apply atomically to all outstanding siblings. Settled work retains its own terminal history.
  IF NOT EXISTS(SELECT 1 FROM production.plate WHERE job_id=p_id AND state NOT IN ('accepted','cancelled'))
    OR EXISTS(SELECT 1 FROM production.plate WHERE job_id=p_id AND state NOT IN ('accepted','cancelled') AND NOT (CASE p_action
    WHEN 'approve' THEN state='awaiting_approval' WHEN 'hold' THEN state IN ('awaiting_approval','queued','assigned')
    WHEN 'release' THEN state='held' WHEN 'cancel' THEN state IN ('held','awaiting_approval','queued','assigned','rework_required')
    ELSE state IN ('held','awaiting_approval','rework_required') END))
    OR (p_action='validate' AND length(btrim(p_reason))=0 AND EXISTS(
      SELECT 1 FROM production.plate WHERE job_id=p_id AND state='rework_required'))
    OR (p_action='validate' AND NOT production.job_effects_settled(p_id))
    OR EXISTS(SELECT 1 FROM production.attempt a JOIN production.plate pp USING(plate_id)
      WHERE pp.job_id=p_id AND a.state NOT IN ('completed','failed','cancelled')
        AND NOT (p_action IN ('hold','cancel') AND a.state='not_started')) THEN
    RETURN jsonb_build_object('outcome','conflict'); END IF;
  next_rev:=j.revision+1;
  evidence:=jsonb_build_object('request_digest',j.request_digest,'reference_id',j.reference_id,'action',p_action,'reason',p_reason);
  INSERT INTO production.job_review(job_id,action,actor,reason,digest,revision,evidence,expires_at)
    VALUES(p_id,p_action,actor,p_reason,j.request_digest,next_rev,evidence,
      CASE WHEN p_action='approve' THEN clock_timestamp()+interval '24 hours' END);
  IF p_action IN ('hold','cancel') AND NOT production.withdraw_allocated(p_id,actor,next_rev,evidence)
    THEN RAISE EXCEPTION 'withdrawal unresolved' USING ERRCODE='P0409'; END IF;
  FOR p IN SELECT * FROM production.plate WHERE job_id=p_id AND state NOT IN ('accepted','cancelled') ORDER BY plate_id FOR UPDATE LOOP
    IF p_action='cancel' THEN target:='cancelled';
      facts:=CASE WHEN p.state='assigned' THEN ARRAY['demand_cancel_authorized','safe_prestart_release','commitments_released_or_reviewed']
        ELSE ARRAY['demand_cancel_authorized','no_unresolved_attempt'] END;
    ELSIF p.state='rework_required' THEN
      IF length(btrim(p_reason))=0 OR NOT EXISTS(SELECT 1 FROM production.attempt WHERE plate_id=p.plate_id
        AND state IN ('completed','failed','cancelled')) THEN RAISE EXCEPTION 'explicit reviewed rework required' USING ERRCODE='23514'; END IF;
      PERFORM production.move_plate(p.plate_id,'validating',actor,ARRAY['rework_authorized','prior_attempt_terminal',
        'commitments_resolved','no_recovery_hold'],evidence);
      target:=CASE WHEN valid THEN 'awaiting_approval' ELSE 'held' END;
      facts:=CASE WHEN valid THEN ARRAY['preflight_valid','approval_required'] ELSE ARRAY['preflight_blocker_recorded'] END;
    ELSIF p_action='approve' THEN target:='queued'; facts:=ARRAY['approval_current','preflight_valid','no_recovery_hold'];
    ELSIF p_action='hold' OR (p.state='awaiting_approval' AND NOT valid) THEN target:='held';
      facts:=CASE WHEN p.state='assigned' THEN ARRAY['hard_blocker_recorded','safe_prestart_release','commitments_released_or_reviewed']
        WHEN p.state='queued' THEN ARRAY['hard_blocker_recorded','no_effect_admitted']
        ELSE ARRAY['approval_or_preflight_invalidated','no_effect_admitted'] END;
    ELSIF p.state='held' THEN
      PERFORM production.move_plate(p.plate_id,'validating',actor,
        ARRAY['current_actor_authorized','blocker_correction_recorded','no_recovery_hold'],evidence);
      target:=CASE WHEN valid THEN 'awaiting_approval' ELSE 'held' END;
      facts:=CASE WHEN valid THEN ARRAY['preflight_valid','approval_required'] ELSE ARRAY['preflight_blocker_recorded'] END;
    ELSE CONTINUE; END IF;
    PERFORM production.move_plate(p.plate_id,target,actor,facts,evidence);
  END LOOP;
  UPDATE production.job SET revision=next_rev WHERE job_id=p_id;
  SELECT jsonb_object_agg(state,n) INTO states FROM (SELECT state,count(*) n FROM production.plate WHERE job_id=p_id GROUP BY state) counts;
  RETURN jsonb_build_object('outcome','ok','job_id',p_id,'revision',next_rev,'counts',states,'approval_required',true);
EXCEPTION WHEN SQLSTATE 'P0409' THEN RETURN jsonb_build_object('outcome','conflict');
END $$;
REVOKE ALL ON FUNCTION api.production_change_job(uuid,text,bigint,text) FROM PUBLIC;

CREATE FUNCTION api.production_review_submission(p_id uuid,p_resolution text,p_evidence text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE c production.admission_context%ROWTYPE; actor text; review uuid; question production.submission_question%ROWTYPE; j production.job%ROWTYPE; p production.plate%ROWTYPE; facts text[];
BEGIN
  IF ctx.production_job_actor('production.submissions.reconcile',NULL) IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO c FROM production.admission_context WHERE context_id=p_id OR context_id=(
    SELECT context_id FROM production.idempotency_receipt WHERE receipt_id=p_id UNION ALL
    SELECT context_id FROM production.submission_archive WHERE receipt_id=p_id LIMIT 1) LIMIT 1;
  IF NOT FOUND THEN
    SELECT * INTO question FROM production.submission_question WHERE question_id=p_id;
    IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  END IF;
  actor:=ctx.production_job_actor('production.submissions.reconcile',coalesce(c.owner_id,question.owner_id));
  IF actor IS NULL THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  IF p_resolution NOT IN ('retained_original','already_fulfilled','unresolved','explicit_new_order') OR p_evidence IS NULL
    OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 1000 THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  SELECT * INTO j FROM production.job WHERE job_id IN (SELECT job_id FROM production.idempotency_receipt WHERE context_id=c.context_id
    UNION SELECT job_id FROM production.submission_archive WHERE context_id=c.context_id) FOR UPDATE;
  IF NOT j.recovery_held AND j.recovery_disposition IN ('retained_original','already_fulfilled')
    AND p_resolution<>j.recovery_disposition THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF j.recovery_held AND p_resolution IN ('retained_original','already_fulfilled') THEN
    IF EXISTS(SELECT 1 FROM production.plate WHERE job_id=j.job_id AND state='executing')
      OR NOT production.job_effects_settled(j.job_id) THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
    FOR p IN SELECT * FROM production.plate WHERE job_id=j.job_id AND state IN ('queued','assigned','awaiting_approval','validating')
      ORDER BY plate_id FOR UPDATE LOOP
      facts:=CASE p.state WHEN 'queued' THEN ARRAY['hard_blocker_recorded','no_effect_admitted']
        WHEN 'assigned' THEN ARRAY['hard_blocker_recorded','safe_prestart_release','commitments_released_or_reviewed']
        WHEN 'awaiting_approval' THEN ARRAY['approval_or_preflight_invalidated','no_effect_admitted']
        ELSE ARRAY['recovery_hold_required'] END;
      PERFORM production.move_plate(p.plate_id,'held',actor,facts,jsonb_build_object('recovery_resolution',p_resolution,'context_id',c.context_id));
    END LOOP;
    UPDATE production.job SET recovery_held=false,recovery_disposition=p_resolution,revision=revision+1 WHERE job_id=j.job_id RETURNING * INTO j;
  ELSIF j.recovery_held THEN
    UPDATE production.job SET recovery_disposition=p_resolution,revision=revision+1 WHERE job_id=j.job_id RETURNING * INTO j;
  END IF;
  INSERT INTO production.submission_review(context_id,question_id,actor,resolution,evidence) VALUES(c.context_id,question.question_id,actor,p_resolution,p_evidence)
    RETURNING review_id INTO review;
  RETURN jsonb_build_object('outcome','ok','review_id',review,'resolution',p_resolution,'recovery_held',j.recovery_held,'recovery_disposition',j.recovery_disposition);
END $$;
REVOKE ALL ON FUNCTION api.production_review_submission(uuid,text,text) FROM PUBLIC;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_reconciliation(p_key uuid,p_project text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN ctx.production_job_actor('production.jobs.view',NULL) IS NULL THEN jsonb_build_object('outcome','denied')
    ELSE jsonb_build_object('outcome','ok','items',coalesce(jsonb_agg(item),'[]'::jsonb)) END
    FROM (SELECT * FROM (SELECT jsonb_build_object('reconciliation_id',coalesce(x.receipt_id,ar.receipt_id,c.context_id),'idempotency_key',c.submission_key,
      'job_id',coalesce(x.job_id,ar.job_id),'recovery_state',coalesce(t.recovery_state,ar.recovery_state,x.original_outcome,'submission_reconciliation_required'),
      'latest_resolution',(SELECT r.resolution FROM production.submission_review r WHERE r.context_id=c.context_id
        ORDER BY r.recorded_at DESC,r.review_id DESC LIMIT 1)) item
      FROM production.admission_context c LEFT JOIN production.idempotency_receipt x ON x.context_id=c.context_id
      LEFT JOIN production.receipt_tombstone t ON t.receipt_id=x.receipt_id LEFT JOIN production.submission_archive ar ON ar.context_id=c.context_id
      WHERE ctx.production_job_actor('production.jobs.view',c.owner_id) IS NOT NULL AND c.project_key=p_project
        AND (p_key IS NULL OR c.submission_key=p_key) ORDER BY c.issued_at DESC,c.context_id LIMIT 100) owned_contexts
      UNION ALL SELECT jsonb_build_object('reconciliation_id',q.question_id,'idempotency_key',q.submission_key,
        'recovery_state','submission_reconciliation_required','latest_resolution',(SELECT resolution FROM production.submission_review
          WHERE question_id=q.question_id ORDER BY recorded_at DESC,review_id DESC LIMIT 1)) FROM production.submission_question q
        WHERE ctx.production_job_actor('production.jobs.view',q.owner_id) IS NOT NULL AND q.project_key=p_project
          AND (p_key IS NULL OR q.submission_key=p_key) LIMIT 100) scoped
$$;
REVOKE ALL ON FUNCTION ctx.production_reconciliation(uuid,text) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION api.production_inspect_attempt(p_id uuid,p_revision bigint,p_accepted integer,p_rejected integer,p_reason text,p_correction uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE a production.attempt%ROWTYPE; p production.plate%ROWTYPE; actor text; inspection uuid; target text;
BEGIN
  IF ctx.production_job_actor('production.quality.record',NULL) IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id=p_id;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  actor:=ctx.production_job_actor('production.quality.record',a.owner_id);
  IF actor IS NULL THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  SELECT * INTO p FROM production.plate WHERE plate_id=a.plate_id FOR UPDATE;
  IF a.state<>'completed' OR p_revision IS DISTINCT FROM p.revision OR (p_correction IS NULL AND p.state<>'quality_review')
    OR (p_correction IS NOT NULL AND NOT EXISTS(SELECT 1 FROM production.run_inspection prev WHERE prev.inspection_id=p_correction
      AND prev.plate_id=p.plate_id AND prev.attempt_id=p_id AND NOT EXISTS(SELECT 1 FROM production.run_inspection newer
      WHERE newer.correction_of=prev.inspection_id)))
    THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF p_accepted IS NULL OR p_rejected IS NULL OR p_accepted<0 OR p_rejected<0 OR p_accepted::bigint+p_rejected>p.expected_quantity
    OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 1000 THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  INSERT INTO production.run_inspection(attempt_id,plate_id,revision,actor,accepted,rejected,reason,correction_of)
    VALUES(p_id,p.plate_id,p.revision+1,actor,p_accepted,p_rejected,p_reason,p_correction) RETURNING inspection_id INTO inspection;
  target:=CASE WHEN p_accepted=p.expected_quantity THEN 'accepted' ELSE 'rework_required' END;
  IF p_correction IS NULL THEN
    PERFORM production.move_plate(p.plate_id,target,actor,ARRAY['qa_record_committed',
    CASE WHEN target='accepted' THEN 'accepted_quantity_satisfies_plate' ELSE 'rejected_or_missing_quantity_requires_rework' END],
    to_jsonb(inspection));
  ELSE
    -- Corrections update effective quantities, not the physical attempt or the immutable original QA decision.
    UPDATE production.plate SET revision=revision+1 WHERE plate_id=p.plate_id;
    target:=p.state;
  END IF;
  UPDATE production.job SET revision=revision+1 WHERE job_id=p.job_id;
  INSERT INTO production.private_event(kind,owner_id,project_id,occurred_at,source,source_key,payload)
    VALUES('quality.recorded',a.owner_id,nullif(a.project_key,''),clock_timestamp(),'manual_inspection',inspection::text,
      jsonb_build_object('attempt_id',p_id,'plate_id',p.plate_id,'accepted',p_accepted,'rejected',p_rejected));
  RETURN jsonb_build_object('outcome','ok','inspection_id',inspection,'state',target,'revision',p.revision+1,'correction_of',p_correction);
END $$;
REVOKE ALL ON FUNCTION api.production_inspect_attempt(uuid,bigint,integer,integer,text,uuid) FROM PUBLIC;

ALTER TABLE production.command_intent ADD COLUMN revision bigint NOT NULL DEFAULT 1;
CREATE FUNCTION production.attempt_phase(p_state text,p_no_start boolean) RETURNS text LANGUAGE sql IMMUTABLE
SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN p_state='not_started' THEN 'allocated' WHEN p_no_start THEN 'not_started' ELSE p_state END
$$;
REVOKE ALL ON FUNCTION production.attempt_phase(text,boolean) FROM PUBLIC;
CREATE FUNCTION production.protect_lifecycle() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE managed boolean; ident uuid; old_phase text:=OLD.state; new_phase text:=NEW.state; machine_name text:=TG_TABLE_NAME;
BEGIN
  IF machine_name='attempt' THEN
    ident:=OLD.attempt_id;
    old_phase:=production.attempt_phase(OLD.state,OLD.no_start_proven);
    new_phase:=production.attempt_phase(NEW.state,NEW.no_start_proven);
    IF old_phase IN ('completed','failed','cancelled','not_started') AND NEW IS DISTINCT FROM OLD THEN
      RAISE EXCEPTION 'terminal attempt evidence is immutable' USING ERRCODE='23514'; END IF;
    SELECT j.request_payload IS NOT NULL INTO managed FROM production.plate p JOIN production.job j USING(job_id) WHERE p.plate_id=OLD.plate_id;
  ELSIF machine_name='plate' THEN
    ident:=OLD.plate_id; SELECT request_payload IS NOT NULL INTO managed FROM production.job WHERE job_id=OLD.job_id;
  ELSE
    machine_name:='command';ident:=OLD.command_id;
    SELECT j.request_payload IS NOT NULL INTO managed FROM production.attempt a JOIN production.plate p USING(plate_id)
      JOIN production.job j USING(job_id) WHERE a.attempt_id=OLD.attempt_id;
  END IF;
  IF NOT managed OR old_phase=new_phase THEN RETURN NEW; END IF;
  IF NOT EXISTS(SELECT 1 FROM production.lifecycle_fact WHERE machine=machine_name AND subject_id=ident
    AND revision=NEW.revision AND from_state=old_phase AND to_state=new_phase) OR NEW.revision<>OLD.revision+1 THEN
    RAISE EXCEPTION 'guarded lifecycle transition required' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.protect_lifecycle() FROM PUBLIC;
CREATE TRIGGER attempt_state_guard BEFORE UPDATE ON production.attempt FOR EACH ROW EXECUTE FUNCTION production.protect_lifecycle();
CREATE TRIGGER plate_state_guard BEFORE UPDATE OF state ON production.plate FOR EACH ROW EXECUTE FUNCTION production.protect_lifecycle();
CREATE TRIGGER command_state_guard BEFORE UPDATE OF state ON production.command_intent FOR EACH ROW EXECUTE FUNCTION production.protect_lifecycle();

CREATE FUNCTION production.check_attempt_allocation() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE j production.job%ROWTYPE; p production.plate%ROWTYPE;
BEGIN
  SELECT * INTO p FROM production.plate WHERE plate_id=NEW.plate_id;
  SELECT * INTO j FROM production.job WHERE job_id=p.job_id;
  IF j.request_payload IS NULL THEN RETURN NEW; END IF;
  IF NEW.state<>'not_started' OR NEW.no_start_proven OR p.state<>'assigned' OR NOT production.job_preflight(j.job_id)
    OR NOT EXISTS(SELECT 1 FROM production.job_review WHERE job_id=j.job_id AND action='approve'
      AND digest=j.request_digest AND expires_at>clock_timestamp() AND actor<>j.owner_id AND NOT EXISTS(
        SELECT 1 FROM production.job_review revoked WHERE revoked.job_id=j.job_id AND revoked.action IN ('hold','release')
        AND revoked.revision>production.job_review.revision))
    OR EXISTS(SELECT 1 FROM production.attempt prev JOIN production.material_reservation m USING(attempt_id)
      WHERE prev.plate_id=p.plate_id AND m.state IN ('held','uncertain'))
    OR EXISTS(SELECT 1 FROM production.attempt prev JOIN production.execution_claim c USING(attempt_id)
      WHERE prev.plate_id=p.plate_id AND c.state<>'released')
  THEN RAISE EXCEPTION 'attempt allocation is not eligible' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_attempt_allocation() FROM PUBLIC;
CREATE TRIGGER attempt_allocation_guard BEFORE INSERT ON production.attempt FOR EACH ROW EXECUTE FUNCTION production.check_attempt_allocation();

INSERT INTO ops.task(name) VALUES('production_run_observe');
INSERT INTO ops.task_grant(process,task) VALUES('service_w','production_run_observe');
CREATE FUNCTION api.production_observe_attempt(p_id uuid,p_attempt uuid,p_printer text,p_generation bigint,p_run text,
  p_state text,p_digest text,p_plate uuid,p_operation uuid,p_seen timestamptz,p_proof text,p_epoch uuid,p_enrollment bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE a production.attempt%ROWTYPE; pl production.plate%ROWTYPE; claim production.execution_claim%ROWTYPE;
  cmd production.command_intent%ROWTYPE; ob production.run_observation%ROWTYPE; sent timestamptz; old_phase text;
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
  SELECT * INTO cmd FROM production.command_intent WHERE operation_key=p_operation AND attempt_id=p_attempt AND action='start'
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
  -- Only a start operation may be confirmed from this exact start identity. Pause/cancel are independent operations.
  IF cmd.state IN ('send_admitted','acknowledged','uncertain') AND p_state<>'uncertain' THEN
    stored:=CASE WHEN p_state='not_started' THEN 'rejected' ELSE 'confirmed' END;
    facts:=ARRAY[CASE WHEN cmd.state='uncertain' THEN 'reconciliation_command_' ELSE 'command_' END||
      CASE WHEN stored='confirmed' THEN 'effect_proven' ELSE 'no_effect_proven' END,'exact_operation_identity'];
    PERFORM production.record_edge('command',cmd.command_id,cmd.state,stored,cmd.revision+1,'production_run_observe',facts,evidence);
    UPDATE production.command_intent SET state=stored,revision=revision+1 WHERE command_id=cmd.command_id;
  END IF;
  UPDATE production.job SET revision=revision+1 WHERE job_id=pl.job_id;
  INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload)
    VALUES('attempt.state_changed',a.owner_id,nullif(a.project_key,''),a.printer_id,p_seen,'run_observation',p_id::text,
      jsonb_build_object('attempt_id',p_attempt,'state',p_state));
  RETURN jsonb_build_object('outcome','ok','state',p_state,'revision',a.revision+1);
END $$;
REVOKE ALL ON FUNCTION api.production_observe_attempt(uuid,uuid,text,bigint,text,text,text,uuid,uuid,timestamptz,text,uuid,bigint) FROM PUBLIC;

CREATE FUNCTION production.fence_managed_recovery() RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE a record; cmd record; facts text[]; target text; evidence jsonb:=jsonb_build_object('reason','guarded_restore');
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
    WHERE j.request_payload IS NOT NULL AND a0.state IN ('staging','starting','running','paused')
      AND EXISTS(SELECT 1 FROM production.execution_claim c WHERE c.attempt_id=a0.attempt_id AND c.state<>'released')
    ORDER BY a0.attempt_id FOR UPDATE OF a0 LOOP
    facts:=ARRAY[CASE WHEN a.state='staging' THEN 'stage_outcome_ambiguous' ELSE 'observation_uncertain' END,'claim_retained'];
    PERFORM production.record_edge('attempt',a.attempt_id,a.state,'uncertain',a.revision+1,'guarded_restore',facts,evidence);
    UPDATE production.attempt SET previous_known_state=a.state,state='uncertain',revision=revision+1 WHERE attempt_id=a.attempt_id;
  END LOOP;
END $$;
REVOKE ALL ON FUNCTION production.fence_managed_recovery() FROM PUBLIC;

CREATE FUNCTION production.job_effects_settled(p_job uuid) RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog,pg_temp AS $$
  SELECT NOT EXISTS(SELECT 1 FROM production.plate p JOIN production.attempt a USING(plate_id)
      WHERE p.job_id=p_job AND (a.state NOT IN ('completed','failed','cancelled') OR EXISTS(
        SELECT 1 FROM production.execution_claim c WHERE c.attempt_id=a.attempt_id AND c.state<>'released') OR EXISTS(
        SELECT 1 FROM production.material_reservation m WHERE m.attempt_id=a.attempt_id AND m.state IN ('held','uncertain'))
        OR EXISTS(SELECT 1 FROM production.command_intent i WHERE i.attempt_id=a.attempt_id
          AND i.state NOT IN ('confirmed','rejected','cancelled'))))
$$;
REVOKE ALL ON FUNCTION production.job_effects_settled(uuid) FROM PUBLIC;

CREATE FUNCTION production.quality_disputed(p_job uuid) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS(SELECT 1 FROM production.plate p JOIN production.run_inspection i USING(plate_id)
    WHERE p.job_id=p_job AND i.correction_of IS NOT NULL AND NOT EXISTS(SELECT 1 FROM production.run_inspection successor
        WHERE successor.correction_of=i.inspection_id) AND ((p.state='accepted' AND i.accepted<p.expected_quantity)
          OR (p.state='rework_required' AND i.accepted=p.expected_quantity)))
$$;
REVOKE ALL ON FUNCTION production.quality_disputed(uuid) FROM PUBLIC;
CREATE FUNCTION production.receipt_resolved(p_job uuid,p_context uuid) RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS(SELECT 1 FROM production.job WHERE job_id=p_job AND NOT recovery_held AND (
      recovery_disposition='already_fulfilled' OR
      (EXISTS(SELECT 1 FROM production.plate WHERE job_id=p_job) AND
       NOT EXISTS(SELECT 1 FROM production.plate WHERE job_id=p_job AND state NOT IN ('accepted','cancelled')))))
    AND production.job_effects_settled(p_job) AND NOT production.quality_disputed(p_job)
    AND coalesce((SELECT resolution FROM production.submission_review WHERE context_id=p_context
       ORDER BY recorded_at DESC,review_id DESC LIMIT 1),'retained_original')<>'unresolved'
    AND NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND recovery_hold)
$$;
REVOKE ALL ON FUNCTION production.receipt_resolved(uuid,uuid) FROM PUBLIC;
INSERT INTO ops.task(name) VALUES('production_receipt_retention');
INSERT INTO ops.task_grant(process,task) VALUES('service_w','production_receipt_retention');
CREATE FUNCTION production.protect_receipt_history() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_OP='DELETE' AND ctx.task()='production_receipt_retention' AND production.receipt_resolved(OLD.job_id,OLD.context_id) THEN
    IF TG_TABLE_NAME='submission_archive' AND OLD.retain_until<=clock_timestamp() THEN RETURN OLD; END IF;
    IF TG_TABLE_NAME='idempotency_receipt' AND EXISTS(SELECT 1 FROM production.submission_archive ar WHERE
        (ar.receipt_id,ar.job_id,ar.request_digest,ar.retain_until,ar.context_id)=(OLD.receipt_id,OLD.job_id,OLD.request_digest,OLD.retain_until,OLD.context_id))
      THEN RETURN OLD; END IF;
  END IF;
  RAISE EXCEPTION 'submission history is retained' USING ERRCODE='23514';
END $$;
REVOKE ALL ON FUNCTION production.protect_receipt_history() FROM PUBLIC;
CREATE OR REPLACE TRIGGER receipt_history BEFORE UPDATE OR DELETE ON production.idempotency_receipt FOR EACH ROW
  EXECUTE FUNCTION production.protect_receipt_history();
CREATE TRIGGER archived_receipt_history BEFORE UPDATE OR DELETE ON production.submission_archive FOR EACH ROW
  EXECUTE FUNCTION production.protect_receipt_history();

CREATE FUNCTION api.production_receipt_retention(p_id uuid,p_prune boolean) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE x production.idempotency_receipt%ROWTYPE; ar production.submission_archive%ROWTYPE;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_receipt_retention' THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  IF p_prune THEN
    SELECT * INTO ar FROM production.submission_archive WHERE (receipt_id=p_id OR (p_id IS NULL AND
      retain_until<=clock_timestamp() AND production.receipt_resolved(job_id,context_id))) ORDER BY retain_until LIMIT 1 FOR UPDATE;
    IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
    IF ar.retain_until>clock_timestamp() OR NOT production.receipt_resolved(ar.job_id,ar.context_id)
      THEN RETURN jsonb_build_object('outcome','held'); END IF;
    DELETE FROM production.submission_archive WHERE receipt_id=ar.receipt_id;
    RETURN jsonb_build_object('outcome','pruned','receipt_id',ar.receipt_id);
  END IF;
  SELECT * INTO x FROM production.idempotency_receipt WHERE (receipt_id=p_id OR (p_id IS NULL AND
    recorded_at<clock_timestamp()-interval '30 days' AND production.receipt_resolved(job_id,context_id)))
    AND NOT EXISTS(SELECT 1 FROM production.receipt_tombstone t WHERE t.receipt_id=production.idempotency_receipt.receipt_id)
    ORDER BY recorded_at LIMIT 1 FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  IF NOT production.receipt_resolved(x.job_id,x.context_id) THEN RETURN jsonb_build_object('outcome','held'); END IF;
  INSERT INTO production.submission_archive(receipt_id,owner_id,project_key,submission_key,context_id,origin_epoch,
    request_digest,job_id,original_outcome,recovery_state,recorded_at,retain_until)
    VALUES(x.receipt_id,x.owner_id,x.project_key,x.submission_key,x.context_id,x.origin_epoch,x.request_digest,x.job_id,
      x.original_outcome,CASE WHEN EXISTS(SELECT 1 FROM production.plate WHERE job_id=x.job_id AND state='accepted')
        THEN 'completed' ELSE 'cancelled' END,x.recorded_at,x.retain_until);
  DELETE FROM production.idempotency_receipt WHERE receipt_id=x.receipt_id;
  RETURN jsonb_build_object('outcome','archived','receipt_id',x.receipt_id);
END $$;
REVOKE ALL ON FUNCTION api.production_receipt_retention(uuid,boolean) FROM PUBLIC;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE OR REPLACE FUNCTION ctx.production_submission_status(p_context uuid,p_live_epoch uuid,p_project text,p_destination text,
  p_key uuid,p_digest text) RETURNS TABLE(outcome text,receipt uuid,job uuid,recovery_state text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text := ctx.user_id(); r production.idempotency_receipt%ROWTYPE; ts text; archived production.submission_archive%ROWTYPE;
BEGIN
  IF actor IS NULL OR ctx.kind()<>'user' OR NOT ctx.has('production.jobs.submit',2::smallint) THEN RETURN; END IF;
  SELECT * INTO archived FROM production.submission_archive WHERE owner_id=actor AND project_key=p_project AND submission_key=p_key;
  IF FOUND THEN
    IF archived.request_digest<>p_digest THEN RETURN QUERY SELECT 'conflict',NULL::uuid,NULL::uuid,NULL::text;
    ELSE RETURN QUERY SELECT 'existing',archived.receipt_id,archived.job_id,archived.recovery_state; END IF;
    RETURN;
  END IF;
  SELECT * INTO r FROM production.idempotency_receipt x WHERE x.owner_id=actor AND x.project_key=p_project
    AND x.operation='submit' AND x.submission_key=p_key;
  IF FOUND THEN
    IF r.request_digest IS DISTINCT FROM p_digest THEN
      RETURN QUERY SELECT 'conflict',NULL::uuid,NULL::uuid,NULL::text;
    ELSE
      SELECT t.recovery_state INTO ts FROM production.receipt_tombstone t WHERE t.receipt_id=r.receipt_id;
      RETURN QUERY SELECT 'existing',r.receipt_id,r.job_id,coalesce(ts,r.original_outcome);
    END IF;
    RETURN;
  END IF;
  IF ctx.production_admission_actor(p_live_epoch) IS NULL OR NOT EXISTS(
    SELECT 1 FROM production.admission_context c WHERE c.context_id=p_context AND c.origin_epoch=p_live_epoch
      AND c.owner_id=actor AND c.project_key=p_project AND c.destination=p_destination AND c.operation='submit'
      AND c.submission_key=p_key AND c.request_digest=p_digest AND c.normalization_version=1
      AND c.target_generation=ctx.production_destination_generation(p_project,p_destination)
      AND statement_timestamp()>=c.issued_at AND statement_timestamp()<c.expires_at) THEN
    RETURN QUERY SELECT 'reconciliation_required',NULL::uuid,NULL::uuid,NULL::text;
  ELSE
    RETURN QUERY SELECT 'eligible',NULL::uuid,NULL::uuid,NULL::text;
  END IF;
END $$;
REVOKE ALL ON FUNCTION ctx.production_submission_status(uuid,uuid,text,text,uuid,text) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION production.keep_work_identity() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_TABLE_NAME='job' THEN
    IF OLD.request_payload IS NOT NULL AND (OLD.job_id,OLD.artifact_id,OLD.owner_id,OLD.project_key,OLD.reference_id,
      OLD.destination,OLD.request_payload,OLD.request_digest,OLD.created_at) IS DISTINCT FROM
      (NEW.job_id,NEW.artifact_id,NEW.owner_id,NEW.project_key,NEW.reference_id,NEW.destination,NEW.request_payload,NEW.request_digest,NEW.created_at)
      THEN RAISE EXCEPTION 'managed work identity is immutable' USING ERRCODE='23514'; END IF;
  ELSIF EXISTS(SELECT 1 FROM production.job WHERE job_id IN (OLD.job_id,NEW.job_id) AND request_payload IS NOT NULL)
    AND (OLD.plate_id,OLD.job_id,OLD.artifact_id,OLD.owner_id,OLD.project_key,OLD.ordinal,OLD.source_index,OLD.expected_quantity)
      IS DISTINCT FROM (NEW.plate_id,NEW.job_id,NEW.artifact_id,NEW.owner_id,NEW.project_key,NEW.ordinal,NEW.source_index,NEW.expected_quantity)
    THEN RAISE EXCEPTION 'managed plate identity is immutable' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.keep_work_identity() FROM PUBLIC;
CREATE TRIGGER job_identity_immutable BEFORE UPDATE ON production.job FOR EACH ROW EXECUTE FUNCTION production.keep_work_identity();
CREATE TRIGGER plate_identity_immutable BEFORE UPDATE ON production.plate FOR EACH ROW EXECUTE FUNCTION production.keep_work_identity();

-- Catalogue predicates describe an edge; actual protected records, current role and expected versions authorize it.
CREATE FUNCTION production.edge_source_valid(p_machine text,p_id uuid,p_from text,p_to text,p_revision bigint,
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
  -- Only the owner-only guarded restore can establish the closed global and per-job recovery fences.
  -- Restore runs before the runtime role grants are rendered; it does not act as the initiating user.
  IF p_actor='guarded_restore' THEN
    IF NOT coalesce(restore_path,false) THEN RETURN false; END IF;
    IF p_machine='attempt' THEN RETURN p_to='uncertain' AND EXISTS(
      SELECT 1 FROM production.execution_claim WHERE attempt_id=a.attempt_id AND state<>'released'); END IF;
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
    IF p_machine='command' THEN RETURN c.attempt_id=obs.attempt_id AND c.action='start' AND c.operation_key=obs.operation_id
      AND (p_to='rejected' AND obs.observed_state='not_started' OR p_to='confirmed'
        AND obs.observed_state IN ('running','paused','completed','failed','cancelled')); END IF;
    RETURN p_from='executing' AND (p_to='quality_review' AND obs.observed_state='completed'
      OR p_to='rework_required' AND obs.observed_state IN ('failed','cancelled','not_started'));
  END IF;
  -- Effect acceptance requires the later action-specific control gate and durable audit receipt.
  -- No generic state mutation is admissible from caller-supplied predicate names.
  RETURN false;
END $$;
REVOKE ALL ON FUNCTION production.edge_source_valid(text,uuid,text,text,bigint,text,text[],jsonb) FROM PUBLIC;

CREATE FUNCTION production.withdraw_allocated(p_job uuid,p_actor text,p_revision bigint,p_evidence jsonb)
RETURNS boolean LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE a production.attempt%ROWTYPE; cmd production.command_intent%ROWTYPE;
BEGIN
  FOR a IN SELECT a0.* FROM production.attempt a0 JOIN production.plate p USING(plate_id)
    WHERE p.job_id=p_job AND a0.state NOT IN ('completed','failed','cancelled') ORDER BY a0.attempt_id FOR UPDATE OF a0 LOOP
    IF a.state<>'not_started' OR a.run_identity IS NOT NULL OR EXISTS(SELECT 1 FROM production.run_observation
      WHERE attempt_id=a.attempt_id) OR EXISTS(SELECT 1 FROM production.material_reservation WHERE attempt_id=a.attempt_id
        AND state IN ('consumed','uncertain')) OR EXISTS(SELECT 1 FROM production.execution_claim WHERE attempt_id=a.attempt_id AND state='uncertain')
      OR EXISTS(SELECT 1 FROM production.command_intent ci LEFT JOIN production.command_outbox o USING(command_id)
        WHERE ci.attempt_id=a.attempt_id AND (ci.state NOT IN ('pending','claimed','cancelled') OR o.command_id IS NULL
        OR o.send_admitted_at IS NOT NULL OR o.acknowledged_at IS NOT NULL)) THEN RETURN false; END IF;
    FOR cmd IN SELECT * FROM production.command_intent WHERE attempt_id=a.attempt_id AND state IN ('pending','claimed')
      ORDER BY command_id FOR UPDATE LOOP
      PERFORM production.record_edge('command',cmd.command_id,cmd.state,'cancelled',cmd.revision+1,p_actor,
        ARRAY['intent_withdrawal_authorized','no_prior_send_admission'],p_evidence);
      UPDATE production.command_intent SET state='cancelled',revision=revision+1 WHERE command_id=cmd.command_id;
      UPDATE production.command_outbox SET lease_owner=NULL,lease_until=NULL WHERE command_id=cmd.command_id;
    END LOOP;
    PERFORM production.record_edge('attempt',a.attempt_id,'allocated','not_started',a.revision+1,p_actor,
      ARRAY['prestart_withdrawal_authorized','no_start_admission_proven'],p_evidence);
    UPDATE production.attempt SET state='cancelled',no_start_proven=true,previous_known_state='allocated',
      revision=revision+1 WHERE attempt_id=a.attempt_id;
    UPDATE production.execution_claim SET state='released' WHERE attempt_id=a.attempt_id AND state='active';
    UPDATE production.material_reservation SET state='released' WHERE attempt_id=a.attempt_id AND state='held';
    UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE plate_id=a.plate_id AND invalidated_at IS NULL;
    INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload)
      VALUES('attempt.state_changed',a.owner_id,nullif(a.project_key,''),a.printer_id,clock_timestamp(),'work_withdrawal',
        a.attempt_id::text||'/'||p_revision::text,jsonb_build_object('attempt_id',a.attempt_id,'state','not_started'));
  END LOOP;
  RETURN production.job_effects_settled(p_job);
END $$;
REVOKE ALL ON FUNCTION production.withdraw_allocated(uuid,text,bigint,jsonb) FROM PUBLIC;

CREATE FUNCTION production.canonical_attempt_event() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF NEW.source='manual_prepare' AND NEW.kind='attempt.state_changed' AND NEW.payload->>'state'='not_started'
    AND EXISTS(SELECT 1 FROM production.attempt a JOIN production.plate p USING(plate_id) JOIN production.job j USING(job_id)
      WHERE a.attempt_id::text=NEW.source_key AND j.request_payload IS NOT NULL) THEN
    NEW.payload:=jsonb_set(NEW.payload,'{state}',to_jsonb('allocated'::text));
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.canonical_attempt_event() FROM PUBLIC;
CREATE TRIGGER managed_allocation_event BEFORE INSERT ON production.private_event FOR EACH ROW
  WHEN (NEW.source='manual_prepare') EXECUTE FUNCTION production.canonical_attempt_event();
