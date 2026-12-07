-- kind: expand
-- A reviewed load plan binds the exact executable and physical feed mapping to a selected authority.
CREATE TABLE production.material_load_review (
  review_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), qualification_id uuid NOT NULL REFERENCES production.profile_qualification,
  artifact_id uuid NOT NULL REFERENCES production.artifact, source_index integer NOT NULL CHECK(source_index>0),
  revision bigint NOT NULL CHECK(revision>0),authority_id text NOT NULL,authority_generation bigint NOT NULL CHECK(authority_generation>0),
  snapshot jsonb NOT NULL CHECK(jsonb_typeof(snapshot)='object'),channels jsonb NOT NULL CHECK(jsonb_typeof(channels)='array'
    AND jsonb_array_length(channels) BETWEEN 1 AND 32),requirements jsonb NOT NULL CHECK(jsonb_typeof(requirements)='object'),
  reviewer text NOT NULL CHECK(length(btrim(reviewer)) BETWEEN 1 AND 160), evidence text NOT NULL CHECK(length(btrim(evidence)) BETWEEN 1 AND 512),
  reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),valid_until timestamptz NOT NULL CHECK(valid_until>reviewed_at),
  UNIQUE(qualification_id,artifact_id,source_index,revision)
);
CREATE TRIGGER material_review_history BEFORE UPDATE OR DELETE ON production.material_load_review FOR EACH ROW
  EXECUTE FUNCTION production.keep_manual_evidence();
ALTER TABLE production.spool_guard ADD COLUMN observed_at timestamptz, ADD COLUMN stock_revision text,
  ADD COLUMN stock_generation bigint, ADD COLUMN stock jsonb;
ALTER TABLE production.material_reservation ADD COLUMN review_id uuid REFERENCES production.material_load_review,
  ADD COLUMN source_basis jsonb, ADD COLUMN circuit_id uuid, ADD COLUMN circuit_revision bigint,
  ADD FOREIGN KEY(circuit_id,circuit_revision) REFERENCES production.circuit_profile(circuit_id,revision) MATCH FULL;
CREATE UNIQUE INDEX production_reserved_channel ON production.material_reservation(attempt_id,channel) WHERE review_id IS NOT NULL;
CREATE INDEX production_committed_spool ON production.material_reservation(authority_id,spool_id,registration_marker)
  WHERE state IN ('held','uncertain');
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_assignment_actor(p_owner text) RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$ SELECT ctx.user_id() WHERE ctx.kind()='user'
  AND (p_owner IS NULL OR ctx.production_visible(p_owner)) AND ctx.has('production.assignment.manage',2::smallint) $$;
CREATE FUNCTION ctx.production_reservations(p_after uuid,p_limit integer) RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN ctx.production_usage_actor(false,NULL) IS NULL THEN '{"outcome":"denied"}'::jsonb ELSE
    jsonb_build_object('outcome','ok','items',coalesce((SELECT jsonb_agg(to_jsonb(rows) ORDER BY reservation_id) FROM
      (SELECT reservation_id,attempt_id,channel,reserved_g::text,reconciled_g::text,state FROM production.material_reservation m
       WHERE ctx.production_usage_actor(false,owner_id) IS NOT NULL AND ctx.production_scope_related('attempt',attempt_id)
         AND (p_after IS NULL OR reservation_id>p_after) ORDER BY reservation_id LIMIT greatest(1,least(p_limit,100))) rows),'[]'::jsonb)) END
$$;
REVOKE ALL ON FUNCTION ctx.production_assignment_actor(text),ctx.production_reservations(uuid,integer) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
-- Keep only aggregate commitments on the locked spool guard. Readers cannot enumerate foreign reservations.
ALTER TABLE production.spool_guard ADD COLUMN outstanding_g numeric NOT NULL DEFAULT 0 CHECK(outstanding_g>=0),
 ADD COLUMN uncertain_count bigint NOT NULL DEFAULT 0 CHECK(uncertain_count>=0);
