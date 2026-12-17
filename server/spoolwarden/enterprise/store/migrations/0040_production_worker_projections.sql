-- kind: expand
-- Unattended production jobs have separate task contexts. Only the service writer
-- can invoke these projections, and none of the jobs receives table privileges.
INSERT INTO ops.task(name) VALUES ('production_webhook_delivery');
INSERT INTO ops.task_grant(process,task) VALUES ('service_w','production_webhook_delivery');

-- The control singleton survives restarts and is recreated on restore. Epoch
-- changes invalidate the checkpoint even if a restored sequence number matches.
ALTER TABLE production.control
  ADD COLUMN webhook_epoch uuid,
  ADD COLUMN webhook_sequence bigint NOT NULL DEFAULT 0 CHECK (webhook_sequence >= 0),
  ADD COLUMN webhook_page_xid xid8,
  ADD COLUMN webhook_page bigint[] NOT NULL DEFAULT '{}';

CREATE FUNCTION api.production_webhook_events(p_limit integer) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  epoch uuid;
  after_seq bigint;
  positions bigint[];
  page jsonb;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_webhook_delivery' THEN
    RAISE insufficient_privilege;
  END IF;
  -- Serialize a short local enqueue and its acknowledgement with epoch changes.
  -- Delivery runs after commit. Another outbox consumer's marker is irrelevant.
  SELECT event_epoch, CASE WHEN webhook_epoch = event_epoch THEN webhook_sequence ELSE 0 END
    INTO STRICT epoch, after_seq FROM production.control WHERE singleton FOR UPDATE;
  SELECT coalesce(jsonb_agg(to_jsonb(e) ORDER BY e.stream_sequence), '[]'),
         coalesce(array_agg(e.stream_sequence ORDER BY e.stream_sequence), '{}')
    INTO page, positions
    FROM (
      SELECT p.event_epoch, p.stream_sequence, p.event_id, p.kind AS event_kind,
             p.owner_id, p.project_id AS project_key, p.pool_id, p.payload
        FROM production.private_event p JOIN production.private_outbox o USING (event_id)
       WHERE p.event_epoch = epoch AND p.stream_sequence > after_seq
       ORDER BY p.stream_sequence LIMIT greatest(0, least(coalesce(p_limit, 25), 100))
    ) e;
  UPDATE production.control SET webhook_epoch = epoch, webhook_sequence = after_seq,
         webhook_page_xid = pg_current_xact_id(), webhook_page = positions WHERE singleton;
  RETURN page;
END $$;

