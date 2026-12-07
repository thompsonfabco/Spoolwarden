-- kind: expand
-- Shared non-security health already has the owner-seeded audit.kind and reviewed field catalogue in 0010.
-- All manual lifecycle facts remain scoped in production.private_event and its transactional outbox.
ALTER TABLE production.control ADD COLUMN admission_epoch uuid;
ALTER TABLE production.artifact ADD COLUMN project_key text NOT NULL DEFAULT '' CHECK (length(project_key)<=160);
ALTER TABLE production.artifact ADD UNIQUE(artifact_id,owner_id,project_key);
ALTER TABLE production.job ADD COLUMN project_key text NOT NULL DEFAULT '' CHECK (length(project_key)<=160);
ALTER TABLE production.job ADD UNIQUE(job_id,owner_id,project_key);
ALTER TABLE production.job ADD FOREIGN KEY(artifact_id,owner_id,project_key)
  REFERENCES production.artifact(artifact_id,owner_id,project_key);

CREATE TABLE production.artifact_reference (
  reference_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), artifact_id uuid NOT NULL,
  owner_id text NOT NULL,project_key text NOT NULL, parser_revision text NOT NULL,
  policy_revision text NOT NULL,manifest_digest text NOT NULL CHECK(manifest_digest ~ '^[0-9a-f]{64}$'),
  quarantined boolean NOT NULL DEFAULT true,
  FOREIGN KEY(artifact_id,owner_id,project_key) REFERENCES production.artifact(artifact_id,owner_id,project_key),
  UNIQUE(reference_id,artifact_id,owner_id,project_key)
);
CREATE TABLE production.artifact_approval (
  approval_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),reference_id uuid NOT NULL,artifact_id uuid NOT NULL,
  owner_id text NOT NULL,project_key text NOT NULL, reviewer_id text NOT NULL,
  configuration_digest text NOT NULL CHECK(configuration_digest ~ '^[0-9a-f]{64}$'),
  configuration_revision bigint NOT NULL CHECK(configuration_revision>0), policy_revision text NOT NULL,
  approved_at timestamptz NOT NULL DEFAULT now(),expires_at timestamptz NOT NULL CHECK(expires_at>approved_at),
  FOREIGN KEY(reference_id,artifact_id,owner_id,project_key)
    REFERENCES production.artifact_reference(reference_id,artifact_id,owner_id,project_key),
  UNIQUE(approval_id,artifact_id,owner_id,project_key)
);
CREATE TABLE production.profile_qualification (
  qualification_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),printer_id text NOT NULL,registration_generation bigint NOT NULL,
  profile_revision bigint NOT NULL CHECK(profile_revision>0),configuration_revision bigint NOT NULL CHECK(configuration_revision>0),
  configuration_digest text NOT NULL CHECK(configuration_digest ~ '^[0-9a-f]{64}$'),
  evidence_digest text NOT NULL CHECK(evidence_digest ~ '^[0-9a-f]{64}$'),
  reviewer_id text NOT NULL,reviewed_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE(qualification_id,printer_id,configuration_digest,configuration_revision)
);
ALTER TABLE production.job ADD UNIQUE(job_id,artifact_id,owner_id,project_key);
CREATE TABLE production.plate (
  plate_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),job_id uuid NOT NULL,artifact_id uuid NOT NULL,
  owner_id text NOT NULL,project_key text NOT NULL,ordinal integer NOT NULL CHECK(ordinal>=0),
  revision bigint NOT NULL DEFAULT 1 CHECK(revision>0), state text NOT NULL DEFAULT 'draft' CHECK(state IN
    ('draft','validating','held','awaiting_approval','queued','assigned','executing','quality_review','accepted','cancelled','rework_required')),
  UNIQUE(job_id,ordinal),UNIQUE(plate_id,owner_id,project_key),UNIQUE(plate_id,artifact_id,owner_id,project_key),
  FOREIGN KEY(job_id,artifact_id,owner_id,project_key) REFERENCES production.job(job_id,artifact_id,owner_id,project_key)
);
CREATE TABLE production.circuit_profile (
  circuit_id uuid NOT NULL,revision bigint NOT NULL CHECK(revision>0), usable_budget_w integer CHECK(usable_budget_w>0),
  external_allowance_w integer CHECK(external_allowance_w>=0), member_list_complete boolean NOT NULL DEFAULT false,
  reviewer_id text NOT NULL,reviewed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(circuit_id,revision)
);
CREATE TABLE production.circuit_guard (
  circuit_id uuid PRIMARY KEY,revision bigint NOT NULL, FOREIGN KEY(circuit_id,revision)
    REFERENCES production.circuit_profile(circuit_id,revision)
);
CREATE TABLE production.circuit_binding (
  circuit_id uuid NOT NULL,revision bigint NOT NULL,member_id text NOT NULL CHECK(length(member_id) BETWEEN 1 AND 160),
  printer_id text,active boolean NOT NULL DEFAULT false,max_input_w integer CHECK(max_input_w>0),
  PRIMARY KEY(circuit_id,revision,member_id),FOREIGN KEY(circuit_id,revision) REFERENCES production.circuit_profile(circuit_id,revision)
);
CREATE UNIQUE INDEX production_single_supply ON production.circuit_binding(printer_id) WHERE active AND printer_id IS NOT NULL;
CREATE TABLE production.printer_guard (
  printer_id text PRIMARY KEY REFERENCES production.printer_profile(printer_id), generation bigint NOT NULL CHECK(generation>0)
);
CREATE TABLE production.spool_guard (
  authority_id text NOT NULL,spool_id text NOT NULL,registration_marker text NOT NULL,
  PRIMARY KEY(authority_id,spool_id,registration_marker)
);
CREATE TABLE production.cost_basis_snapshot (
  attempt_id uuid PRIMARY KEY,plate_id uuid NOT NULL,owner_id text NOT NULL,project_key text NOT NULL,
  captured_at timestamptz NOT NULL DEFAULT clock_timestamp(), effective_at timestamptz,
  authority_id text NOT NULL CHECK(length(btrim(authority_id)) BETWEEN 1 AND 256),
  source_spool_id text NOT NULL CHECK(length(btrim(source_spool_id)) BETWEEN 1 AND 160),
  registration_marker text NOT NULL CHECK(length(btrim(registration_marker)) BETWEEN 1 AND 256),
  source_revision text CHECK(length(btrim(source_revision)) BETWEEN 1 AND 256),
  source_price numeric CHECK(source_price>=0 AND source_price<1e16),source_unit text CHECK(source_unit IN ('g','kg','spool')),
  priced_grams numeric CHECK(priced_grams>0 AND priced_grams<1e12),currency text CHECK(currency ~ '^[A-Z]{3}$'),
  currency_revision text CHECK(length(btrim(currency_revision)) BETWEEN 1 AND 256),price_per_g numeric GENERATED ALWAYS AS (source_price/priced_grams) STORED,missing_reason text,
  usage_input_id text NOT NULL CHECK(length(usage_input_id) BETWEEN 1 AND 192),
  rate_evidence jsonb NOT NULL,retain_until timestamptz NOT NULL CHECK(retain_until>=captured_at+interval '13 months'),
  CHECK((missing_reason IS NULL AND source_revision IS NOT NULL AND effective_at IS NOT NULL AND source_price IS NOT NULL
      AND currency_revision IS NOT NULL AND currency IS NOT NULL AND source_unit IS NOT NULL AND priced_grams IS NOT NULL)
    OR (missing_reason IS NOT NULL AND missing_reason IN ('not_reported','authority_unavailable','unverified_revision','invalid_source')
      AND source_price IS NULL AND priced_grams IS NULL AND currency IS NULL AND source_unit IS NULL)),
  CHECK((source_unit IS DISTINCT FROM 'g' OR priced_grams=1) AND (source_unit IS DISTINCT FROM 'kg' OR priced_grams=1000)),
  CHECK(jsonb_typeof(rate_evidence)='object' AND rate_evidence ?& ARRAY['tariff','labor','machine','overhead']),
  UNIQUE(attempt_id,plate_id,owner_id,project_key),
  FOREIGN KEY(plate_id,owner_id,project_key) REFERENCES production.plate(plate_id,owner_id,project_key)
);
CREATE TABLE production.attempt (
  attempt_id uuid PRIMARY KEY,plate_id uuid NOT NULL,artifact_id uuid NOT NULL,approval_id uuid NOT NULL,
  owner_id text NOT NULL,project_key text NOT NULL,printer_id text NOT NULL,qualification_id uuid NOT NULL,
  configuration_digest text NOT NULL,configuration_revision bigint NOT NULL,
  revision bigint NOT NULL DEFAULT 1 CHECK(revision>0),state text NOT NULL DEFAULT 'not_started' CHECK(state IN
    ('not_started','staging','staged','starting','running','paused','completed','failed','cancelled','uncertain')),
  FOREIGN KEY(attempt_id,plate_id,owner_id,project_key) REFERENCES production.cost_basis_snapshot(attempt_id,plate_id,owner_id,project_key),
  FOREIGN KEY(plate_id,artifact_id,owner_id,project_key) REFERENCES production.plate(plate_id,artifact_id,owner_id,project_key),
  FOREIGN KEY(approval_id,artifact_id,owner_id,project_key) REFERENCES production.artifact_approval(approval_id,artifact_id,owner_id,project_key),
  FOREIGN KEY(qualification_id,printer_id,configuration_digest,configuration_revision)
    REFERENCES production.profile_qualification(qualification_id,printer_id,configuration_digest,configuration_revision),
  UNIQUE(attempt_id,owner_id,project_key),UNIQUE(attempt_id,printer_id),UNIQUE(attempt_id,plate_id)
);
CREATE UNIQUE INDEX production_one_unresolved_attempt ON production.attempt(plate_id)
  WHERE state NOT IN ('completed','failed','cancelled');