UPDATE production.spool_guard s SET outstanding_g=t.grams,uncertain_count=t.uncertain FROM
 (SELECT authority_id,spool_id,registration_marker,sum(reserved_g-reconciled_g) grams,count(*) FILTER(WHERE state='uncertain') uncertain
  FROM production.material_reservation WHERE state IN ('held','uncertain') GROUP BY authority_id,spool_id,registration_marker) t
 WHERE (s.authority_id,s.spool_id,s.registration_marker)=(t.authority_id,t.spool_id,t.registration_marker);
CREATE FUNCTION production.track_reserved_mass() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF TG_OP<>'INSERT' AND OLD.state IN ('held','uncertain') THEN
   UPDATE production.spool_guard SET outstanding_g=outstanding_g-(OLD.reserved_g-OLD.reconciled_g),
     uncertain_count=uncertain_count-(OLD.state='uncertain')::integer
     WHERE (authority_id,spool_id,registration_marker)=(OLD.authority_id,OLD.spool_id,OLD.registration_marker);
 END IF;
 IF TG_OP<>'DELETE' AND NEW.state IN ('held','uncertain') THEN
   UPDATE production.spool_guard SET outstanding_g=outstanding_g+(NEW.reserved_g-NEW.reconciled_g),
     uncertain_count=uncertain_count+(NEW.state='uncertain')::integer
     WHERE (authority_id,spool_id,registration_marker)=(NEW.authority_id,NEW.spool_id,NEW.registration_marker);
 END IF;
 RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION production.track_reserved_mass() FROM PUBLIC;
CREATE TRIGGER reserved_mass AFTER INSERT OR UPDATE OR DELETE ON production.material_reservation FOR EACH ROW
 EXECUTE FUNCTION production.track_reserved_mass();
CREATE FUNCTION production.static_circuit(p_printer text,p_circuit uuid,p_revision bigint) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT coalesce((SELECT p.member_list_complete AND count(*)=count(b.max_input_w) AND p.external_allowance_w IS NOT NULL
   AND p.usable_budget_w IS NOT NULL AND sum(b.max_input_w)+p.external_allowance_w<=p.usable_budget_w
   AND count(*) FILTER(WHERE b.printer_id=p_printer AND b.active)=1 FROM production.circuit_guard g
   JOIN production.circuit_profile p USING(circuit_id,revision) JOIN production.circuit_binding b USING(circuit_id,revision)
   WHERE g.circuit_id=p_circuit AND g.revision=p_revision GROUP BY p.circuit_id,p.revision),false)
$$;
REVOKE ALL ON FUNCTION production.static_circuit(text,uuid,bigint) FROM PUBLIC;

-- A sample is read from the configured provider before entering this sealed transaction. Older observations never win.
CREATE FUNCTION api.production_observe_stock(p_authority text,p_generation bigint,p_spool text,p_marker text,
 p_started timestamptz,p_revision text,p_stock jsonb) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
DECLARE prev production.spool_guard%ROWTYPE; new_lower numeric; prior_lower numeric; proven numeric; at_time timestamptz;
  prior_stock jsonb; prior_observed timestamptz; stored_stock jsonb;