CREATE FUNCTION api.production_advance_webhook_cursor(p_epoch uuid, p_sequence bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_webhook_delivery' THEN
    RAISE insufficient_privilege;
  END IF;
  UPDATE production.control SET webhook_sequence = p_sequence
   WHERE singleton AND event_epoch = p_epoch AND webhook_epoch = p_epoch
     AND webhook_page_xid = pg_current_xact_id() AND p_sequence = ANY(webhook_page)
     AND p_sequence > webhook_sequence;
  RETURN FOUND;
END $$;

CREATE FUNCTION api.production_webhook_authorized(p_owner text, p_project text, p_pool text)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_webhook_delivery' THEN
    RAISE insufficient_privilege;
  END IF;
  -- A task has no user context. Check the subscription owner's current explicit
  -- function grants and memberships directly, without creating a user session.
  IF NOT EXISTS (
    SELECT 1 FROM identity.app_user u
      JOIN policy.role_grant view_grant ON view_grant.role_id = u.role_id
      JOIN policy.role_grant manage_grant ON manage_grant.role_id = u.role_id
     WHERE u.id = p_owner AND u.active AND NOT u.must_change_password
       AND view_grant.scope = 'function' AND view_grant.name = 'production.events__view'
       AND view_grant.level >= 1
       AND manage_grant.scope = 'function' AND manage_grant.name = 'production.gateway__manage'
       AND manage_grant.level >= 2
  ) THEN RETURN false; END IF;
  IF NOT EXISTS (SELECT 1 FROM production.scope_deployment WHERE singleton) THEN
    RETURN true;
  END IF;
  RETURN EXISTS (
    SELECT 1 FROM production.scope_deployment d
      JOIN production.scope_project_map m ON m.owner_id = p_owner AND m.project_key = coalesce(p_project,'')
      JOIN production.scope_membership person
        ON person.user_id = p_owner AND person.pool_scope = ''
       AND (person.department_key, person.site_key, person.project_scope) =
           (m.department_key, m.site_key, m.project_scope)
     WHERE d.singleton AND d.enabled AND (nullif(p_pool,'') IS NULL OR EXISTS (
       SELECT 1 FROM production.scope_pool_map pm JOIN production.scope_membership member
         ON member.user_id = p_owner AND member.pool_scope = pm.pool_scope
        AND (member.department_key, member.site_key, member.project_scope) =
            (m.department_key, m.site_key, m.project_scope)
        WHERE pm.owner_id = p_owner AND pm.project_key = m.project_key AND pm.pool_id = p_pool
     ))
  );
END $$;

-- Rotate bounded pages after deduplication, so installations with >50 meters
-- do not starve the same tail of the registry on every poll.
ALTER TABLE production.control ADD COLUMN acquisition_after uuid;

CREATE FUNCTION api.production_acquisition_meters(p_limit integer) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  previous uuid;
  instant timestamptz := statement_timestamp();
  page jsonb;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_telemetry_ingest' THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT acquisition_after INTO STRICT previous FROM production.control WHERE singleton FOR UPDATE;
  WITH active AS (
    SELECT meter_id, owner_id, project_key, revision FROM production.meter_binding
     WHERE effective_from <= instant AND (effective_to IS NULL OR effective_to > instant)
  ), eligible AS (
    SELECT m.meter_id, m.owner_id, m.project_key, m.pool_id, m.protocol, m.endpoint_ref,
           m.calibration_revision,
           (SELECT CASE WHEN count(*) = 1 THEN min(b.revision) END FROM active b
             WHERE (b.meter_id,b.owner_id,b.project_key) = (m.meter_id,m.owner_id,m.project_key)) AS binding_revision
      FROM production.meter_source m
     WHERE m.enabled AND m.read_only_verified AND EXISTS (
       SELECT 1 FROM active b
        WHERE (b.meter_id,b.owner_id,b.project_key) = (m.meter_id,m.owner_id,m.project_key))
     ORDER BY (m.meter_id <= previous), m.meter_id
     LIMIT greatest(0, least(coalesce(p_limit,50),50))
  )
  SELECT coalesce(jsonb_agg(to_jsonb(e) ORDER BY (e.meter_id <= previous), e.meter_id), '[]')
    INTO page FROM eligible e;
  IF jsonb_array_length(page) > 0 THEN
    UPDATE production.control SET acquisition_after = (page->-1->>'meter_id')::uuid WHERE singleton;
  END IF;
  RETURN page;
END $$;

-- A report scope is project-wide ({}) or exactly one pool. Hex keeps the
-- canonical JSON digest identical to compute_scope_digest for Unicode pool ids.
-- A deployment with explicit memberships cannot publish pool data through
-- the existing project-only report reader.
CREATE FUNCTION api.production_rollup_inputs(p_limit integer) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
SET timezone = 'UTC' AS $$
DECLARE
  cutoff timestamptz := date_trunc('hour', statement_timestamp());
  scoped boolean;
  result jsonb;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_analytics_rollup' THEN
    RAISE insufficient_privilege;
  END IF;
  -- Serialize selection through publication. A waiting tick reads the committed
  -- report versions after acquiring the same transaction lock.
  PERFORM pg_catalog.pg_advisory_xact_lock(hashtextextended('production.analytics.hourly', 0));
  SELECT EXISTS (SELECT 1 FROM production.scope_deployment) INTO scoped;

  WITH runs AS (
    SELECT a.attempt_id, a.plate_id, a.owner_id, a.project_key, p.pool_id, a.state,
           c.captured_at, c.price_per_g, c.currency, c.missing_reason,
           row_number() OVER (PARTITION BY a.plate_id ORDER BY c.captured_at,a.attempt_id) > 1 AS is_rework
      FROM production.attempt a
      JOIN production.cost_basis_snapshot c USING (attempt_id,plate_id,owner_id,project_key)
      JOIN production.printer_profile p ON p.printer_id=a.printer_id AND p.owner_id=a.owner_id
       AND coalesce(p.project_id,'')=a.project_key
     WHERE NOT scoped OR p.pool_id IS NULL
  ), phases AS (
    SELECT r.*, f.revision, f.to_state, f.recorded_at,
           lead(f.recorded_at) OVER (PARTITION BY r.attempt_id ORDER BY f.revision) AS next_at
      FROM runs r JOIN production.lifecycle_fact f ON f.machine='attempt' AND f.subject_id=r.attempt_id
  ), inspections AS (
    SELECT r.owner_id,r.project_key,r.pool_id,i.attempt_id,i.accepted,i.rejected,r.is_rework,
           coalesce(origin.recorded_at,i.recorded_at) AS observed_at,i.recorded_at
      FROM runs r JOIN production.run_inspection i USING (attempt_id,plate_id)
      LEFT JOIN LATERAL (
        SELECT min(x.recorded_at) AS recorded_at FROM production.run_inspection x
         WHERE x.attempt_id=i.attempt_id
      ) origin ON true
     WHERE NOT EXISTS (SELECT 1 FROM production.run_inspection successor WHERE successor.correction_of=i.inspection_id)
  ), materials AS (
    SELECT u.owner_id,u.project_key,r.pool_id,u.attempt_id,u.observed_at,u.recorded_at,
           u.consumed_g,r.price_per_g,r.currency,coalesce(u.missing_reason,r.missing_reason) AS missing_reason,
           i.accepted > 0 AND i.rejected=0 AS accepted
      FROM production.usage_input u JOIN runs r USING (attempt_id,owner_id,project_key)
      LEFT JOIN inspections i USING (attempt_id,owner_id,project_key)
     WHERE NOT EXISTS (SELECT 1 FROM production.usage_input successor WHERE successor.correction_of=u.usage_id)
  ), maintenance AS (
    SELECT l.owner_id,l.project_key,p.pool_id,l.recorded_at,l.log_id
      FROM production.maintenance_service_log l
      JOIN production.printer_profile p ON p.printer_id=l.printer_id AND p.owner_id=l.owner_id
       AND coalesce(p.project_id,'')=l.project_key
     WHERE NOT scoped OR p.pool_id IS NULL
  ), sources AS (
    SELECT m.meter_id,m.parent_meter_id,m.owner_id,m.project_key,m.pool_id,m.counter_width_bits
      FROM production.meter_source m
     WHERE NOT scoped OR (m.pool_id IS NULL AND NOT EXISTS (
       SELECT 1 FROM production.meter_binding b WHERE b.meter_id=m.meter_id AND
         (b.target_kind='pool' OR (b.target_kind='printer' AND NOT EXISTS (
           SELECT 1 FROM production.printer_profile p WHERE p.printer_id=b.target_id
             AND p.owner_id=m.owner_id AND coalesce(p.project_id,'')=m.project_key AND p.pool_id IS NULL)))))
  ), observations AS (
    SELECT m.owner_id,m.project_key,m.pool_id,m.meter_id,m.parent_meter_id,m.counter_width_bits,
           s.observed_at_utc,s.boot_epoch,s.acquisition_id,s.calibration_revision,
           max(s.received_at_utc) AS received_at,
           max(s.counter_wh) AS counter_wh,max(s.power_w) AS power_w,
           CASE WHEN bool_and(s.quality='valid') THEN 'valid' ELSE min(s.quality) FILTER (WHERE s.quality<>'valid') END AS quality
      FROM production.telemetry_sample s JOIN sources m
        ON s.source_id=m.meter_id::text AND s.owner_id=m.owner_id AND s.project_key=m.project_key
       AND s.pool_id IS NOT DISTINCT FROM m.pool_id
     WHERE s.source_kind='meter' AND s.observed_at_utc <= statement_timestamp()
       AND EXISTS (SELECT 1 FROM production.meter_binding b
         WHERE (b.meter_id,b.owner_id,b.project_key)=(m.meter_id,m.owner_id,m.project_key)
           AND b.effective_from<=s.observed_at_utc AND (b.effective_to IS NULL OR b.effective_to>s.observed_at_utc)
           AND (s.binding_revision IS NULL OR s.binding_revision=b.revision))
     GROUP BY m.owner_id,m.project_key,m.pool_id,m.meter_id,m.parent_meter_id,m.counter_width_bits,
              s.observed_at_utc,s.boot_epoch,s.acquisition_id,s.calibration_revision
  ), readings AS (
    -- The nearest observation outside each edge anchors a clipped segment.
    -- Never interpolate between different projects, pools or calibrations.
    SELECT o.*,lag(observed_at_utc) OVER timeline AS previous_at,
           lead(observed_at_utc) OVER timeline AS following_at,
           lead(received_at) OVER timeline AS following_received
      FROM observations o
      WINDOW timeline AS (PARTITION BY owner_id,project_key,pool_id,meter_id,calibration_revision
                          ORDER BY observed_at_utc,acquisition_id)
  ), intervals AS (
    SELECT e.interval_id,e.owner_id,e.project_key,m.pool_id,e.meter_id,e.parent_meter_id,
           e.start_utc,e.end_utc,e.source_total_wh,e.known_seconds,e.gap_seconds,e.recorded_at
      FROM production.energy_interval e JOIN sources m USING (meter_id,owner_id,project_key)
     WHERE NOT EXISTS (SELECT 1 FROM production.energy_interval newer WHERE newer.correction_of=e.interval_id)
       AND e.end_utc<=date_trunc('hour',e.start_utc)+interval '1 hour'
  ), evidence(owner_id,project_key,pool_id,observed,changed) AS (
    SELECT owner_id,project_key,pool_id,recorded_at,recorded_at FROM phases
    UNION ALL SELECT owner_id,project_key,pool_id,observed_at,recorded_at FROM inspections
    UNION ALL SELECT owner_id,project_key,pool_id,observed_at,recorded_at FROM materials
    UNION ALL SELECT owner_id,project_key,pool_id,recorded_at,recorded_at FROM maintenance
    UNION ALL SELECT owner_id,project_key,pool_id,observed_at_utc,
                     greatest(received_at,following_received) FROM readings
    -- A late left bracket can also change the next period's coverage.
    UNION ALL SELECT owner_id,project_key,pool_id,following_at,received_at FROM readings
      WHERE following_at>=date_trunc('hour',observed_at_utc)+interval '1 hour'
    UNION ALL SELECT owner_id,project_key,pool_id,start_utc,recorded_at FROM intervals
  ), hours AS (
    SELECT owner_id,project_key,pool_id,date_trunc('hour',observed) AS t0,max(changed) AS changed_at,
           CASE WHEN pool_id IS NULL THEN '{}' ELSE
             '{"pool_key":"' || encode(convert_to(pool_id,'UTF8'),'hex') || '"}' END AS canonical
      FROM evidence WHERE observed<cutoff
     GROUP BY owner_id,project_key,pool_id,date_trunc('hour',observed)
  ), pending AS (
    SELECT h.*,h.t0+interval '1 hour' AS t1,prior.rollup_id,prior.status,prior.version,prior.metrics,prior.coverage,prior.unavailable_reasons
      FROM hours h LEFT JOIN LATERAL (
        SELECT r.rollup_id,r.status,r.version,r.provisional_until,r.recorded_at,r.metrics,r.coverage,r.unavailable_reasons
          FROM production.report_rollup r
         WHERE r.owner_id=h.owner_id AND r.project_key=h.project_key AND r.report_kind='production_summary'
           AND r.period_start=h.t0 AND r.period_end=h.t0+interval '1 hour'
           AND r.scope_digest=encode(sha256(convert_to(h.canonical,'UTF8')),'hex')
         ORDER BY r.version DESC LIMIT 1
      ) prior ON true
     WHERE prior.rollup_id IS NULL OR (prior.status='provisional'
       AND (prior.provisional_until < statement_timestamp() OR h.changed_at > prior.recorded_at))
     ORDER BY h.t0,h.owner_id,h.project_key,h.pool_id
     LIMIT greatest(0,least(coalesce(p_limit,10),10))
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object(
    'owner_id',h.owner_id,'project_key',h.project_key,'scope',h.canonical::jsonb,
    'report_kind','production_summary','iana_timezone','UTC','period_start',h.t0,'period_end',h.t1,
    'raw_available', h.t1 + interval '30 days' >= statement_timestamp(),
    'prior_rollup', CASE WHEN h.rollup_id IS NOT NULL THEN
      jsonb_build_object('rollup_id',h.rollup_id,'status',h.status,'version',h.version,
                         'metrics',h.metrics,'coverage',h.coverage,'unavailable_reasons',h.unavailable_reasons) END,
    'attempts', coalesce((
      SELECT jsonb_agg(to_jsonb(a) ORDER BY a.attempt_id) FROM (
        SELECT f.attempt_id,(array_agg(f.to_state ORDER BY f.recorded_at DESC,f.revision DESC))[1] AS state,
               sum(CASE WHEN f.to_state='running' AND f.next_at IS NOT NULL
                   THEN greatest(0,extract(epoch FROM least(f.next_at,h.t1)-greatest(f.recorded_at,h.t0))) ELSE 0 END) AS active_s
          FROM phases f WHERE (f.owner_id,f.project_key)=(h.owner_id,h.project_key)
         AND f.pool_id IS NOT DISTINCT FROM h.pool_id
         AND f.recorded_at >= h.t0 AND f.recorded_at < h.t1
         GROUP BY f.attempt_id
      ) a), '[]'),
    'inspections',coalesce((
      SELECT jsonb_agg(jsonb_build_object('accepted',i.accepted,'rejected',i.rejected,'is_rework',i.is_rework)
                       ORDER BY i.attempt_id)
        FROM inspections i WHERE (i.owner_id,i.project_key)=(h.owner_id,h.project_key)
         AND i.pool_id IS NOT DISTINCT FROM h.pool_id
         AND i.observed_at >= h.t0 AND i.observed_at < h.t1), '[]'),
    'usage_inputs',coalesce((
      SELECT jsonb_agg(jsonb_build_object('attempt_id',u.attempt_id,'grams',u.consumed_g::text,
                       'accepted',coalesce(u.accepted,false)) ORDER BY u.observed_at,u.attempt_id)
        FROM materials u WHERE (u.owner_id,u.project_key)=(h.owner_id,h.project_key)
         AND u.pool_id IS NOT DISTINCT FROM h.pool_id
         AND u.observed_at >= h.t0 AND u.observed_at < h.t1 AND u.consumed_g IS NOT NULL), '[]'),
    'cost_snapshots',coalesce((
      SELECT jsonb_object_agg(u.attempt_id::text,jsonb_build_object('currency',u.currency,
                       'price_per_g',u.price_per_g::text,'missing_reason',u.missing_reason))
        FROM materials u WHERE (u.owner_id,u.project_key)=(h.owner_id,h.project_key)
         AND u.pool_id IS NOT DISTINCT FROM h.pool_id
         AND u.observed_at >= h.t0 AND u.observed_at < h.t1), '{}'),
    'maintenance_events',coalesce((
      SELECT jsonb_agg(jsonb_build_object('recorded_at',l.recorded_at) ORDER BY l.recorded_at)
        FROM maintenance l WHERE (l.owner_id,l.project_key)=(h.owner_id,h.project_key)
         AND l.pool_id IS NOT DISTINCT FROM h.pool_id
         AND l.recorded_at >= h.t0 AND l.recorded_at < h.t1), '[]'),
    'energy_intervals',coalesce((
      SELECT jsonb_agg(to_jsonb(e) ORDER BY e.start_utc,e.interval_id)
        FROM intervals e WHERE (e.owner_id,e.project_key)=(h.owner_id,h.project_key)
         AND e.pool_id IS NOT DISTINCT FROM h.pool_id
         AND e.start_utc >= h.t0 AND e.start_utc < h.t1), '[]'),
    'energy_allocations',coalesce((
      SELECT jsonb_agg(jsonb_build_object('interval_id',e.interval_id,'attribution_kind',a.attribution_kind,
                       'energy_wh',a.energy_wh::text,'energy_cost',a.energy_cost::text,'currency',a.currency)
                       ORDER BY a.allocation_id)
        FROM intervals e JOIN production.energy_allocation a USING (interval_id,owner_id,project_key)
       WHERE (e.owner_id,e.project_key)=(h.owner_id,h.project_key)
         AND e.pool_id IS NOT DISTINCT FROM h.pool_id
         AND e.start_utc >= h.t0 AND e.start_utc < h.t1), '[]'),
    'meters',coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'meter_id',m.meter_id,'owner_id',h.owner_id,'parent_meter_id',m.parent_meter_id,
        'calibration_revision',m.calibration_revision,'counter_width_bits',m.counter_width_bits,
        'samples',m.samples,
        'bindings',coalesce((
          SELECT jsonb_agg(jsonb_build_object('binding_id',b.binding_id,'revision',b.revision,
                           'effective_from',b.effective_from,'effective_to',b.effective_to)
                           ORDER BY b.effective_from,b.revision,b.binding_id)
            FROM production.meter_binding b
           WHERE (b.owner_id,b.project_key,b.meter_id)=(h.owner_id,h.project_key,m.meter_id)
             AND b.effective_from<h.t1 AND (b.effective_to IS NULL OR b.effective_to>h.t0)), '[]'),
        'tariffs',coalesce((
          SELECT jsonb_agg(jsonb_build_object('tariff_id',t.tariff_id,'revision',t.revision,
                           'effective_from',t.effective_from,'effective_to',t.effective_to,
                           'iana_timezone',t.iana_timezone,'currency',t.currency,
                           'rate_per_kwh',CASE WHEN coalesce(t.schedule->>'rate_per_kwh',t.schedule->>'flat_rate_per_kwh')
                             ~ '^[0-9]+([.][0-9]+)?$' THEN coalesce(t.schedule->>'rate_per_kwh',t.schedule->>'flat_rate_per_kwh') END)
                           ORDER BY t.effective_from,t.revision,t.tariff_id)
            FROM production.tariff_version t
           WHERE t.owner_id=h.owner_id AND t.project_key=h.project_key
             AND t.effective_from<h.t1 AND (t.effective_to IS NULL OR t.effective_to>h.t0)), '[]')
      ) ORDER BY m.meter_id,m.calibration_revision)
        FROM (
          SELECT s.meter_id,s.parent_meter_id,s.counter_width_bits,s.calibration_revision,
                 jsonb_agg(jsonb_build_object('observed_at_utc',s.observed_at_utc,'boot_epoch',s.boot_epoch,
                           'quality',s.quality,'counter_wh',s.counter_wh::text,'power_w',s.power_w::text)
                           ORDER BY s.observed_at_utc,s.acquisition_id) AS samples
            FROM readings s WHERE (s.owner_id,s.project_key)=(h.owner_id,h.project_key)
         AND s.pool_id IS NOT DISTINCT FROM h.pool_id
         AND (s.observed_at_utc >= h.t0 OR s.following_at >= h.t0)
         AND (s.observed_at_utc < h.t1 OR s.previous_at < h.t1)
           GROUP BY s.meter_id,s.parent_meter_id,s.counter_width_bits,s.calibration_revision
        ) m), '[]')
  ) ORDER BY h.t0,h.owner_id,h.project_key,h.pool_id), '[]') INTO result FROM pending h;
  RETURN result;
END $$;

REVOKE ALL ON FUNCTION
  api.production_webhook_events(integer),
  api.production_advance_webhook_cursor(uuid,bigint),
  api.production_webhook_authorized(text,text,text),
  api.production_acquisition_meters(integer),
  api.production_rollup_inputs(integer)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
  api.production_webhook_events(integer),
  api.production_advance_webhook_cursor(uuid,bigint),
  api.production_webhook_authorized(text,text,text),
  api.production_acquisition_meters(integer),
  api.production_rollup_inputs(integer)
TO sw_service_w;
