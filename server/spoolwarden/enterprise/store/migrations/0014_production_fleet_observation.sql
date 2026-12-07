-- kind: expand
-- Bind samples to the enrollment that authorized their production scope.
ALTER TABLE production.control ADD COLUMN enrollment_started_at timestamptz NOT NULL DEFAULT statement_timestamp();
ALTER TABLE production.endpoint_target_revision ADD COLUMN changed_at timestamptz NOT NULL DEFAULT clock_timestamp();
CREATE FUNCTION production.stamp_endpoint_enrollment() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  NEW.changed_at := clock_timestamp();
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.stamp_endpoint_enrollment() FROM PUBLIC;
CREATE TRIGGER stamp_endpoint_enrollment BEFORE UPDATE OF generation ON production.endpoint_target_revision
  FOR EACH ROW EXECUTE FUNCTION production.stamp_endpoint_enrollment();

ALTER TABLE production.observation_checkpoint ADD COLUMN connectivity text NOT NULL DEFAULT 'unknown'
  CHECK (connectivity IN ('online','offline','unsupported','unknown','stale'));
CREATE INDEX production_run_fleet_page ON production.external_run(printer_id,owner_id,registry_generation,started_at DESC,run_id);

-- An older collector cannot supply the captured enrollment. Keep its signature
-- for expand-compatible migration and deny that obsolete write before touching data.
CREATE OR REPLACE FUNCTION api.production_ingest_observation(
  p_printer text,p_generation bigint,p_epoch uuid,p_session text,p_sampled timestamptz,
  p_reported timestamptz,p_family text,p_state text,p_usage jsonb
) RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'a current production enrollment is required' USING ERRCODE='42501';
END $$;
REVOKE ALL ON FUNCTION api.production_ingest_observation(text,bigint,uuid,text,timestamptz,timestamptz,text,text,jsonb)
  FROM PUBLIC,sw_service_w;