BEGIN
 IF ctx.task() IS DISTINCT FROM 'production_cost_capture' THEN RETURN false; END IF;
 PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
 IF NOT EXISTS(SELECT 1 FROM production.inventory_authority WHERE singleton AND verified AND authority_id=p_authority AND generation=p_generation)
   OR p_spool !~ '^[1-9][0-9]{0,17}$' OR coalesce(length(p_marker),0) NOT BETWEEN 1 AND 256 OR p_revision !~ '^[0-9a-f]{64}$'
   OR p_started IS NULL OR p_started NOT BETWEEN clock_timestamp()-interval '15 seconds' AND clock_timestamp()
   OR p_stock IS NULL OR jsonb_typeof(p_stock)<>'object' OR pg_column_size(p_stock)>16384 THEN RETURN false; END IF;
 INSERT INTO production.spool_guard(authority_id,spool_id,registration_marker) VALUES(p_authority,p_spool,p_marker) ON CONFLICT DO NOTHING;
 SELECT * INTO prev FROM production.spool_guard WHERE authority_id=p_authority AND spool_id=p_spool AND registration_marker=p_marker FOR UPDATE;
 IF prev.observed_at IS NOT NULL AND prev.observed_at>=p_started THEN RETURN false; END IF;
 IF p_stock->>'lower_g' IS NOT NULL AND (p_stock->>'lower_g') !~ '^[0-9]+(\.[0-9]+)?$' THEN
   RAISE EXCEPTION 'invalid_stock_payload';
 END IF;
 new_lower:=(p_stock->>'lower_g')::numeric;
 IF prev.stock->>'lower_g' IS NOT NULL THEN
   prior_stock:=prev.stock-'_last_valid'-'_last_valid_at';
   prior_lower:=(prior_stock->>'lower_g')::numeric;
   prior_observed:=prev.observed_at;
 ELSIF prev.stock ? '_last_valid' THEN
   prior_stock:=prev.stock->'_last_valid';
   prior_lower:=(prior_stock->>'lower_g')::numeric;
   prior_observed:=(prev.stock->>'_last_valid_at')::timestamptz;
 END IF;
 IF new_lower IS NOT NULL AND (new_lower NOT BETWEEN 0 AND 1e12 OR trunc(new_lower,3)<>new_lower) THEN RETURN false; END IF;
 IF prev.stock_revision IS DISTINCT FROM p_revision OR new_lower IS NULL THEN
   -- Only an exact terminal writer receipt can settle the debit; matching a delta in isolation proves nothing.
   SELECT sum(i.consumed_g) INTO proven FROM production.usage_input i JOIN production.usage_link l USING(usage_id)
     JOIN production.usage_source s USING(evidence_id) WHERE s.authority_id=p_authority AND s.authority_generation=p_generation
       AND s.spool_id=p_spool AND s.registration_marker=p_marker AND s.status='writer_confirmed'
       AND s.observed_at>=coalesce(prior_observed,prev.observed_at) AND s.observed_at<=p_started AND NOT EXISTS(
         SELECT 1 FROM production.usage_input corr WHERE corr.correction_of=i.usage_id)
       AND EXISTS(SELECT 1 FROM production.material_reservation r WHERE r.attempt_id=i.attempt_id
         AND (r.authority_id,r.spool_id,r.registration_marker,r.authority_generation)=(p_authority,p_spool,p_marker,p_generation)
         AND r.state IN ('held','uncertain'));
   IF new_lower IS NOT NULL AND proven>0 AND prior_lower-new_lower=proven
      AND (prior_stock-'lower_g'-'basis'-'source_update')=(p_stock-'lower_g'-'basis'-'source_update') THEN
     UPDATE production.material_reservation r SET state='consumed' WHERE (authority_id,spool_id,registration_marker,authority_generation)
       =(p_authority,p_spool,p_marker,p_generation) AND state IN ('held','uncertain') AND EXISTS(SELECT 1 FROM production.usage_link l
       JOIN production.usage_source s USING(evidence_id) WHERE l.attempt_id=r.attempt_id AND s.status='writer_confirmed'
       AND (s.authority_id,s.spool_id,s.registration_marker,s.authority_generation)=(p_authority,p_spool,p_marker,p_generation)
       AND s.observed_at BETWEEN coalesce(prior_observed,prev.observed_at) AND p_started);
   ELSIF prev.stock_revision IS NOT NULL OR new_lower IS NULL THEN
     UPDATE production.material_reservation SET state='uncertain' WHERE authority_id=p_authority AND spool_id=p_spool
       AND registration_marker=p_marker AND state='held';
   END IF;
 END IF;
 IF new_lower IS NULL AND prior_stock IS NOT NULL THEN
   stored_stock:=p_stock||jsonb_build_object('_last_valid',prior_stock,'_last_valid_at',prior_observed);
 ELSE
   stored_stock:=p_stock;
 END IF;
 UPDATE production.spool_guard SET observed_at=p_started,stock_revision=p_revision,stock_generation=p_generation,stock=stored_stock
   WHERE authority_id=p_authority AND spool_id=p_spool AND registration_marker=p_marker;
 RETURN true;