CREATE TABLE production.readiness (
  readiness_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),printer_id text NOT NULL REFERENCES production.printer_guard(printer_id),
  plate_id uuid NOT NULL,owner_id text NOT NULL,project_key text NOT NULL,checker_id text NOT NULL,
  idle_generation bigint NOT NULL CHECK(idle_generation>0),configuration_revision bigint NOT NULL CHECK(configuration_revision>0),
  circuit_id uuid,circuit_revision bigint, tool_slot text NOT NULL,
  checked_at timestamptz NOT NULL DEFAULT now(),expires_at timestamptz NOT NULL CHECK(expires_at>checked_at),
  consumed_at timestamptz,invalidated_at timestamptz,
  FOREIGN KEY(plate_id,owner_id,project_key) REFERENCES production.plate(plate_id,owner_id,project_key),
  FOREIGN KEY(circuit_id,circuit_revision) REFERENCES production.circuit_profile(circuit_id,revision) MATCH FULL
);
CREATE UNIQUE INDEX production_one_readiness ON production.readiness(printer_id) WHERE consumed_at IS NULL AND invalidated_at IS NULL;
CREATE TABLE production.execution_claim (
  claim_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), attempt_id uuid NOT NULL, printer_id text NOT NULL,
  generation bigint NOT NULL CHECK(generation>0),lease_owner text NOT NULL,lease_until timestamptz NOT NULL,
  state text NOT NULL CHECK(state IN ('active','uncertain','released')),FOREIGN KEY(attempt_id,printer_id)
    REFERENCES production.attempt(attempt_id,printer_id),UNIQUE(claim_id,attempt_id,generation)
);
CREATE UNIQUE INDEX production_one_claim_per_printer ON production.execution_claim(printer_id) WHERE state<>'released';
CREATE UNIQUE INDEX production_one_claim_per_attempt ON production.execution_claim(attempt_id) WHERE state<>'released';
CREATE TABLE production.material_reservation (
  reservation_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),attempt_id uuid NOT NULL,owner_id text NOT NULL,project_key text NOT NULL,
  channel integer NOT NULL CHECK(channel>=0),authority_id text NOT NULL,spool_id text NOT NULL,registration_marker text NOT NULL,
  authority_generation bigint NOT NULL CHECK(authority_generation>0),mapping_revision bigint NOT NULL CHECK(mapping_revision>0),
  source_revision text NOT NULL,remaining_lower_g numeric NOT NULL CHECK(remaining_lower_g BETWEEN 0 AND 1e12),
  reserved_g numeric NOT NULL CHECK(reserved_g BETWEEN 0 AND 1e12),reconciled_g numeric NOT NULL DEFAULT 0 CHECK(reconciled_g BETWEEN 0 AND reserved_g),
  expires_at timestamptz NOT NULL,state text NOT NULL CHECK(state IN ('held','consumed','released','uncertain')),
  FOREIGN KEY(attempt_id,owner_id,project_key) REFERENCES production.attempt(attempt_id,owner_id,project_key),
  FOREIGN KEY(authority_id,spool_id,registration_marker) REFERENCES production.spool_guard(authority_id,spool_id,registration_marker)
);
ALTER TABLE production.private_event ADD COLUMN scope_project_key text GENERATED ALWAYS AS (coalesce(project_id,'')) STORED;
ALTER TABLE production.private_event ADD UNIQUE(event_id,owner_id,scope_project_key);
CREATE TABLE production.command_intent (
  command_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),attempt_id uuid NOT NULL,owner_id text NOT NULL,project_key text NOT NULL,
  actor_id text NOT NULL,claim_id uuid NOT NULL,claim_generation bigint NOT NULL,operation_key uuid NOT NULL UNIQUE,
  action text NOT NULL CHECK(action IN ('stage','start','resume','pause','cancel')),
  state text NOT NULL CHECK(state IN ('pending','claimed','send_admitted','acknowledged','confirmed','cancelled','rejected','uncertain')),
  event_id uuid NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY(attempt_id,owner_id,project_key) REFERENCES production.attempt(attempt_id,owner_id,project_key),
  FOREIGN KEY(event_id,owner_id,project_key) REFERENCES production.private_event(event_id,owner_id,scope_project_key),
  FOREIGN KEY(claim_id,attempt_id,claim_generation) REFERENCES production.execution_claim(claim_id,attempt_id,generation)
);
CREATE TABLE production.command_outbox (
  command_id uuid PRIMARY KEY REFERENCES production.command_intent(command_id),delivery_epoch uuid NOT NULL,
  lease_owner text,lease_until timestamptz,send_admitted_at timestamptz,acknowledged_at timestamptz
);

