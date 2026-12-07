-- kind: expand
CREATE TABLE production.inventory_authority (
  singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),authority_id text NOT NULL CHECK(length(authority_id)=64),
  backend text NOT NULL CHECK(backend IN ('spoolman','native')),generation bigint NOT NULL CHECK(generation>0),
  snapshot_digest text NOT NULL CHECK(length(snapshot_digest)=64),reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  verified boolean NOT NULL DEFAULT true
);
CREATE TABLE production.inventory_epoch_review (
  generation bigint PRIMARY KEY CHECK(generation>0), previous_authority text,authority_id text NOT NULL CHECK(length(authority_id)=64),
  backend text NOT NULL CHECK(backend IN ('spoolman','native')),snapshot_digest text NOT NULL CHECK(length(snapshot_digest)=64),
  reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),writer_trust text NOT NULL,
  ca_fingerprint text, custody_reference text, CHECK((backend='spoolman' AND writer_trust='source_writer'
    AND ca_fingerprint IS NULL AND custody_reference IS NULL) OR (backend='native' AND writer_trust='dedicated_ca_all_spools'
    AND ca_fingerprint IS NOT NULL AND ca_fingerprint ~ '^[0-9a-f]{64}$' AND custody_reference IS NOT NULL
    AND length(btrim(custody_reference)) BETWEEN 1 AND 256))
);
CREATE TRIGGER inventory_review_history BEFORE UPDATE OR DELETE ON production.inventory_epoch_review
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TABLE production.usage_source (
  evidence_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),owner_id text NOT NULL,project_key text NOT NULL,pool_id text,
  printer_id text NOT NULL,registry_generation bigint NOT NULL,enrollment bigint NOT NULL,event_epoch uuid NOT NULL,
  family text NOT NULL,source_id text NOT NULL,source_run text,source_revision text NOT NULL CHECK(length(source_revision)=64),
  observed_at timestamptz NOT NULL,recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  authority_id text,authority_generation bigint,spool_id text,registration_marker text,reported_g numeric(18,3) CHECK(reported_g>=0),
  status text NOT NULL CHECK(status IN ('writer_confirmed','reported_estimate','unknown','undone','identity_mismatch','unverified')),
  UNIQUE(owner_id,printer_id,registry_generation,enrollment,family,source_id,source_revision,status),
  UNIQUE(evidence_id,owner_id,project_key)
);
CREATE TABLE production.usage_link (
  evidence_id uuid PRIMARY KEY,attempt_id uuid NOT NULL,owner_id text NOT NULL,project_key text NOT NULL,
  usage_id uuid NOT NULL UNIQUE REFERENCES production.usage_input(usage_id),reviewer text,reason text,
  CHECK((reviewer IS NULL)=(reason IS NULL)),recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY(evidence_id,owner_id,project_key) REFERENCES production.usage_source(evidence_id,owner_id,project_key),
  FOREIGN KEY(attempt_id,owner_id,project_key) REFERENCES production.attempt(attempt_id,owner_id,project_key)
);
CREATE TRIGGER usage_source_history BEFORE UPDATE OR DELETE ON production.usage_source
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER usage_link_history BEFORE UPDATE OR DELETE ON production.usage_link
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_usage_actor(p_write boolean,p_owner text) RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.user_id() WHERE ctx.kind()='user' AND (p_owner IS NULL OR ctx.production_visible(p_owner))
    AND CASE WHEN p_write THEN ctx.has('production.reservations.resolve',2::smallint)
        ELSE ctx.has('production.reservations.view',1::smallint) END
$$;
REVOKE ALL ON FUNCTION ctx.production_usage_actor(boolean,text) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION production.link_usage(p_id uuid,p_attempt uuid,p_reviewer text,p_reason text) RETURNS text
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE e production.usage_source%ROWTYPE; a production.attempt%ROWTYPE; k text; u uuid; previous production.usage_input%ROWTYPE;
  moment timestamptz:=clock_timestamp(); basis numeric; missing text; linked production.usage_link%ROWTYPE;