END $$;
REVOKE ALL ON FUNCTION api.production_observe_stock(text,bigint,text,text,timestamptz,text,jsonb) FROM PUBLIC;
CREATE FUNCTION api.production_assignment_plan(p_plate uuid,p_printer text,p_qualification uuid,p_approval uuid,p_attempt uuid,p_revision bigint)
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
 IF NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND admission_open AND NOT recovery_hold) OR j.recovery_held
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
REVOKE ALL ON FUNCTION api.production_assignment_plan(uuid,text,uuid,uuid,uuid,bigint) FROM PUBLIC;

-- These transitions are reachable only from the typed operations below, which hold the complete guard set.
CREATE FUNCTION production.assignment_fact(machine_name text,subject uuid,old_state text,new_state text,
 next_revision bigint,actor_id text,facts text[],evidence jsonb) RETURNS void LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF NOT ((machine_name='plate' AND (old_state,new_state) IN (('queued','assigned'),('assigned','queued')))
     OR (machine_name='attempt' AND old_state='allocated' AND new_state='not_started'))
    OR NOT production.edge_matches(machine_name,old_state,new_state,facts) THEN RAISE check_violation; END IF;
 INSERT INTO production.lifecycle_fact(machine,subject_id,from_state,to_state,revision,actor,evidence)
   VALUES(machine_name,subject,old_state,new_state,next_revision,actor_id,jsonb_build_object('facts',facts,'source',evidence));
