-- kind: expand
-- Only the service writer can establish the sealed ingest task. Source readers
-- have no direct grants on private records or authority to consume inventory.
INSERT INTO ops.task(name) VALUES ('production_ingest');
INSERT INTO ops.task_grant(process,task) VALUES ('service_w','production_ingest');

CREATE TABLE production.external_run (
  run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  printer_id text NOT NULL, owner_id text NOT NULL, registry_generation bigint NOT NULL,
  project_id text, pool_id text, source_family text NOT NULL, started_at timestamptz NOT NULL,
  last_state text NOT NULL, ended_at timestamptz
);
CREATE TABLE production.observation_checkpoint (
  printer_id text PRIMARY KEY, owner_id text NOT NULL, registry_generation bigint NOT NULL,
  event_epoch uuid NOT NULL, producer_session text NOT NULL, family text NOT NULL,
  first_seen timestamptz NOT NULL, sampled_at timestamptz NOT NULL, last_report timestamptz,
  last_state text NOT NULL, current_run uuid
);
CREATE TABLE production.usage_receipt (
  owner_id text NOT NULL, printer_id text NOT NULL, registry_generation bigint NOT NULL,
  family text NOT NULL, source_id text NOT NULL, source_run text, happened_at timestamptz NOT NULL,
  PRIMARY KEY (owner_id,printer_id,registry_generation,family,source_id)
);
ALTER TABLE production.health_projection ADD COLUMN shared_event_id bigint UNIQUE;

CREATE FUNCTION api.production_ingest_targets(p_after text,p_limit integer)
RETURNS TABLE(printer_id text,registry_generation bigint,event_epoch uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT p.printer_id,p.registry_generation,c.event_epoch FROM production.printer_profile p
  CROSS JOIN production.control c WHERE c.singleton AND NOT c.recovery_hold
    AND ctx.task()='production_ingest' AND p.registry_generation > 0 AND p.printer_id > p_after
    ORDER BY p.printer_id LIMIT least(greatest(coalesce(p_limit,0),0),32)
$$;

CREATE FUNCTION api.production_ingest_observation(
  p_printer text,p_generation bigint,p_epoch uuid,p_session text,p_sampled timestamptz,
  p_reported timestamptz,p_family text,p_state text,p_usage jsonb
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
  p production.printer_profile%ROWTYPE;
  prior production.observation_checkpoint%ROWTYPE;
  epoch uuid;
  first_seen timestamptz;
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
     OR p_usage IS NULL OR jsonb_typeof(p_usage)<>'array' OR jsonb_array_length(p_usage)>128 THEN
    RAISE EXCEPTION 'invalid production observation' USING ERRCODE='22023';
  END IF;
  SELECT event_epoch INTO epoch FROM production.control WHERE singleton AND NOT recovery_hold FOR UPDATE;
  IF epoch IS NULL OR epoch IS DISTINCT FROM p_epoch THEN RETURN; END IF;
  SELECT * INTO p FROM production.printer_profile
    WHERE printer_id=p_printer AND registry_generation=p_generation FOR SHARE;
  IF NOT FOUND THEN RETURN; END IF;
  SELECT * INTO prior FROM production.observation_checkpoint WHERE printer_id=p_printer FOR UPDATE;
  IF FOUND AND prior.event_epoch=epoch AND prior.registry_generation=p_generation AND prior.owner_id=p.owner_id
     AND (prior.sampled_at>=p_sampled OR (p_reported IS NOT NULL AND prior.last_report>p_reported)) THEN RETURN; END IF;
  first_seen := CASE WHEN prior.owner_id=p.owner_id AND prior.registry_generation=p_generation AND prior.family=p_family
                     THEN prior.first_seen ELSE p_sampled END;
  baseline := prior.printer_id IS NULL OR prior.event_epoch<>epoch OR prior.owner_id<>p.owner_id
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
    (p_printer,p.owner_id,p_generation,epoch,p_session,p_family,first_seen,p_sampled,p_reported,p_state,run)
    ON CONFLICT(printer_id) DO UPDATE SET owner_id=excluded.owner_id,registry_generation=excluded.registry_generation,
      event_epoch=excluded.event_epoch,producer_session=excluded.producer_session,family=excluded.family,
      first_seen=excluded.first_seen,sampled_at=excluded.sampled_at,last_report=excluded.last_report,
      last_state=excluded.last_state,current_run=excluded.current_run;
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

-- Serialize publication with other ingest work. The regular journal writer assigns
-- the numeric event ID. An AFTER trigger records it in the same transaction and
-- prevents a caller replaying the opaque receipt with a different shared ID.
CREATE FUNCTION production.map_health_projection() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  UPDATE production.health_projection SET shared_event_id=NEW.id,delivered_at=NEW.stored_at
   WHERE projection_id::text=NEW.value_values[array_position(NEW.value_names,'projection_id')]
     AND (shared_event_id IS NULL OR shared_event_id=NEW.id);
  IF NOT FOUND THEN RAISE EXCEPTION 'health receipt already delivered' USING ERRCODE='42501'; END IF;
  RETURN NULL;
END $$;
CREATE TRIGGER production_map_health AFTER INSERT ON audit.event
 FOR EACH ROW WHEN (NEW.kind='extension.print_management.service_status')
 EXECUTE FUNCTION production.map_health_projection();

CREATE FUNCTION api.production_publish_health(p_state text,p_reason text) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE previous production.health_projection%ROWTYPE; receipt uuid; nid bigint; held boolean;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_ingest' THEN
    RAISE EXCEPTION 'ingest context required' USING ERRCODE='42501';
  END IF;
  SELECT recovery_hold INTO STRICT held FROM production.control WHERE singleton FOR UPDATE;
  IF held THEN p_state:='unavailable'; p_reason:='recovery_required'; END IF;
  IF p_state IS NULL OR p_reason IS NULL OR (p_state,p_reason) NOT IN
     (('available','ready'),('degraded','draining'),('unavailable','recovery_required'),('unavailable','storage_unavailable')) THEN
    RAISE EXCEPTION 'invalid health projection' USING ERRCODE='22023';
  END IF;
  SELECT * INTO previous FROM production.health_projection WHERE delivered_at IS NOT NULL
    ORDER BY delivered_at DESC,shared_event_id DESC LIMIT 1;
  IF previous.state=p_state AND previous.reason=p_reason THEN RETURN previous.shared_event_id; END IF;
  INSERT INTO production.health_projection(state,reason) VALUES (p_state,p_reason) RETURNING projection_id INTO receipt;
  SELECT api.event_append(clock_timestamp(),'extension.print_management.service_status','info',
    ARRAY['hub'],ARRAY['hub'],NULL,NULL,ARRAY['state','reason','projection_id'],ARRAY[p_state,p_reason,receipt::text],receipt) INTO nid;
  RETURN nid;
END $$;
REVOKE ALL ON FUNCTION production.map_health_projection(),api.production_ingest_targets(text,integer),
  api.production_ingest_observation(text,bigint,uuid,text,timestamptz,timestamptz,text,text,jsonb),
  api.production_publish_health(text,text) FROM PUBLIC;