BEGIN
  SELECT * INTO e FROM production.usage_source WHERE evidence_id=p_id;
  IF NOT FOUND THEN RETURN 'not_found'; END IF;
  SELECT * INTO linked FROM production.usage_link WHERE evidence_id=p_id;
  IF FOUND THEN RETURN CASE WHEN linked.attempt_id=p_attempt THEN 'existing' ELSE 'conflict' END; END IF;
  SELECT * INTO a FROM production.attempt WHERE attempt_id=p_attempt AND owner_id=e.owner_id AND project_key=e.project_key
    AND printer_id=e.printer_id;
  IF NOT FOUND THEN RETURN 'not_found'; END IF;
  IF e.status NOT IN ('writer_confirmed','reported_estimate','undone') OR NOT EXISTS(SELECT 1 FROM production.inventory_authority ia
    WHERE ia.verified AND ia.authority_id=e.authority_id AND ia.generation=e.authority_generation) THEN RETURN 'conflict'; END IF;
  IF NOT EXISTS(SELECT 1 FROM production.cost_basis_snapshot b WHERE b.attempt_id=p_attempt
      AND b.authority_id=e.authority_id AND b.source_spool_id=e.spool_id AND b.registration_marker=e.registration_marker
      AND e.authority_generation=(SELECT review.generation FROM production.inventory_epoch_review review
        WHERE review.reviewed_at<=b.captured_at ORDER BY review.generation DESC LIMIT 1))
    AND NOT EXISTS(SELECT 1 FROM production.material_reservation r WHERE r.attempt_id=p_attempt AND r.authority_id=e.authority_id
      AND r.authority_generation=e.authority_generation AND r.spool_id=e.spool_id AND r.registration_marker=e.registration_marker)
    THEN RETURN 'conflict'; END IF;
  IF p_reviewer IS NOT NULL AND NOT EXISTS(SELECT 1 FROM production.run_observation terminal
      WHERE terminal.attempt_id=p_attempt AND terminal.observed_state IN ('completed','failed','cancelled')
        AND terminal.event_epoch=e.event_epoch AND terminal.enrollment=e.enrollment
        AND abs(extract(epoch FROM terminal.occurred_at-e.observed_at))<=300)
    THEN RETURN 'conflict'; END IF;
  IF NOT EXISTS(SELECT 1 FROM production.run_observation o WHERE o.attempt_id=p_attempt AND o.generation=e.registry_generation
      AND o.event_epoch=e.event_epoch AND o.enrollment=e.enrollment AND o.observed_state IN ('completed','failed','cancelled')
      AND o.identity_proof IN ('correlated_run','reconciled_run') AND (p_reviewer IS NOT NULL OR o.run_identity=e.source_run))
    THEN RETURN 'conflict'; END IF;
  k:=encode(sha256(convert_to(jsonb_build_array(e.printer_id,e.registry_generation,e.enrollment,e.family,e.source_id)::text,'UTF8')),'hex');
  SELECT i.* INTO previous FROM production.usage_input i WHERE i.authority_id=e.authority_id AND i.source_key=k
    AND NOT EXISTS(SELECT 1 FROM production.usage_input child WHERE child.correction_of=i.usage_id);
  IF FOUND AND (previous.attempt_id<>p_attempt OR p_reviewer IS NULL OR previous.observed_at<>e.observed_at
      OR previous.source_revision=e.source_revision) THEN RETURN 'conflict'; END IF;
  IF e.status='writer_confirmed' THEN basis:=e.reported_g;
  ELSE missing:=CASE WHEN e.status='undone' THEN 'source_undone' ELSE 'moonraker_reported_estimate' END; END IF;
  INSERT INTO production.usage_input(attempt_id,owner_id,project_key,authority_id,source_key,source_revision,observed_at,recorded_at,
    consumed_g,missing_reason,correction_of,reviewer_id,reason,provisional_until,retain_until)
    VALUES(a.attempt_id,a.owner_id,a.project_key,e.authority_id,k,e.source_revision,e.observed_at,moment,basis,missing,
      previous.usage_id,p_reviewer,p_reason,e.observed_at+interval '7 days',moment+interval '13 months') RETURNING usage_id INTO u;
  INSERT INTO production.usage_link(evidence_id,attempt_id,owner_id,project_key,usage_id,reviewer,reason)
    VALUES(p_id,p_attempt,a.owner_id,a.project_key,u,p_reviewer,p_reason);
  INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
    VALUES('usage.linked',e.owner_id,e.project_key,e.pool_id,e.printer_id,moment,'managed_usage',p_id::text,
      jsonb_build_object('attempt_id',p_attempt,'evidence_id',p_id,'basis',e.status));
  RETURN 'ok';