END $$;
REVOKE ALL ON FUNCTION production.assignment_fact(text,uuid,text,text,bigint,text,text[],jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_assign_plate(p_plate uuid,p_printer text,p_qual uuid,p_approval uuid,p_attempt uuid,p_revision bigint,
 p_review uuid,p_circuit uuid,p_circuit_revision bigint,p_epoch uuid,p_sources jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE plan jsonb; pl production.plate%ROWTYPE; j production.job%ROWTYPE; load production.material_load_review%ROWTYPE;
 q production.profile_qualification%ROWTYPE; entry jsonb; requirements jsonb; channel jsonb; guard production.spool_guard%ROWTYPE;
 requirements_g numeric; by_spool jsonb:='{}'; allocations jsonb:='[]'; keys jsonb; basis jsonb; item record; now_at timestamptz;
 actor text; claim uuid; rates jsonb; rc int;
BEGIN
 IF ctx.production_assignment_actor(NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
 PERFORM 1 FROM production.control WHERE singleton AND admission_open AND NOT recovery_hold AND admission_epoch=p_epoch FOR UPDATE;
 IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
 SELECT * INTO load FROM production.material_load_review WHERE review_id=p_review;
 IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"mapping_required"}'; END IF;
 SELECT jsonb_agg(jsonb_build_object('authority_id',load.authority_id,'spool_id',v->>'spool_id','registration_marker',v->>'marker'))
   INTO keys FROM jsonb_array_elements(load.channels) v;
 PERFORM production.lock_manual_guards(ARRAY[p_circuit],ARRAY[p_printer],p_plate,p_attempt,keys,NULL);
 plan:=api.production_assignment_plan(p_plate,p_printer,p_qual,p_approval,p_attempt,p_revision);
 IF plan->>'outcome'<>'ok' THEN RETURN plan; END IF;
 IF (plan->>'review')::uuid<>p_review OR (plan->>'circuit')::uuid<>p_circuit OR (plan->>'circuit_revision')::bigint<>p_circuit_revision
   THEN RETURN '{"outcome":"conflict"}'; END IF;
 SELECT * INTO STRICT pl FROM production.plate WHERE plate_id=p_plate;
 SELECT * INTO STRICT j FROM production.job WHERE job_id=pl.job_id;
 SELECT * INTO STRICT q FROM production.profile_qualification WHERE qualification_id=p_qual;
 actor:=ctx.production_assignment_actor(pl.owner_id); now_at:=clock_timestamp();
 IF EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id=p_attempt OR (plate_id=p_plate AND state NOT IN ('completed','failed','cancelled')))
    THEN RETURN '{"outcome":"conflict"}'; END IF;
 SELECT v->'material_channels' INTO requirements FROM jsonb_array_elements(j.request_payload->'plates') v WHERE (v->>'plate_index')::int=pl.source_index;
 IF jsonb_typeof(requirements) IS DISTINCT FROM 'array' OR jsonb_array_length(requirements)<>jsonb_array_length(load.channels)
   THEN RETURN '{"outcome":"held","reason_code":"material_unavailable"}'; END IF;
 FOR channel IN SELECT value FROM jsonb_array_elements(requirements) LOOP
   SELECT value INTO entry FROM jsonb_array_elements(load.channels) WHERE value->'channel'=channel->'channel';
   IF entry IS NULL OR channel->>'material' IS NULL OR jsonb_typeof(channel->'estimated_print_g') IS DISTINCT FROM 'number'
      OR jsonb_typeof(channel->'estimated_purge_g') IS DISTINCT FROM 'number' THEN RETURN '{"outcome":"held","reason_code":"mapping_required"}'; END IF;
   SELECT * INTO guard FROM production.spool_guard WHERE authority_id=load.authority_id AND spool_id=entry->>'spool_id'
     AND registration_marker=entry->>'marker';
   IF NOT FOUND OR guard.stock_generation IS DISTINCT FROM load.authority_generation OR guard.observed_at IS NULL
      OR guard.observed_at NOT BETWEEN now_at-interval '15 seconds' AND now_at
      OR guard.stock_revision IS DISTINCT FROM (p_sources->>guard.spool_id)
      OR guard.stock->>'lower_g' IS NULL OR guard.stock->>'location' IS DISTINCT FROM entry->>'location'
      OR guard.stock->>'material' IS DISTINCT FROM channel->>'material'
      OR (channel ? 'color' AND (channel->>'color' IS DISTINCT FROM entry->>'color'
           OR (entry->>'color_hex' IS NOT NULL AND guard.stock->>'color_hex' IS DISTINCT FROM entry->>'color_hex')))
      OR (channel ? 'color_hex' AND (
           upper(ltrim(coalesce(channel->>'color_hex',''), '#')) IS DISTINCT FROM guard.stock->>'color_hex'
           OR (entry->>'color_hex' IS NOT NULL AND upper(ltrim(coalesce(channel->>'color_hex',''), '#')) IS DISTINCT FROM entry->>'color_hex')))
      THEN RETURN '{"outcome":"held","reason_code":"material_unavailable"}'; END IF;
   IF (channel->>'estimated_print_g')::numeric<0 OR (channel->>'estimated_purge_g')::numeric<0
      THEN RETURN '{"outcome":"held","reason_code":"material_unavailable"}'; END IF;
   requirements_g:=(channel->>'estimated_print_g')::numeric+(channel->>'estimated_purge_g')::numeric;
   IF requirements_g<=0 THEN RETURN '{"outcome":"held","reason_code":"material_unavailable"}'; END IF;
   requirements_g:=ceil(greatest(requirements_g*1.10,requirements_g+10)*1000)/1000;
   by_spool:=jsonb_set(by_spool,ARRAY[guard.spool_id],to_jsonb(coalesce((by_spool->>guard.spool_id)::numeric,0)+requirements_g));
   allocations:=allocations||jsonb_build_array(jsonb_build_object('channel',channel->'channel','spool_id',guard.spool_id,'marker',guard.registration_marker,
     'lower',guard.stock->'lower_g','grams',requirements_g,'revision',guard.stock_revision,'basis',guard.stock->'basis'));
 END LOOP;
 FOR item IN SELECT key,value FROM jsonb_each_text(by_spool) ORDER BY key LOOP
   SELECT * INTO STRICT guard FROM production.spool_guard WHERE authority_id=load.authority_id AND spool_id=item.key
     AND registration_marker=(SELECT v->>'marker' FROM jsonb_array_elements(allocations) v WHERE v->>'spool_id'=item.key LIMIT 1);
   IF guard.uncertain_count>0 OR (guard.stock->>'lower_g')::numeric-guard.outstanding_g<item.value::numeric THEN RETURN '{"outcome":"held","reason_code":"material_shortage"}'; END IF;
 END LOOP;
 -- All denials are above this point. Any later constraint failure rolls back the complete decision.
 PERFORM production.assignment_fact('plate',p_plate,'queued','assigned',pl.revision+1,actor,
   ARRAY['current_actor_authorized','preflight_valid','claim_and_commitments_valid','no_recovery_hold'],
   jsonb_build_object('attempt_id',p_attempt,'load_review',p_review,'circuit_revision',p_circuit_revision));
 UPDATE production.plate SET state='assigned',revision=revision+1 WHERE plate_id=p_plate;
 basis:=allocations->0->'basis';
 INSERT INTO production.cost_basis_snapshot(attempt_id,plate_id,owner_id,project_key,captured_at,effective_at,authority_id,
    source_spool_id,registration_marker,source_revision,source_price,source_unit,priced_grams,currency,missing_reason,usage_input_id,
    rate_evidence,currency_revision,retain_until) VALUES(p_attempt,p_plate,pl.owner_id,pl.project_key,now_at,(basis->>'effective_at')::timestamptz,
    load.authority_id,allocations->0->>'spool_id',allocations->0->>'marker',basis->>'source_revision',(basis->>'price')::numeric,
    basis->>'unit',(basis->>'priced_grams')::numeric,basis->>'currency',basis->>'missing_reason',basis->>'usage_input_id',basis->'rates',
    basis->>'currency_revision',now_at+interval '13 months');
 INSERT INTO production.attempt(attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,printer_id,qualification_id,
   configuration_digest,configuration_revision) VALUES(p_attempt,p_plate,pl.artifact_id,p_approval,pl.owner_id,pl.project_key,p_printer,
   p_qual,q.configuration_digest,q.configuration_revision);
 INSERT INTO production.execution_claim(attempt_id,printer_id,generation,lease_owner,lease_until,state)
   VALUES(p_attempt,p_printer,q.registration_generation,actor,least(load.valid_until,now_at+interval '15 minutes'),'active') RETURNING claim_id INTO claim;
 FOR entry IN SELECT value FROM jsonb_array_elements(allocations) LOOP
   INSERT INTO production.material_reservation(attempt_id,owner_id,project_key,channel,authority_id,spool_id,registration_marker,
     authority_generation,mapping_revision,source_revision,remaining_lower_g,reserved_g,expires_at,state,review_id,source_basis,circuit_id,circuit_revision)
     VALUES(p_attempt,pl.owner_id,pl.project_key,(entry->>'channel')::int,load.authority_id,entry->>'spool_id',entry->>'marker',
       load.authority_generation,load.revision,entry->>'revision',(entry->>'lower')::numeric,(entry->>'grams')::numeric,
       least(load.valid_until,now_at+interval '15 minutes'),'held',p_review,entry->'basis',p_circuit,p_circuit_revision);
 END LOOP;
 INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload)
   VALUES('attempt.state_changed',pl.owner_id,nullif(pl.project_key,''),p_printer,now_at,'manual_prepare',p_attempt::text,
     jsonb_build_object('attempt_id',p_attempt,'state','not_started')),
   ('reservation.changed',pl.owner_id,nullif(pl.project_key,''),p_printer,now_at,'job_plate',p_plate::text||'/'||(pl.revision+1)::text,
     jsonb_build_object('plate_id',p_plate,'attempt_id',p_attempt,'state','assigned'));
 RETURN jsonb_build_object('outcome','ok','attempt_id',p_attempt,'claim_id',claim,'plate_id',p_plate,'revision',pl.revision+1);
