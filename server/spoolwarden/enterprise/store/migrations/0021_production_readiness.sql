-- kind: expand
-- Only a current trusted source observation can bind a human checklist to a physical idle epoch.
ALTER TABLE production.printer_guard
  ADD COLUMN idle_epoch bigint NOT NULL DEFAULT 0,
  ADD COLUMN ready_sample timestamptz,
  ADD COLUMN ready_report timestamptz,
  ADD COLUMN ready_session text,
  ADD COLUMN ready_enrollment bigint,
  ADD COLUMN ready_snapshot jsonb,
  ADD COLUMN maintenance_locked boolean NOT NULL DEFAULT false,
  ADD COLUMN maintenance_revision bigint NOT NULL DEFAULT 1 CHECK(maintenance_revision>0),
  ADD COLUMN unsettled_claim uuid;
ALTER TABLE production.readiness
  ADD COLUMN snapshot jsonb,
  ADD COLUMN plate_revision bigint,
  ADD COLUMN qualification_id uuid REFERENCES production.profile_qualification(qualification_id),
  ADD COLUMN checklist jsonb;

-- Profile edits use the same permanent qualification fence as observed drift. Returning
-- the digest to its old value never reinstates an old checklist or approval.
CREATE FUNCTION production.fence_station_configuration() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF OLD.config_digest IS DISTINCT FROM NEW.config_digest THEN
    NEW.revision:=greatest(NEW.revision,OLD.revision+1);
    NEW.configuration_floor:=greatest(NEW.configuration_floor,OLD.configuration_floor+1,
      (SELECT max(configuration_revision)+1 FROM production.profile_qualification WHERE printer_id=OLD.printer_id));
    -- Keep the receipt timestamp supplied by the trusted 0019 drift transaction. Direct
    -- edits without a newer observation take their timestamp at the profile fence.
    IF NEW.configuration_changed_at IS NULL OR OLD.configuration_changed_at IS NOT NULL
       AND NEW.configuration_changed_at<=OLD.configuration_changed_at THEN
      NEW.configuration_changed_at:=clock_timestamp();
    END IF;
    UPDATE production.printer_guard SET ready_snapshot=NULL,idle_epoch=idle_epoch+1 WHERE printer_id=OLD.printer_id;
    UPDATE production.readiness SET invalidated_at=NEW.configuration_changed_at WHERE printer_id=OLD.printer_id
      AND invalidated_at IS NULL AND consumed_at IS NULL;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.fence_station_configuration() FROM PUBLIC;
CREATE TRIGGER station_configuration_fence BEFORE UPDATE OF config_digest ON production.printer_profile
  FOR EACH ROW EXECUTE FUNCTION production.fence_station_configuration();

-- An optional reviewed public key and coverage declaration belong to the immutable station qualification.
ALTER TABLE production.profile_qualification ADD COLUMN station_policy jsonb CHECK(
  station_policy IS NULL OR jsonb_typeof(station_policy)='object');

CREATE FUNCTION api.production_reviewed_stations(p_printers text[]) RETURNS TABLE(printer text,policy jsonb)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_ingest' THEN RAISE insufficient_privilege; END IF;
  IF cardinality(p_printers)>32 THEN RAISE invalid_parameter_value; END IF;
  RETURN QUERY SELECT p.printer_id, jsonb_agg(DISTINCT q.station_policy)->0 FROM production.printer_profile p
    JOIN production.profile_qualification q ON q.printer_id=p.printer_id AND q.profile_revision=p.revision
      AND q.registration_generation=p.registry_generation AND q.configuration_digest=p.config_digest
      AND q.configuration_revision>=p.configuration_floor
    JOIN production.endpoint_target_revision v ON v.kind='physical' AND v.target_id=p.printer_id
    JOIN production.control c ON c.singleton AND NOT c.recovery_hold
    WHERE p.printer_id=ANY(p_printers) AND q.reviewed_at>=v.changed_at AND q.station_policy->>'epoch'=c.event_epoch::text
      AND q.station_policy->>'enrollment'=v.generation::text GROUP BY p.printer_id
      HAVING count(DISTINCT q.station_policy)=1;
