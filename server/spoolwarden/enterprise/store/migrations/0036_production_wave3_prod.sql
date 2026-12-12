-- kind: expand
-- RTA-X0145: api.production_tariff_create and api.production_report_publish numbered a new row as the highest
--   revision plus one; two concurrent calls for one key read the same number and the second failed on the unique
--   key. Both now take a per-key advisory transaction lock first. Signatures, owners and grants are unchanged.
-- Replaces: api.production_tariff_create, api.production_report_publish (bodies from 0030 plus the lock).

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