END $$;
REVOKE ALL ON FUNCTION api.production_assign_plate(uuid,text,uuid,uuid,uuid,bigint,uuid,uuid,bigint,uuid,jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_unassign_plate(p_plate uuid,p_attempt uuid,p_revision bigint,p_reason text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE pl production.plate%ROWTYPE; a production.attempt%ROWTYPE; actor text; keys jsonb; circuits uuid[]; evidence jsonb;
BEGIN
 IF ctx.production_assignment_actor(NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
 SELECT * INTO pl FROM production.plate WHERE plate_id=p_plate;
 SELECT * INTO a FROM production.attempt WHERE attempt_id=p_attempt AND plate_id=p_plate;
 actor:=ctx.production_assignment_actor(pl.owner_id);
 IF pl.plate_id IS NULL OR a.attempt_id IS NULL OR actor IS NULL THEN RETURN '{"outcome":"not_found"}'; END IF;
 IF coalesce(length(btrim(p_reason)),0) NOT BETWEEN 1 AND 512 THEN RETURN '{"outcome":"invalid"}'; END IF;
 PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
 SELECT array_agg(DISTINCT circuit_id),jsonb_agg(jsonb_build_object('authority_id',authority_id,'spool_id',spool_id,'registration_marker',registration_marker))
   INTO circuits,keys FROM production.material_reservation WHERE attempt_id=p_attempt;
 PERFORM production.lock_manual_guards(circuits,ARRAY[a.printer_id],p_plate,p_attempt,keys,NULL);
 SELECT * INTO STRICT pl FROM production.plate WHERE plate_id=p_plate;
 SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id=p_attempt;
 IF pl.state='queued' AND a.no_start_proven THEN RETURN jsonb_build_object('outcome','existing','attempt_id',p_attempt,'plate_id',p_plate,'revision',pl.revision); END IF;
 IF pl.state<>'assigned' OR pl.revision<>p_revision OR a.state<>'not_started' OR a.no_start_proven OR EXISTS(
    SELECT 1 FROM production.command_intent WHERE attempt_id=p_attempt) OR EXISTS(SELECT 1 FROM production.material_reservation
    WHERE attempt_id=p_attempt AND state<>'held') OR NOT EXISTS(SELECT 1 FROM production.execution_claim WHERE attempt_id=p_attempt AND state='active')
   THEN RETURN '{"outcome":"conflict"}'; END IF;
 evidence:=jsonb_build_object('attempt_id',p_attempt,'reason',p_reason);
 PERFORM production.assignment_fact('attempt',p_attempt,'allocated','not_started',a.revision+1,actor,
   ARRAY['prestart_withdrawal_authorized','no_start_admission_proven'],evidence);
 UPDATE production.attempt SET state='cancelled',no_start_proven=true,previous_known_state='allocated',revision=revision+1 WHERE attempt_id=p_attempt;
 UPDATE production.execution_claim SET state='released' WHERE attempt_id=p_attempt AND state='active';
 UPDATE production.material_reservation SET state='released' WHERE attempt_id=p_attempt AND state='held';
 UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE plate_id=p_plate AND invalidated_at IS NULL AND consumed_at IS NULL;
 PERFORM production.assignment_fact('plate',p_plate,'assigned','queued',pl.revision+1,actor,
   ARRAY['current_actor_authorized','safe_prestart_release','commitments_released_or_reviewed'],evidence);
 UPDATE production.plate SET state='queued',revision=revision+1 WHERE plate_id=p_plate;
 INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload)
   VALUES('reservation.changed',pl.owner_id,nullif(pl.project_key,''),a.printer_id,clock_timestamp(),'job_plate',
     p_plate::text||'/'||(pl.revision+1)::text,jsonb_build_object('plate_id',p_plate,'state','queued','attempt_id',p_attempt));
 RETURN jsonb_build_object('outcome','ok','attempt_id',p_attempt,'plate_id',p_plate,'revision',pl.revision+1);
END $$;
REVOKE ALL ON FUNCTION api.production_unassign_plate(uuid,uuid,bigint,text) FROM PUBLIC;