CREATE TABLE production.admission_context (
  context_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),origin_epoch uuid NOT NULL,
  owner_id text NOT NULL,project_key text NOT NULL,operation text NOT NULL CHECK(operation='submit'),
  target_generation bigint NOT NULL DEFAULT 0 CHECK(target_generation>=0),
  destination text NOT NULL CHECK(length(destination) BETWEEN 1 AND 160),submission_key uuid NOT NULL,
  request_digest text NOT NULL CHECK(request_digest ~ '^[0-9a-f]{64}$'),normalization_version smallint NOT NULL CHECK(normalization_version>0),
  issued_at timestamptz NOT NULL DEFAULT clock_timestamp(), expires_at timestamptz NOT NULL,
  CHECK(expires_at>issued_at AND expires_at<=issued_at+interval '30 days'),
  UNIQUE(context_id,origin_epoch,owner_id,project_key,operation,submission_key,request_digest)
);
-- The original identity remains unique across restored epochs and retained tombstones.
CREATE TABLE production.idempotency_receipt (
  receipt_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),owner_id text NOT NULL,project_key text NOT NULL,operation text NOT NULL,
  submission_key uuid NOT NULL,origin_epoch uuid NOT NULL,context_id uuid NOT NULL,request_digest text NOT NULL,
  job_id uuid NOT NULL,original_outcome text NOT NULL CHECK(original_outcome IN ('held','admitted')),
  recorded_at timestamptz NOT NULL,retain_until timestamptz NOT NULL CHECK(retain_until>=recorded_at+interval '13 months'),
  UNIQUE(owner_id,project_key,operation,submission_key), UNIQUE(receipt_id,owner_id,project_key),
  FOREIGN KEY(context_id,origin_epoch,owner_id,project_key,operation,submission_key,request_digest)
    REFERENCES production.admission_context(context_id,origin_epoch,owner_id,project_key,operation,submission_key,request_digest),
  FOREIGN KEY(job_id,owner_id,project_key) REFERENCES production.job(job_id,owner_id,project_key)
);
CREATE TABLE production.receipt_tombstone (
  receipt_id uuid PRIMARY KEY,owner_id text NOT NULL,project_key text NOT NULL,
  recovery_state text NOT NULL CHECK(recovery_state IN ('completed','cancelled','uncertain','reconciliation_required')),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY(receipt_id,owner_id,project_key) REFERENCES production.idempotency_receipt(receipt_id,owner_id,project_key)
);
CREATE TABLE production.usage_input (
  usage_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),attempt_id uuid NOT NULL, owner_id text NOT NULL,project_key text NOT NULL,
  authority_id text NOT NULL,source_key text NOT NULL,source_revision text NOT NULL,
  observed_at timestamptz NOT NULL,recorded_at timestamptz NOT NULL,
  consumed_g numeric CHECK(consumed_g BETWEEN 0 AND 1e12),missing_reason text,
  CHECK((consumed_g IS NOT NULL AND missing_reason IS NULL) OR (consumed_g IS NULL AND missing_reason IS NOT NULL)),
  correction_of uuid, reviewer_id text,reason text, provisional_until timestamptz NOT NULL,
  retain_until timestamptz NOT NULL CHECK(retain_until>=recorded_at+interval '13 months'),
  CHECK(provisional_until=observed_at+interval '7 days'),
  CHECK(correction_of IS NULL OR (reviewer_id IS NOT NULL AND length(btrim(reviewer_id))>0
    AND reason IS NOT NULL AND length(btrim(reason))>0 AND correction_of<>usage_id)),
  UNIQUE(authority_id,source_key,source_revision),
  UNIQUE(usage_id,attempt_id,owner_id,project_key,authority_id,source_key,observed_at),
  FOREIGN KEY(attempt_id,owner_id,project_key) REFERENCES production.attempt(attempt_id,owner_id,project_key),
  FOREIGN KEY(correction_of,attempt_id,owner_id,project_key,authority_id,source_key,observed_at)
    REFERENCES production.usage_input(usage_id,attempt_id,owner_id,project_key,authority_id,source_key,observed_at)
);
CREATE UNIQUE INDEX production_usage_origin ON production.usage_input(authority_id,source_key) WHERE correction_of IS NULL;
CREATE UNIQUE INDEX production_usage_successor ON production.usage_input(correction_of) WHERE correction_of IS NOT NULL;
CREATE FUNCTION production.keep_manual_evidence() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN RAISE EXCEPTION 'retained manual production evidence is immutable' USING ERRCODE='23514'; END $$;
REVOKE ALL ON FUNCTION production.keep_manual_evidence() FROM PUBLIC;
CREATE TRIGGER circuit_profile_history BEFORE UPDATE OR DELETE ON production.circuit_profile FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER circuit_binding_history BEFORE DELETE OR UPDATE OF circuit_id,revision,member_id,printer_id,max_input_w
  ON production.circuit_binding FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER circuit_guard_retained BEFORE DELETE ON production.circuit_guard FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE FUNCTION production.check_circuit_revision() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  PERFORM 1 FROM production.circuit_profile WHERE circuit_id=NEW.circuit_id AND revision=NEW.revision FOR UPDATE;
  IF TG_TABLE_NAME='circuit_binding' THEN
    IF EXISTS(SELECT 1 FROM production.circuit_guard WHERE circuit_id=NEW.circuit_id AND revision>=NEW.revision) THEN
      RAISE EXCEPTION 'circuit membership already reviewed' USING ERRCODE='23514';
    END IF;
  ELSIF TG_OP='UPDATE' AND (OLD.circuit_id<>NEW.circuit_id OR OLD.revision>=NEW.revision) THEN
    RAISE EXCEPTION 'circuit review must advance' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_circuit_revision() FROM PUBLIC;