END $$;
REVOKE ALL ON FUNCTION api.production_reviewed_stations(text[]) FROM PUBLIC;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_readiness_actor(p_action text,p_owner text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.user_id() WHERE ctx.kind()='user' AND (p_owner IS NULL OR ctx.production_visible(p_owner))
    AND p_action IN ('production.fleet.ready','production.maintenance.manage','production.execution.start','production.execution.pause_cancel') AND ctx.has(p_action,2::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_readiness_actor(text,text) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION api.production_readiness_observe(p_printer text,p_generation bigint,p_epoch uuid,p_enrollment bigint,
  p_session text,p_sample timestamptz,p_snapshot jsonb,p_policy jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE c production.observation_checkpoint%ROWTYPE; g production.printer_guard%ROWTYPE; changed boolean; candidate uuid; profile production.printer_profile%ROWTYPE;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_ingest' THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold AND event_epoch=p_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;
  SELECT * INTO c FROM production.observation_checkpoint WHERE printer_id=p_printer AND sampled_at=p_sample
    AND event_epoch=p_epoch AND registry_generation=p_generation AND producer_session=p_session;
  IF NOT FOUND OR p_enrollment IS DISTINCT FROM coalesce((SELECT generation FROM production.endpoint_target_revision
    WHERE kind='physical' AND target_id=p_printer),0) THEN RETURN; END IF;
  INSERT INTO production.printer_guard(printer_id,generation) VALUES(p_printer,p_generation) ON CONFLICT DO NOTHING;
  SELECT * INTO STRICT g FROM production.printer_guard WHERE printer_id=p_printer FOR UPDATE;
  IF g.ready_sample>=p_sample THEN RETURN; END IF;
  IF c.connectivity<>'online' OR c.last_report IS NULL OR
     c.last_report NOT BETWEEN clock_timestamp()-interval '15 seconds' AND clock_timestamp()
     OR p_snapshot IS NULL OR jsonb_typeof(p_snapshot)<>'object'
     OR NOT (p_snapshot ?& ARRAY['tool','slot','mapping','configuration','physical_revision'])
     OR (SELECT count(*) FROM jsonb_object_keys(p_snapshot))<>5 OR EXISTS(SELECT FROM jsonb_each(p_snapshot) e
       WHERE jsonb_typeof(e.value)<>'string' OR length(btrim(e.value#>>'{}')) NOT BETWEEN 1 AND 160)
     OR p_snapshot->>'configuration' !~ '^[0-9a-f]{64}$' THEN p_snapshot:=NULL; END IF;
  -- The optional station signer is selected before the transport read. Recheck the complete
  -- immutable policy after acquiring the current enrollment so superseded reads cannot fence another owner.
  IF p_policy IS NOT NULL AND NOT EXISTS(SELECT FROM api.production_reviewed_stations(ARRAY[p_printer]) pin
      WHERE pin.printer=p_printer AND pin.policy=p_policy) THEN p_snapshot:=NULL; END IF;
  -- A fresh non-idle observation can also disprove an approved configuration.
  IF p_snapshot IS NOT NULL THEN
    SELECT a.attempt_id INTO candidate FROM production.attempt a JOIN production.profile_qualification q USING(qualification_id)
      JOIN production.printer_profile p ON p.printer_id=a.printer_id AND p.owner_id=a.owner_id
      WHERE a.printer_id=p_printer AND p.config_digest<>(p_snapshot->>'configuration')
        AND q.profile_revision=p.revision AND q.configuration_revision>=p.configuration_floor
        AND a.state NOT IN ('completed','cancelled','failed') LIMIT 1;
    IF candidate IS NOT NULL THEN
      PERFORM api.production_dispatch_configuration(p_printer,candidate,p_snapshot->>'configuration');
    ELSIF p_policy IS NOT NULL THEN
      SELECT * INTO STRICT profile FROM production.printer_profile WHERE printer_id=p_printer FOR UPDATE;
      IF profile.config_digest IS DISTINCT FROM p_snapshot->>'configuration' THEN
        UPDATE production.printer_profile SET config_digest=p_snapshot->>'configuration' WHERE printer_id=p_printer;
        INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
          VALUES('policy.changed',profile.owner_id,nullif(profile.project_id,''),profile.pool_id,p_printer,c.last_report,'configuration_drift',
            gen_random_uuid()::text,jsonb_build_object('reason','station_configuration_drift','event_epoch',p_epoch,
              'enrollment',p_enrollment,'registration_generation',p_generation,'profile_revision',profile.revision,
              'approved_configuration_digest',profile.config_digest,'observed_configuration_digest',p_snapshot->>'configuration'));
      END IF;
    END IF;
  END IF;
  IF c.last_state<>'idle' THEN p_snapshot:=NULL; END IF;
  changed:=g.ready_snapshot IS DISTINCT FROM p_snapshot OR g.ready_session IS DISTINCT FROM p_session
    OR g.generation<>p_generation OR g.ready_enrollment IS DISTINCT FROM p_enrollment
    OR g.ready_report IS NULL OR c.last_report-g.ready_report>interval '15 seconds';
  IF changed OR p_snapshot IS NULL THEN
    UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE printer_id=p_printer
      AND consumed_at IS NULL AND invalidated_at IS NULL;
  END IF;
  UPDATE production.printer_guard SET generation=p_generation,ready_session=p_session,ready_sample=p_sample,
    ready_report=c.last_report,ready_enrollment=p_enrollment,ready_snapshot=p_snapshot,
    idle_epoch=idle_epoch+changed::integer WHERE printer_id=p_printer;
END $$;

CREATE FUNCTION api.production_confirm_readiness(p_printer text,p_plate uuid,p_revision bigint,p_qual uuid,
  p_idle bigint,p_expected jsonb,p_circuit uuid,p_circuit_revision bigint,p_checks jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text; pl production.plate%ROWTYPE; g production.printer_guard%ROWTYPE;
  q production.profile_qualification%ROWTYPE; rid uuid; checked timestamptz;
BEGIN
  IF ctx.production_readiness_actor('production.fleet.ready',NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold AND admission_open FOR SHARE;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
  PERFORM 1 FROM production.circuit_guard WHERE circuit_id=p_circuit AND revision=p_circuit_revision FOR SHARE;
  SELECT * INTO g FROM production.printer_guard WHERE printer_id=p_printer FOR UPDATE;
  SELECT * INTO pl FROM production.plate WHERE plate_id=p_plate FOR SHARE;
  actor:=ctx.production_readiness_actor('production.fleet.ready',pl.owner_id);
  IF pl.plate_id IS NULL OR g.printer_id IS NULL OR actor IS NULL OR NOT EXISTS(SELECT FROM production.printer_profile p
      WHERE p.printer_id=p_printer AND p.owner_id=pl.owner_id AND coalesce(p.project_id,'')=pl.project_key)
      THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF p_checks IS DISTINCT FROM '{"bed_cleared":true,"plate_checked":true,"tool_checked":true,"filament_checked":true,"area_safe":true}'::jsonb
    THEN RETURN '{"outcome":"invalid"}'; END IF;
  SELECT q1.* INTO q FROM production.profile_qualification q1 JOIN production.printer_profile p USING(printer_id)
    WHERE q1.qualification_id=p_qual AND p.printer_id=p_printer AND p.registry_generation=q1.registration_generation
    AND p.revision=q1.profile_revision AND p.config_digest=q1.configuration_digest AND q1.configuration_revision>=p.configuration_floor;
  checked:=clock_timestamp();
  IF q.qualification_id IS NULL OR g.maintenance_locked OR g.ready_snapshot IS NULL
    OR g.ready_report NOT BETWEEN checked-interval '15 seconds' AND checked OR g.idle_epoch IS DISTINCT FROM p_idle
    OR g.ready_enrollment IS DISTINCT FROM coalesce((SELECT generation FROM production.endpoint_target_revision
        WHERE kind='physical' AND target_id=p_printer),0) OR g.generation<>q.registration_generation
    OR p_expected IS DISTINCT FROM g.ready_snapshot OR g.ready_snapshot->>'configuration' IS DISTINCT FROM q.configuration_digest
    OR pl.state<>'assigned' OR pl.revision IS DISTINCT FROM p_revision OR NOT EXISTS(SELECT FROM production.attempt t
      WHERE t.plate_id=p_plate AND t.printer_id=p_printer AND t.qualification_id=p_qual AND t.state IN ('not_started','staging','staged'))
    OR NOT EXISTS(SELECT FROM production.job j WHERE j.job_id=pl.job_id AND NOT j.recovery_held AND j.recovery_disposition IS DISTINCT FROM 'already_fulfilled')
    OR NOT EXISTS(SELECT FROM production.circuit_binding b WHERE b.printer_id=p_printer AND b.active
      AND (b.circuit_id,b.revision)=(p_circuit,p_circuit_revision))
    OR NOT ctx.production_circuit_eligible(p_printer,p_circuit_revision)
    THEN RETURN '{"outcome":"conflict"}'; END IF;
  UPDATE production.readiness SET invalidated_at=checked WHERE printer_id=p_printer AND consumed_at IS NULL AND invalidated_at IS NULL;
  INSERT INTO production.readiness(printer_id,plate_id,owner_id,project_key,checker_id,idle_generation,configuration_revision,
      circuit_id,circuit_revision,tool_slot,checked_at,expires_at,snapshot,plate_revision,qualification_id,checklist)
    VALUES(p_printer,p_plate,pl.owner_id,pl.project_key,actor,p_idle,q.configuration_revision,p_circuit,p_circuit_revision,
      p_expected->>'slot',checked,checked+interval '15 minutes',p_expected,p_revision,p_qual,p_checks)
    RETURNING readiness_id INTO rid;
  RETURN jsonb_build_object('outcome','created','readiness_id',rid,'idle_generation',p_idle,'expires_at',checked+interval '15 minutes');
END $$;
-- The partial unique index permits one unresolved claim per physical station. Keep that
-- identity with the station lock even when a new owner's scoped view hides the old attempt.
UPDATE production.printer_guard g SET unsettled_claim=c.claim_id FROM production.execution_claim c
  WHERE c.printer_id=g.printer_id AND c.state<>'released';
CREATE FUNCTION production.track_station_claim() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_OP<>'INSERT' THEN
    UPDATE production.printer_guard SET unsettled_claim=NULL WHERE printer_id=OLD.printer_id AND unsettled_claim=OLD.claim_id;
  END IF;
  IF TG_OP<>'DELETE' AND NEW.state<>'released' THEN
    UPDATE production.printer_guard SET unsettled_claim=NEW.claim_id WHERE printer_id=NEW.printer_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'station guard required for execution claim' USING ERRCODE='23514'; END IF;
  END IF;
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION production.track_station_claim() FROM PUBLIC;
CREATE TRIGGER station_claim_guard AFTER INSERT OR DELETE OR UPDATE OF state,printer_id,claim_id ON production.execution_claim
  FOR EACH ROW EXECUTE FUNCTION production.track_station_claim();

CREATE FUNCTION api.production_maintenance(p_printer text,p_locked boolean,p_reason text,p_revision bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE p production.printer_profile%ROWTYPE; actor text; guard production.printer_guard%ROWTYPE;
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage',NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO p FROM production.printer_profile WHERE printer_id=p_printer FOR SHARE;
  actor:=ctx.production_readiness_actor('production.maintenance.manage',p.owner_id);
  IF p.printer_id IS NULL OR actor IS NULL THEN RETURN '{"outcome":"not_found"}'; END IF;
  INSERT INTO production.printer_guard(printer_id,generation) VALUES(p_printer,p.registry_generation) ON CONFLICT DO NOTHING;
  SELECT * INTO STRICT guard FROM production.printer_guard WHERE printer_id=p_printer FOR UPDATE;
  IF p_locked IS NULL AND p_revision IS NULL AND p_reason IS NULL THEN
    RETURN jsonb_build_object('outcome','ok','maintenance_locked',guard.maintenance_locked,'revision',guard.maintenance_revision);
  END IF;
  IF p_revision IS NULL OR p_locked IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512
    THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF p_revision IS DISTINCT FROM guard.maintenance_revision OR (NOT p_locked AND guard.unsettled_claim IS NOT NULL)
    THEN RETURN '{"outcome":"conflict"}'; END IF;
  UPDATE production.printer_guard SET maintenance_locked=p_locked,maintenance_revision=maintenance_revision+1,ready_snapshot=NULL,idle_epoch=idle_epoch+1
    WHERE printer_id=p_printer;
  UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE printer_id=p_printer
    AND consumed_at IS NULL AND invalidated_at IS NULL;
  INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
    VALUES('maintenance.changed',p.owner_id,p.project_id,p.pool_id,p_printer,clock_timestamp(),'manual_maintenance',
      gen_random_uuid()::text,jsonb_build_object('locked',p_locked,'actor',actor,'reason',p_reason,'revision',guard.maintenance_revision+1));
  RETURN jsonb_build_object('outcome','ok','maintenance_locked',p_locked,'revision',guard.maintenance_revision+1);
END $$;

-- Called inside the sender's admission transaction after the action-specific authorization,
-- fresh local anchor, inventory and policy checks. An aborted transaction restores the token.
CREATE FUNCTION production.consume_start_readiness(p_command uuid,p_ready uuid,p_epoch uuid) RETURNS boolean
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE r production.readiness%ROWTYPE; cmd production.command_intent%ROWTYPE; now_at timestamptz;
BEGIN
  SELECT * INTO r FROM production.readiness WHERE readiness_id=p_ready;
  SELECT * INTO cmd FROM production.command_intent WHERE command_id=p_command;
  IF r.readiness_id IS NULL OR cmd.action IS DISTINCT FROM 'start' THEN RETURN false; END IF;
  PERFORM production.lock_manual_guards(ARRAY[r.circuit_id],ARRAY[r.printer_id],r.plate_id,cmd.attempt_id,'[]',p_command);
  now_at:=clock_timestamp();
  UPDATE production.readiness u SET consumed_at=now_at
    FROM production.control c,production.printer_guard g,production.printer_profile p,
      production.profile_qualification q,production.attempt t,production.plate pl,production.job j,
      production.execution_claim l,production.command_intent i,production.command_outbox o
    WHERE u.readiness_id=p_ready AND u.checked_at<=now_at AND u.expires_at>now_at
      AND u.invalidated_at IS NULL AND u.consumed_at IS NULL AND u.checklist IS NOT NULL
      AND c.singleton AND c.admission_open AND NOT c.recovery_hold AND c.admission_epoch=p_epoch
      AND o.command_id=i.command_id AND i.command_id=p_command AND i.action='start' AND i.state='claimed'
      AND o.delivery_epoch=p_epoch AND o.send_admitted_at IS NULL AND o.lease_until>now_at
      AND t.attempt_id=i.attempt_id AND t.plate_id=u.plate_id AND t.printer_id=u.printer_id AND t.state='staged'
      AND l.claim_id=i.claim_id AND l.generation=i.claim_generation AND l.state='active' AND l.lease_until>now_at
      AND pl.plate_id=u.plate_id AND pl.revision=u.plate_revision AND pl.state='assigned'
      AND j.job_id=pl.job_id AND NOT j.recovery_held AND j.recovery_disposition IS DISTINCT FROM 'already_fulfilled'
      AND p.printer_id=u.printer_id AND p.owner_id=u.owner_id AND coalesce(p.project_id,'')=u.project_key
      AND q.qualification_id=u.qualification_id AND q.qualification_id=t.qualification_id AND q.printer_id=p.printer_id
      AND q.profile_revision=p.revision AND q.registration_generation=p.registry_generation
      AND q.configuration_digest=p.config_digest AND q.configuration_revision>=p.configuration_floor
      AND g.printer_id=p.printer_id AND NOT g.maintenance_locked AND g.generation=p.registry_generation
      AND g.idle_epoch=u.idle_generation AND g.ready_snapshot=u.snapshot
      AND g.ready_report BETWEEN now_at-interval '15 seconds' AND now_at
      AND g.ready_enrollment=coalesce((SELECT generation FROM production.endpoint_target_revision
        WHERE kind='physical' AND target_id=p.printer_id),0)
      AND EXISTS(SELECT FROM production.circuit_guard cg JOIN production.circuit_profile cp USING(circuit_id,revision)
        JOIN production.circuit_binding target USING(circuit_id,revision)
        JOIN production.circuit_binding member USING(circuit_id,revision)
        WHERE (cg.circuit_id,cg.revision)=(u.circuit_id,u.circuit_revision) AND target.active AND target.printer_id=p.printer_id
          AND cp.member_list_complete GROUP BY cp.usable_budget_w,cp.external_allowance_w
          HAVING count(*)=count(member.max_input_w) AND sum(member.max_input_w)+cp.external_allowance_w<=cp.usable_budget_w);
  RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION api.production_readiness_observe(text,bigint,uuid,bigint,text,timestamptz,jsonb,jsonb),
  api.production_confirm_readiness(text,uuid,bigint,uuid,bigint,jsonb,uuid,bigint,jsonb),
  api.production_maintenance(text,boolean,text,bigint),production.consume_start_readiness(uuid,uuid,uuid) FROM PUBLIC;
CREATE FUNCTION api.production_readiness_review(p_printer text,p_plate uuid) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE result jsonb;
BEGIN
  IF ctx.production_readiness_actor('production.fleet.ready',NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  SELECT jsonb_build_object('outcome','ok','plate_id',pl.plate_id,'plate_revision',pl.revision,
      'qualification_id',t.qualification_id,'idle_generation',g.idle_epoch,'snapshot',g.ready_snapshot,
      'circuit_id',b.circuit_id,'circuit_revision',b.revision) INTO result
    FROM production.plate pl JOIN production.attempt t USING(plate_id) JOIN production.printer_profile p USING(printer_id)
    JOIN production.printer_guard g ON g.printer_id=p.printer_id
    JOIN production.circuit_binding b ON b.printer_id=p.printer_id AND b.active
    JOIN production.circuit_guard cg ON (cg.circuit_id,cg.revision)=(b.circuit_id,b.revision)
    WHERE pl.plate_id=p_plate AND p.printer_id=p_printer AND t.state IN ('not_started','staging','staged')
      AND p.owner_id=pl.owner_id AND coalesce(p.project_id,'')=pl.project_key AND pl.state='assigned'
      AND ctx.production_readiness_actor('production.fleet.ready',pl.owner_id) IS NOT NULL
      AND g.ready_snapshot IS NOT NULL AND NOT g.maintenance_locked
      AND g.ready_report BETWEEN clock_timestamp()-interval '15 seconds' AND clock_timestamp();
  RETURN coalesce(result,'{"outcome":"not_found"}');
END $$;
REVOKE ALL ON FUNCTION api.production_readiness_review(text,uuid) FROM PUBLIC;
-- PM206's command acceptance calls this owner-only guard in the sealed human transaction.
-- The reviewed observation ID is the intervention target. A start checklist is never an input.
CREATE FUNCTION api.production_manual_control_eligible(p_action text,p_attempt uuid,p_revision bigint,
  p_observation uuid,p_confirm_intervention boolean,p_epoch uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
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
      AND gate.admission_open AND NOT gate.recovery_hold AND gate.admission_epoch=p_epoch
      AND (p_action='pause' AND a.state='running' AND NOT p_confirm_intervention
        OR p_action='cancel' AND NOT p_confirm_intervention
        OR p_action='resume' AND a.state='paused' AND p_confirm_intervention AND NOT j.recovery_held
          AND NOT EXISTS(SELECT FROM production.printer_guard g WHERE g.printer_id=p.printer_id AND g.maintenance_locked)))
$$;
REVOKE ALL ON FUNCTION api.production_manual_control_eligible(text,uuid,bigint,uuid,boolean,uuid) FROM PUBLIC;