END $$;
REVOKE ALL ON FUNCTION production.link_usage(uuid,uuid,text,text) FROM PUBLIC;

CREATE FUNCTION api.production_import_usage(p_printer text,p_generation bigint,p_epoch uuid,p_enrollment bigint,p_family text,p_data jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE p production.printer_profile%ROWTYPE; r production.usage_receipt%ROWTYPE; ia production.inventory_authority%ROWTYPE;
  id uuid; source_epoch production.inventory_epoch_review%ROWTYPE; matches uuid[]; st text; inserted boolean;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_ingest' THEN RETURN 'denied'; END IF;
  PERFORM 1 FROM production.control WHERE singleton AND event_epoch=p_epoch FOR UPDATE;
  IF NOT FOUND THEN RETURN 'stale'; END IF;
  SELECT * INTO p FROM production.printer_profile WHERE printer_id=p_printer AND registry_generation=p_generation;
  IF NOT FOUND OR NOT EXISTS(SELECT 1 FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=p_printer
    AND generation=p_enrollment) THEN RETURN 'stale'; END IF;
  SELECT * INTO r FROM production.usage_receipt WHERE owner_id=p.owner_id AND printer_id=p_printer
    AND registry_generation=p_generation AND family=p_family AND source_id=p_data->>'id';
  IF NOT FOUND OR r.source_run IS DISTINCT FROM p_data->>'run' OR
      r.happened_at IS DISTINCT FROM to_timestamp((p_data->>'at')::double precision)
      OR NOT EXISTS(SELECT 1 FROM production.endpoint_target_revision WHERE kind='physical' AND target_id=p_printer
      AND changed_at<=r.happened_at) THEN RETURN 'unresolved'; END IF;
  -- A replay of the same immutable source revision cannot downgrade or dispute an already linked fact.
  IF EXISTS(SELECT 1 FROM production.usage_source e JOIN production.usage_link l USING(evidence_id)
      WHERE e.owner_id=p.owner_id AND e.printer_id=p_printer AND e.registry_generation=p_generation
      AND e.enrollment=p_enrollment AND e.family=p_family AND e.source_id=r.source_id AND e.source_revision=p_data->>'revision')
    THEN RETURN 'linked'; END IF;
  SELECT * INTO source_epoch FROM production.inventory_epoch_review WHERE reviewed_at<=r.happened_at ORDER BY generation DESC LIMIT 1;
  SELECT * INTO ia FROM production.inventory_authority WHERE singleton;
  st:=p_data->>'status';
  IF source_epoch.authority_id IS DISTINCT FROM p_data->>'authority' OR ia.generation IS DISTINCT FROM source_epoch.generation
      OR (p_family='bambu' AND EXISTS(SELECT 1 FROM production.inventory_epoch_review n WHERE n.generation>source_epoch.generation
            AND n.reviewed_at<r.happened_at+interval '1 second')) THEN st:='unverified'; END IF;
  IF ia.authority_id IS NULL OR NOT ia.verified OR ia.authority_id IS DISTINCT FROM p_data->>'authority'
    OR ia.generation IS DISTINCT FROM (p_data->>'generation')::bigint THEN st:='unverified'; END IF;
  IF st='unverified' AND EXISTS(SELECT 1 FROM production.usage_source e WHERE e.owner_id=p.owner_id AND e.printer_id=p_printer
      AND e.registry_generation=p_generation AND e.enrollment=p_enrollment AND e.family=p_family AND e.source_id=r.source_id
      AND e.source_revision=p_data->>'revision') THEN RETURN 'unresolved'; END IF;
  INSERT INTO production.usage_source(owner_id,project_key,pool_id,printer_id,registry_generation,enrollment,event_epoch,
    family,source_id,source_run,source_revision,observed_at,authority_id,authority_generation,spool_id,registration_marker,reported_g,status)
    VALUES(p.owner_id,coalesce(p.project_id,''),p.pool_id,p_printer,p_generation,p_enrollment,p_epoch,p_family,r.source_id,r.source_run,
      p_data->>'revision',r.happened_at,p_data->>'authority',source_epoch.generation,p_data->>'spool',p_data->>'marker',(p_data->>'grams')::numeric,st)
    ON CONFLICT DO NOTHING RETURNING evidence_id INTO id;
  inserted:=FOUND;
  IF NOT inserted THEN SELECT evidence_id INTO id FROM production.usage_source WHERE owner_id=p.owner_id AND printer_id=p_printer
    AND registry_generation=p_generation AND enrollment=p_enrollment AND family=p_family AND source_id=r.source_id
    AND source_revision=p_data->>'revision' AND status=st; END IF;
  SELECT array_agg(DISTINCT o.attempt_id) INTO matches FROM production.run_observation o WHERE o.printer_id=p_printer
    AND o.event_epoch=p_epoch AND o.enrollment=p_enrollment AND o.generation=p_generation AND o.run_identity=r.source_run
    AND o.observed_state IN ('completed','failed','cancelled') AND o.identity_proof IN ('correlated_run','reconciled_run');
  IF cardinality(matches)=1 THEN
    IF production.link_usage(id,matches[1],NULL,NULL) IN ('ok','existing') THEN RETURN 'linked'; END IF;
  END IF;
  IF inserted THEN INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
    VALUES('usage.disputed',p.owner_id,p.project_id,p.pool_id,p_printer,clock_timestamp(),'usage_review',id::text,
      jsonb_build_object('evidence_id',id,'status',st)); END IF;
  RETURN 'unresolved';
END $$;
CREATE FUNCTION api.production_usage_authority() RETURNS TABLE(authority_id text,generation bigint) LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$ SELECT a.authority_id,a.generation FROM production.inventory_authority a
  WHERE a.singleton AND a.verified AND ctx.task()='production_ingest' $$;
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_usage_page(p_after uuid,p_limit integer) RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN ctx.production_usage_actor(false,NULL) IS NULL THEN jsonb_build_object('outcome','denied')
    ELSE jsonb_build_object('outcome','ok','items',coalesce((SELECT jsonb_agg(to_jsonb(rows) ORDER BY rows.evidence_id) FROM
    (SELECT e.evidence_id,e.source_id,e.family,e.printer_id,e.status,e.observed_at,e.reported_g,e.spool_id FROM production.usage_source e
      WHERE ctx.production_usage_actor(false,e.owner_id) IS NOT NULL AND ctx.production_scope_match(e.owner_id,e.project_key,e.pool_id)
      AND (p_after IS NULL OR e.evidence_id>p_after) AND NOT EXISTS(
        SELECT 1 FROM production.usage_source resolved JOIN production.usage_link l USING(evidence_id)
        WHERE (resolved.owner_id,resolved.printer_id,resolved.registry_generation,resolved.enrollment,
               resolved.family,resolved.source_id,resolved.source_revision)
            = (e.owner_id,e.printer_id,e.registry_generation,e.enrollment,e.family,e.source_id,e.source_revision))
      ORDER BY e.evidence_id LIMIT greatest(1,least(p_limit,100))) rows),'[]'::jsonb)) END $$;
REVOKE ALL ON FUNCTION ctx.production_usage_page(uuid,integer) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
CREATE FUNCTION api.production_review_usage(p_evidence uuid,p_attempt uuid,p_reason text) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE e production.usage_source%ROWTYPE; actor text;
BEGIN
  IF ctx.production_usage_actor(true,NULL) IS NULL THEN RETURN 'denied'; END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO e FROM production.usage_source WHERE evidence_id=p_evidence;
  IF NOT FOUND OR NOT ctx.production_scope_match(e.owner_id,e.project_key,e.pool_id) THEN RETURN 'not_found'; END IF;
  actor:=ctx.production_usage_actor(true,e.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_related('attempt',p_attempt) THEN RETURN 'not_found'; END IF;
  IF coalesce(length(btrim(p_reason)),0) NOT BETWEEN 1 AND 512 THEN RETURN 'invalid'; END IF;
  RETURN production.link_usage(p_evidence,p_attempt,actor,p_reason);
END $$;
REVOKE ALL ON FUNCTION api.production_import_usage(text,bigint,uuid,bigint,text,jsonb),api.production_usage_authority(),
  api.production_review_usage(uuid,uuid,text) FROM PUBLIC;