CREATE TRIGGER circuit_member_review BEFORE INSERT ON production.circuit_binding FOR EACH ROW EXECUTE FUNCTION production.check_circuit_revision();
CREATE TRIGGER circuit_guard_review BEFORE INSERT OR UPDATE ON production.circuit_guard FOR EACH ROW EXECUTE FUNCTION production.check_circuit_revision();
CREATE TRIGGER cost_history BEFORE UPDATE OR DELETE ON production.cost_basis_snapshot FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER usage_history BEFORE UPDATE OR DELETE ON production.usage_input FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER approval_history BEFORE UPDATE OR DELETE ON production.artifact_approval FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER qualification_history BEFORE UPDATE OR DELETE ON production.profile_qualification FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER context_history BEFORE UPDATE OR DELETE ON production.admission_context FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER receipt_history BEFORE UPDATE OR DELETE ON production.idempotency_receipt FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER tombstone_history BEFORE UPDATE OR DELETE ON production.receipt_tombstone FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER attempt_identity BEFORE UPDATE OF attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,printer_id,
  qualification_id,configuration_digest,configuration_revision ON production.attempt FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE OR REPLACE FUNCTION ctx.production_drain_clear() RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS(SELECT 1 FROM production.control WHERE singleton AND NOT admission_open AND NOT recovery_hold)
    AND NOT EXISTS(SELECT 1 FROM production.work_guard)
    AND NOT EXISTS(SELECT 1 FROM production.attempt WHERE state NOT IN ('completed','failed','cancelled'))
    AND NOT EXISTS(SELECT 1 FROM production.execution_claim WHERE state<>'released')
    AND NOT EXISTS(SELECT 1 FROM production.command_intent WHERE state NOT IN ('confirmed','cancelled','rejected'))
    AND NOT EXISTS(SELECT 1 FROM production.material_reservation WHERE state IN ('held','uncertain'))