CREATE FUNCTION api.production_ingest_observation(
  p_printer text,p_generation bigint,p_epoch uuid,p_session text,p_sampled timestamptz,
  p_reported timestamptz,p_family text,p_state text,p_usage jsonb,p_enrollment bigint,p_connectivity text
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
  p production.printer_profile%ROWTYPE;
  prior production.observation_checkpoint%ROWTYPE;
  epoch uuid;
  first_seen timestamptz;
  enrolled_at timestamptz;
  current_enrollment bigint;
  run uuid;
  baseline boolean;
  transition boolean := false;
  item jsonb;
  src text;
  receipt_at timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_ingest' THEN
    RAISE EXCEPTION 'ingest context required' USING ERRCODE='42501';
  END IF;
  IF p_sampled IS NULL OR p_sampled NOT BETWEEN timestamptz '2000-01-01' AND clock_timestamp()+interval '1 minute'
     OR p_reported>p_sampled OR p_reported<timestamptz '2000-01-01'
     OR p_state IS NULL OR p_state NOT IN ('unknown','idle','preparing','printing','paused','finished','failed')
     OR (p_state<>'unknown' AND p_reported IS NULL)
     OR p_session IS NULL OR length(p_session) NOT BETWEEN 1 AND 160
     OR p_family IS NULL OR p_family !~ '^[a-z][a-z0-9_]{0,63}$'
     OR p_connectivity IS NULL OR p_connectivity NOT IN ('online','offline','stale','unsupported','unknown')
     OR p_usage IS NULL OR jsonb_typeof(p_usage)<>'array' OR jsonb_array_length(p_usage)>128 THEN
    RAISE EXCEPTION 'invalid production observation' USING ERRCODE='22023';
  END IF;
  SELECT event_epoch INTO epoch FROM production.control WHERE singleton AND NOT recovery_hold FOR UPDATE;
  IF epoch IS NULL OR epoch IS DISTINCT FROM p_epoch THEN RETURN; END IF;
  SELECT * INTO p FROM production.printer_profile
    WHERE printer_id=p_printer AND registry_generation=p_generation FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;
  -- Recheck under the profile lock in the writing transaction. A provider may
  -- return a cached report sampled after the owner or enrollment changed.
  SELECT coalesce(v.generation,0),coalesce(v.changed_at,c.enrollment_started_at) INTO STRICT current_enrollment,enrolled_at
    FROM production.control c LEFT JOIN production.endpoint_target_revision v
      ON v.kind='physical' AND v.target_id=p_printer WHERE c.singleton;
  IF current_enrollment IS DISTINCT FROM p_enrollment OR p_sampled < enrolled_at OR p_reported < enrolled_at THEN RETURN; END IF;
  SELECT * INTO prior FROM production.observation_checkpoint WHERE printer_id=p_printer FOR UPDATE;
  IF FOUND AND prior.event_epoch=epoch AND prior.registry_generation=p_generation AND prior.owner_id=p.owner_id
     AND (prior.sampled_at>=p_sampled OR (p_reported IS NOT NULL AND prior.last_report>p_reported)) THEN RETURN; END IF;
  first_seen := CASE WHEN prior.owner_id=p.owner_id AND prior.registry_generation=p_generation AND prior.family=p_family AND prior.sampled_at>=enrolled_at
                     THEN greatest(prior.first_seen,enrolled_at) ELSE p_sampled END;
  baseline := prior.printer_id IS NULL OR prior.sampled_at<enrolled_at OR prior.event_epoch<>epoch OR prior.owner_id<>p.owner_id
    OR prior.family<>p_family OR prior.registry_generation<>p_generation OR prior.producer_session<>p_session
    OR prior.last_state='unknown' OR p_state='unknown';
  IF baseline AND prior.current_run IS NOT NULL THEN
    -- This time ends observation of the lifecycle. Its physical outcome is unknown.
    WITH closed AS (
      UPDATE production.external_run SET last_state='indeterminate',ended_at=p_sampled
        WHERE run_id=prior.current_run AND ended_at IS NULL RETURNING *
    )
    INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
      SELECT 'attempt.state_changed',owner_id,project_id,pool_id,printer_id,p_sampled,'observed_run',
        run_id::text||':indeterminate',
        jsonb_build_object('observed_run',run_id,'execution','indeterminate','generation',registry_generation)
        FROM closed;
  ELSIF NOT baseline THEN
    run := prior.current_run;
    IF prior.last_state IN ('idle','finished','failed') AND p_state IN ('preparing','printing','paused') THEN
      INSERT INTO production.external_run(printer_id,owner_id,registry_generation,project_id,pool_id,source_family,started_at,last_state)
        VALUES (p_printer,p.owner_id,p_generation,p.project_id,p.pool_id,p_family,p_reported,p_state) RETURNING run_id INTO run;
      transition := true;
    ELSIF run IS NOT NULL AND p_state<>prior.last_state THEN
      UPDATE production.external_run SET last_state=p_state,
        ended_at=CASE WHEN p_state IN ('idle','finished','failed') THEN p_reported END WHERE run_id=run;
      transition := true;
    END IF;
    IF transition THEN
      INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
        VALUES ('attempt.state_changed',p.owner_id,p.project_id,p.pool_id,p_printer,p_reported,'observed_run',
          run::text||':'||extract(epoch from p_reported)::text||':'||p_state,
          jsonb_build_object('observed_run',run,'execution',p_state,'generation',p_generation))
        ON CONFLICT(owner_id,source,source_key) DO NOTHING;
    END IF;
  END IF;
  IF p_state IN ('idle','finished','failed','unknown') THEN run := NULL; END IF;
  INSERT INTO production.observation_checkpoint VALUES
    (p_printer,p.owner_id,p_generation,epoch,p_session,p_family,first_seen,p_sampled,p_reported,p_state,run,p_connectivity)
    ON CONFLICT(printer_id) DO UPDATE SET owner_id=excluded.owner_id,registry_generation=excluded.registry_generation,
      event_epoch=excluded.event_epoch,producer_session=excluded.producer_session,family=excluded.family,
      first_seen=excluded.first_seen,sampled_at=excluded.sampled_at,last_report=excluded.last_report,
      last_state=excluded.last_state,current_run=excluded.current_run,connectivity=excluded.connectivity;
  FOR item IN SELECT value FROM jsonb_array_elements(p_usage) LOOP
    src := item->>'id';
    IF p_family NOT IN ('bambu','klipper') OR jsonb_typeof(item->'id') IS DISTINCT FROM 'string' OR length(src) NOT BETWEEN 1 AND 160
       OR (item ? 'run' AND jsonb_typeof(item->'run') NOT IN ('string','null')) OR length(item->>'run')>160 OR jsonb_typeof(item->'at') IS DISTINCT FROM 'number' THEN
      RAISE EXCEPTION 'invalid usage reference' USING ERRCODE='22023';
    END IF;
    receipt_at := to_timestamp((item->>'at')::double precision);
    IF receipt_at<first_seen OR receipt_at>p_sampled THEN CONTINUE; END IF;
    INSERT INTO production.usage_receipt VALUES(p.owner_id,p_printer,p_generation,p_family,src,item->>'run',receipt_at)
      ON CONFLICT DO NOTHING;
    IF FOUND THEN
      INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
        VALUES ('usage.linked',p.owner_id,p.project_id,p.pool_id,p_printer,receipt_at,'usage_reader',
          md5(jsonb_build_array(p_printer,p_generation,p_family,src)::text),
          jsonb_build_object('family',p_family,'source_id',src,'source_run',item->>'run','generation',p_generation));
    END IF;
  END LOOP;
END $$;

REVOKE ALL ON FUNCTION api.production_ingest_observation(text,bigint,uuid,text,timestamptz,timestamptz,text,text,jsonb,bigint,text) FROM PUBLIC;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_observation_epoch() RETURNS uuid LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT event_epoch FROM production.control WHERE singleton AND NOT recovery_hold
    AND ctx.kind()='user' AND ctx.has('production.fleet.view',1::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_observation_epoch() FROM PUBLIC;
CREATE FUNCTION ctx.production_fleet_since(p_printer text) RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT coalesce(v.changed_at,c.enrollment_started_at) FROM production.printer_profile p
    CROSS JOIN production.control c LEFT JOIN production.endpoint_target_revision v
      ON v.kind='physical' AND v.target_id=p.printer_id
    WHERE c.singleton AND p.printer_id=p_printer AND p.owner_id=ctx.user_id()
      AND ctx.kind()='user' AND ctx.has('production.fleet.view',1::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_fleet_since(text) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
