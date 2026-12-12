-- kind: expand
-- RTA-X0143: the environment correlation read the newest telemetry of every kind (printer and meter samples too)
--   and treated it as environmental observations. A new overload of ctx.production_telemetry_query takes a
--   source kind and filters before the page is cut; the five-argument function is unchanged.
-- RTA-X0145: api.production_tariff_create and api.production_report_publish numbered a new row as the highest
--   revision plus one; two concurrent calls for one key read the same number and the second failed on the unique
--   key. Both now take a per-key advisory transaction lock first. Signatures, owners and grants are unchanged.
-- Replaces: api.production_tariff_create, api.production_report_publish (bodies from 0030 plus the lock).
-- Adds: ctx.production_telemetry_query(text, timestamptz, timestamptz, integer, integer, text).

CREATE OR REPLACE FUNCTION api.production_tariff_create(
  p_owner_id text,
  p_project_key text,
  p_name text,
  p_currency text,
  p_iana_timezone text,
  p_effective_from timestamptz,
  p_effective_to timestamptz,
  p_schedule jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text;
  v_rev bigint;
  v_tariff_id uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  SELECT actor_id INTO v_actor
  FROM ctx.production_effective_actor('production.meters.manage', 2::smallint, NULL, NULL, NULL, NULL)
  LIMIT 1;
  IF v_actor IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_owner_id IS NULL OR NOT ctx.production_visible(p_owner_id)
    OR NOT ctx.production_scope_match(p_owner_id, nullif(p_project_key, ''), NULL) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_currency !~ '^[A-Z]{3}$' OR p_schedule IS NULL OR jsonb_typeof(p_schedule) <> 'object' THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  -- Two creates of one tariff name would both read the same highest revision; the second then failed on the
  -- unique key. This lock (held to the end of the transaction) makes the second wait and take the next revision.
  PERFORM pg_advisory_xact_lock(hashtextextended(
    jsonb_build_array('production.tariff_version', p_owner_id, coalesce(p_project_key, ''), p_name)::text, 0));
  SELECT coalesce(max(revision), 0) + 1 INTO v_rev
  FROM production.tariff_version
  WHERE owner_id = p_owner_id
    AND project_key = coalesce(p_project_key, '')
    AND name = p_name;

  INSERT INTO production.tariff_version (
    owner_id, project_key, name, revision, currency, iana_timezone,
    effective_from, effective_to, schedule, reviewer_id, recorded_at, retain_until
  ) VALUES (
    p_owner_id, coalesce(p_project_key, ''), p_name, v_rev, p_currency, p_iana_timezone,
    p_effective_from, p_effective_to, p_schedule, v_actor, v_now, v_now + interval '13 months'
  )
  RETURNING tariff_id INTO v_tariff_id;

  RETURN jsonb_build_object('outcome', 'created', 'tariff_id', v_tariff_id, 'revision', v_rev);
END $$;

CREATE OR REPLACE FUNCTION api.production_report_publish(
  p_owner_id text,
  p_project_key text,
  p_scope_digest text,
  p_report_kind text,
  p_period_start timestamptz,
  p_period_end timestamptz,
  p_iana_timezone text,
  p_currency text,
  p_status text,
  p_predecessor_id uuid,
  p_calc_version text,
  p_coverage jsonb,
  p_metrics jsonb,
  p_evidence_horizon_ok boolean,
  p_unavailable_reasons jsonb,
  p_provisional_until timestamptz,
  p_reviewer_id text DEFAULT NULL,
  p_correction_reason text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_is_task boolean := coalesce(ctx.task() = 'production_analytics_rollup', false);
  v_actor text;
  v_is_user boolean := false;
  v_version bigint;
  v_rollup_id uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF NOT v_is_task THEN
    SELECT actor_id INTO v_actor
    FROM ctx.production_effective_actor('production.analytics.view', 2::smallint, NULL, NULL, NULL, NULL)
    LIMIT 1;
    v_is_user := (v_actor IS NOT NULL);
  END IF;
  IF NOT v_is_task AND NOT v_is_user THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF v_is_user AND NOT v_is_task THEN
    IF NOT ctx.production_visible(p_owner_id)
      OR NOT ctx.production_scope_match(p_owner_id, nullif(p_project_key, ''), NULL) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END IF;
  IF p_status NOT IN ('provisional', 'final', 'corrected', 'unavailable', 'calculation_unavailable')
    OR p_period_end <= p_period_start THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  -- Same as the tariff create: concurrent publishes of one report period wait here and number in turn.
  PERFORM pg_advisory_xact_lock(hashtextextended(
    jsonb_build_array('production.report_rollup', p_owner_id, coalesce(p_project_key, ''), p_scope_digest,
                      p_report_kind, p_period_start, p_period_end)::text, 0));
  SELECT coalesce(max(version), 0) + 1 INTO v_version
  FROM production.report_rollup
  WHERE owner_id = p_owner_id
    AND project_key = coalesce(p_project_key, '')
    AND scope_digest = p_scope_digest
    AND report_kind = p_report_kind
    AND period_start = p_period_start
    AND period_end = p_period_end;

  INSERT INTO production.report_rollup (
    owner_id, project_key, scope_digest, report_kind, period_start, period_end,
    iana_timezone, currency, status, version, predecessor_id, calc_version,
    coverage, metrics, evidence_horizon_ok, unavailable_reasons, provisional_until,
    recorded_at, retain_until, reviewer_id, correction_reason
  ) VALUES (
    p_owner_id, coalesce(p_project_key, ''), p_scope_digest, p_report_kind, p_period_start, p_period_end,
    p_iana_timezone, nullif(p_currency, ''), p_status, v_version, p_predecessor_id, p_calc_version,
    p_coverage, p_metrics, p_evidence_horizon_ok, coalesce(p_unavailable_reasons, '[]'::jsonb),
    p_provisional_until, v_now, p_period_end + interval '13 months',
    coalesce(nullif(p_reviewer_id, ''), CASE WHEN v_is_user THEN v_actor ELSE NULL END),
    nullif(p_correction_reason, '')
  )
  RETURNING rollup_id INTO v_rollup_id;

  IF p_status = 'corrected' OR p_predecessor_id IS NOT NULL THEN
    INSERT INTO production.private_event (
      kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload
    ) VALUES (
      'report.corrected', p_owner_id, nullif(p_project_key, ''), NULL, NULL,
      v_now, 'analytics_rollup', v_rollup_id::text,
      jsonb_build_object(
        'rollup_id', v_rollup_id,
        'predecessor_id', p_predecessor_id,
        'report_kind', p_report_kind,
        'version', v_version,
        'reason', p_correction_reason
      )
    );
  END IF;

  RETURN jsonb_build_object('outcome', 'ok', 'rollup_id', v_rollup_id, 'version', v_version);
END $$;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE FUNCTION ctx.production_telemetry_query(
  p_source text,
  p_from timestamptz,
  p_to timestamptz,
  p_limit integer,
  p_offset integer,
  p_source_kind text
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() <> 'user' OR NOT ctx.has('production.analytics.view', 1::smallint) THEN
      '{"outcome":"denied"}'::jsonb
    WHEN p_limit IS NOT NULL AND (p_limit < 1 OR p_limit > 100) THEN
      '{"outcome":"invalid"}'::jsonb
    WHEN p_offset IS NOT NULL AND p_offset < 0 THEN
      '{"outcome":"invalid"}'::jsonb
    ELSE
      jsonb_build_object(
        'outcome', 'ok',
        'samples', coalesce((
          SELECT jsonb_agg(row_obj ORDER BY observed_at_utc DESC, source_sequence DESC)
          FROM (
            SELECT
              s.observed_at_utc,
              s.source_sequence,
              jsonb_build_object(
                'sample_id', s.sample_id,
                'owner_id', s.owner_id,
                'project_key', s.project_key,
                'pool_id', s.pool_id,
                'source_kind', s.source_kind,
                'source_id', s.source_id,
                'provider', s.provider,
                'acquisition_id', s.acquisition_id,
                'boot_epoch', s.boot_epoch,
                'source_sequence', s.source_sequence,
                'sequence_origin', s.sequence_origin,
                'observed_at_utc', s.observed_at_utc,
                'received_at_utc', s.received_at_utc,
                'time_origin', s.time_origin,
                'quantity', s.quantity,
                'unit', s.unit,
                'numeric_value', s.numeric_value,
                'counter_wh', s.counter_wh,
                'power_w', s.power_w,
                'quality', s.quality,
                'null_reason', s.null_reason,
                'calibration_revision', s.calibration_revision,
                'binding_revision', s.binding_revision,
                'attempt_id', s.attempt_id,
                'schema_version', s.schema_version
              ) AS row_obj
            FROM production.telemetry_sample s
            WHERE ctx.production_visible(s.owner_id)
              AND ctx.production_scope_match(s.owner_id, nullif(s.project_key, ''), s.pool_id)
              AND (p_source IS NULL OR s.source_id = p_source)
              AND (p_source_kind IS NULL OR s.source_kind = p_source_kind)
              AND (p_from IS NULL OR s.observed_at_utc >= p_from)
              AND (p_to IS NULL OR s.observed_at_utc <= p_to)
            ORDER BY s.observed_at_utc DESC, s.source_sequence DESC
            LIMIT coalesce(p_limit, 100)
            OFFSET coalesce(p_offset, 0)
          ) sub
        ), '[]'::jsonb),
        'ingest_loss', coalesce((
          SELECT jsonb_agg(
            jsonb_build_object(
              'source_kind', l.source_kind,
              'source_id', l.source_id,
              'window_start', l.window_start,
              'dropped_count', l.dropped_count,
              'late_count', l.late_count,
              'gap_count', l.gap_count
            )
            ORDER BY l.window_start DESC, l.source_id
          )
          FROM production.telemetry_ingest_loss l
          WHERE ctx.production_visible(l.owner_id)
            AND ctx.production_scope_match(l.owner_id, nullif(l.project_key, ''), NULL)
            AND (p_source IS NULL OR l.source_id = p_source)
            AND (p_source_kind IS NULL OR l.source_kind = p_source_kind)
            AND (p_from IS NULL OR l.window_start >= date_trunc('hour', p_from))
            AND (p_to IS NULL OR l.window_start <= p_to)
        ), '[]'::jsonb),
        'attempts', coalesce((
          SELECT jsonb_agg(att_obj ORDER BY started_at DESC NULLS LAST, attempt_id DESC)
          FROM (
            SELECT
              a.attempt_id,
              ts_win.started_at,
              jsonb_build_object(
                'attempt_id', a.attempt_id,
                'printer_id', a.printer_id,
                'state', a.state,
                'started_at', ts_win.started_at,
                'ended_at', ts_win.ended_at,
                'outcome', CASE
                  WHEN a.state IN ('completed', 'failed', 'cancelled') THEN a.state
                  ELSE NULL
                END,
                'outcome_score', CASE
                  WHEN a.state = 'completed' THEN 1.0
                  WHEN a.state IN ('failed', 'cancelled') THEN 0.0
                  ELSE NULL
                END
              ) AS att_obj
            FROM production.attempt a
            JOIN production.printer_profile pp ON pp.printer_id = a.printer_id
            CROSS JOIN LATERAL (
              SELECT
                coalesce(
                  (SELECT min(ro.occurred_at) FROM production.run_observation ro WHERE ro.attempt_id = a.attempt_id),
                  (SELECT min(lf.recorded_at) FROM production.lifecycle_fact lf WHERE lf.machine = 'attempt' AND lf.subject_id = a.attempt_id),
                  (SELECT min(ts.observed_at_utc) FROM production.telemetry_sample ts WHERE ts.attempt_id = a.attempt_id)
                ) AS started_at,
                coalesce(
                  (SELECT max(ro.occurred_at) FROM production.run_observation ro WHERE ro.attempt_id = a.attempt_id AND ro.observed_state IN ('completed', 'failed', 'cancelled')),
                  (SELECT max(lf.recorded_at) FROM production.lifecycle_fact lf WHERE lf.machine = 'attempt' AND lf.subject_id = a.attempt_id AND lf.to_state IN ('completed', 'failed', 'cancelled')),
                  (SELECT max(ts.observed_at_utc) FROM production.telemetry_sample ts WHERE ts.attempt_id = a.attempt_id)
                ) AS ended_at
            ) ts_win
            WHERE ctx.production_visible(a.owner_id)
              AND ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pp.pool_id)
              AND (
                p_source IS NULL
                OR a.printer_id = p_source
                OR EXISTS (
                  SELECT 1 FROM production.telemetry_sample ts
                  WHERE ts.attempt_id = a.attempt_id AND ts.source_id = p_source
                )
              )
              AND (p_from IS NULL OR ts_win.ended_at IS NULL OR ts_win.ended_at >= p_from)
              AND (p_to IS NULL OR ts_win.started_at IS NULL OR ts_win.started_at <= p_to)
            ORDER BY ts_win.started_at DESC NULLS LAST, a.attempt_id DESC
            LIMIT coalesce(p_limit, 100)
            OFFSET coalesce(p_offset, 0)
          ) att_sub
        ), '[]'::jsonb)
      )
  END
$$;

REVOKE ALL ON FUNCTION ctx.production_telemetry_query(text, timestamptz, timestamptz, integer, integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_telemetry_query(text, timestamptz, timestamptz, integer, integer, text)
  TO sw_service_r, sw_service_w, sw_web_r;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