$$;
CREATE FUNCTION ctx.production_circuit_eligible(p_printer text,p_revision bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT coalesce((SELECT c.member_list_complete AND c.external_allowance_w IS NOT NULL AND c.usable_budget_w IS NOT NULL
    AND count(*)=count(m.max_input_w) AND sum(m.max_input_w)+c.external_allowance_w<=c.usable_budget_w
    FROM production.printer_profile p JOIN production.circuit_binding target ON target.printer_id=p.printer_id AND target.active
    JOIN production.circuit_guard g ON g.circuit_id=target.circuit_id AND g.revision=target.revision
    JOIN production.circuit_profile c ON (c.circuit_id,c.revision)=(g.circuit_id,g.revision)
    JOIN production.circuit_binding m ON (m.circuit_id,m.revision)=(c.circuit_id,c.revision)
    WHERE p.printer_id=p_printer AND g.revision=p_revision AND p.owner_id=ctx.user_id()
      AND ctx.kind()='user' AND ctx.has('production.fleet.view',1::smallint)
    GROUP BY c.circuit_id,c.revision),false)
$$;
REVOKE ALL ON FUNCTION ctx.production_circuit_eligible(text,bigint) FROM PUBLIC;
CREATE FUNCTION ctx.production_admission_actor(p_epoch uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.user_id() FROM production.control WHERE singleton AND admission_open AND NOT recovery_hold
    AND admission_epoch=p_epoch AND ctx.kind()='user' AND ctx.has('production.jobs.submit',2::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_admission_actor(uuid) FROM PUBLIC;
CREATE FUNCTION ctx.production_destination_generation(p_project text,p_destination text) RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN p_project='' AND p_destination='hub' THEN 0
    ELSE (SELECT CASE WHEN count(DISTINCT target.kind)=1 AND bool_and(coalesce(
      profile.owner_id=ctx.user_id() AND coalesce(profile.project_id,'')=p_project,false))
      THEN max(target.generation) END
      FROM production.endpoint_target_revision target JOIN production.printer_profile profile
        ON (target.kind='physical' AND target.target_id=profile.printer_id)
        OR (target.kind='pool' AND target.target_id=profile.pool_id)
      WHERE target.target_id=p_destination) END
$$;
REVOKE ALL ON FUNCTION ctx.production_destination_generation(text,text) FROM PUBLIC;
CREATE FUNCTION ctx.production_submission_status(p_context uuid,p_live_epoch uuid,p_project text,p_destination text,
  p_key uuid,p_digest text) RETURNS TABLE(outcome text,receipt uuid,job uuid,recovery_state text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text := ctx.user_id(); r production.idempotency_receipt%ROWTYPE; ts text;
BEGIN
  IF actor IS NULL OR ctx.kind()<>'user' OR NOT ctx.has('production.jobs.submit',2::smallint) THEN RETURN; END IF;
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

CREATE FUNCTION api.production_issue_context(p_epoch uuid,p_project text,p_destination text,p_key uuid,p_digest text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text; result uuid; issued timestamptz; generation bigint;
BEGIN
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  actor := ctx.production_admission_actor(p_epoch);
  generation := ctx.production_destination_generation(p_project,p_destination);
  IF actor IS NULL OR generation IS NULL THEN RETURN NULL; END IF;
  issued := clock_timestamp();
  INSERT INTO production.admission_context(origin_epoch,owner_id,project_key,operation,destination,target_generation,
    submission_key,request_digest,normalization_version,issued_at,expires_at)
    VALUES(p_epoch,actor,p_project,'submit',p_destination,generation,p_key,p_digest,1,issued,issued+interval '30 days') RETURNING context_id INTO result;
  RETURN result;
END $$;
REVOKE ALL ON FUNCTION api.production_issue_context(uuid,text,text,uuid,text) FROM PUBLIC;
-- Internal lock protocol: only narrow definer operations can use it. Never poll a device or read inventory here.
CREATE FUNCTION production.lock_manual_guards(p_circuits uuid[],p_printers text[],p_plate uuid,p_attempt uuid,
  p_spools jsonb,p_command uuid) RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  PERFORM 1 FROM production.circuit_guard WHERE circuit_id=ANY(p_circuits) ORDER BY circuit_id FOR UPDATE;
  PERFORM 1 FROM production.printer_guard WHERE printer_id=ANY(p_printers) ORDER BY printer_id FOR UPDATE;
  PERFORM 1 FROM production.plate WHERE plate_id=p_plate FOR UPDATE;
  PERFORM 1 FROM production.attempt WHERE attempt_id=p_attempt FOR UPDATE;
  PERFORM 1 FROM production.spool_guard g WHERE EXISTS(SELECT 1 FROM jsonb_to_recordset(p_spools)
    k(authority_id text,spool_id text,registration_marker text) WHERE (k.authority_id,k.spool_id,k.registration_marker)=
    (g.authority_id,g.spool_id,g.registration_marker)) ORDER BY authority_id,spool_id,registration_marker FOR UPDATE;
  PERFORM 1 FROM production.command_intent WHERE command_id=p_command FOR UPDATE;
  PERFORM 1 FROM production.command_outbox WHERE command_id=p_command FOR UPDATE;
END $$;
REVOKE ALL ON FUNCTION production.lock_manual_guards(uuid[],text[],uuid,uuid,jsonb,uuid) FROM PUBLIC;

INSERT INTO ops.task(name) VALUES('production_cost_capture');
INSERT INTO ops.task_grant(process,task) VALUES('service_w','production_cost_capture');
CREATE FUNCTION api.production_prepare_attempt(p_attempt uuid,p_plate uuid,p_approval uuid,p_qualification uuid,
  p_basis jsonb) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
  pl production.plate%ROWTYPE; q production.profile_qualification%ROWTYPE; a production.artifact_approval%ROWTYPE;
  captured timestamptz; rates jsonb := p_basis->'rates'; rate jsonb;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_cost_capture' THEN RETURN false; END IF;
  SELECT * INTO q FROM production.profile_qualification WHERE qualification_id=p_qualification;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  INSERT INTO production.printer_guard(printer_id,generation) SELECT printer_id,registry_generation FROM production.printer_profile
    WHERE printer_id=q.printer_id AND registry_generation=q.registration_generation AND registry_generation>0 ON CONFLICT DO NOTHING;
  PERFORM production.lock_manual_guards('{}',ARRAY[q.printer_id],p_plate,NULL,'[]',NULL);
  IF jsonb_typeof(p_basis) IS DISTINCT FROM 'object' OR pg_column_size(p_basis)>32768 THEN
    RAISE EXCEPTION 'invalid cost evidence' USING ERRCODE='23514'; END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id=p_plate;
  IF NOT FOUND THEN RETURN false; END IF;
  captured := clock_timestamp();
  SELECT * INTO a FROM production.artifact_approval WHERE approval_id=p_approval
    AND (artifact_id,owner_id,project_key)=(pl.artifact_id,pl.owner_id,pl.project_key)
    AND (configuration_digest,configuration_revision)=(q.configuration_digest,q.configuration_revision) AND expires_at>captured
    AND EXISTS(SELECT 1 FROM production.artifact_reference ref WHERE ref.reference_id=production.artifact_approval.reference_id
      AND NOT ref.quarantined);
  IF NOT FOUND OR NOT EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.printer_id=q.printer_id
    AND p.owner_id=pl.owner_id AND coalesce(p.project_id,'')=pl.project_key AND p.registry_generation=q.registration_generation
    AND p.revision=q.profile_revision AND p.config_digest=q.configuration_digest) THEN RETURN false; END IF;
  IF EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id=p_attempt) THEN
    RETURN EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id=p_attempt AND plate_id=p_plate
      AND approval_id=p_approval AND qualification_id=p_qualification);
  END IF;
  IF EXISTS(SELECT 1 FROM production.attempt WHERE plate_id=p_plate AND state NOT IN ('completed','failed','cancelled'))
    THEN RETURN false; END IF;
  IF jsonb_typeof(rates) IS DISTINCT FROM 'object' OR NOT(rates ?& ARRAY['tariff','labor','machine','overhead'])
     OR (SELECT count(*) FROM jsonb_object_keys(rates))<>4 THEN RAISE EXCEPTION 'invalid rate evidence' USING ERRCODE='23514'; END IF;
  FOR rate IN SELECT value FROM jsonb_each(rates) LOOP
    IF jsonb_typeof(rate) IS DISTINCT FROM 'object' OR NOT (
        (rate ? 'revision' AND nullif(rate->>'revision','') IS NOT NULL AND NOT rate ? 'missing_reason') OR
        (rate->>'missing_reason' IN ('not_configured','not_reported','unverified_revision') AND NOT rate ? 'revision')
      ) IS TRUE THEN RAISE EXCEPTION 'unproven rate evidence' USING ERRCODE='23514'; END IF;
  END LOOP;
  INSERT INTO production.cost_basis_snapshot(attempt_id,plate_id,owner_id,project_key,captured_at,effective_at,
    authority_id,source_spool_id,registration_marker,source_revision,source_price,source_unit,priced_grams,currency,
    missing_reason,usage_input_id,rate_evidence,currency_revision,retain_until)
    VALUES(p_attempt,p_plate,pl.owner_id,pl.project_key,captured,(p_basis->>'effective_at')::timestamptz,
    p_basis->>'authority',p_basis->>'spool',p_basis->>'marker',p_basis->>'source_revision',
    (p_basis->>'price')::numeric,p_basis->>'unit',(p_basis->>'priced_grams')::numeric,p_basis->>'currency',
    p_basis->>'missing_reason',p_basis->>'usage_input_id',rates,p_basis->>'currency_revision',captured+interval '13 months');
  INSERT INTO production.attempt(attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,printer_id,
    qualification_id,configuration_digest,configuration_revision) VALUES(p_attempt,p_plate,pl.artifact_id,
    p_approval,pl.owner_id,pl.project_key,q.printer_id,p_qualification,q.configuration_digest,q.configuration_revision);
  INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload)
    VALUES('attempt.state_changed',pl.owner_id,nullif(pl.project_key,''),q.printer_id,captured,'manual_prepare',
      p_attempt::text,jsonb_build_object('attempt_id',p_attempt,'state','not_started'));
  RETURN true;
END $$;
REVOKE ALL ON FUNCTION api.production_prepare_attempt(uuid,uuid,uuid,uuid,jsonb) FROM PUBLIC;
