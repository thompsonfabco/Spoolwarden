-- kind: expand
-- Webhook and other service-side checks ask whether the caller's project and pool scope covers a project.
-- The scope function was granted to the owner role only; the service and web roles may now ask it about
-- their own session (it answers a boolean from the caller's own scope and reveals nothing else).

GRANT EXECUTE ON FUNCTION ctx.production_gateway_scope_match(text, text, text) TO sw_service_r, sw_service_w, sw_web_r;

-- RTA-X0023: a batch with a non-object element is refused before any row is written (all or none).
CREATE OR REPLACE FUNCTION api.production_ingest_samples(p_batch jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_total integer;
  v_inserted integer := 0;
  v_now timestamptz := clock_timestamp();
  v_item jsonb;
  v_row_id uuid;
  v_dropped bigint;
  v_late bigint;
  v_gap bigint;
  v_win timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_telemetry_ingest' THEN
    RAISE insufficient_privilege;
  END IF;
  IF p_batch IS NULL OR jsonb_typeof(p_batch) <> 'array' THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  v_total := jsonb_array_length(p_batch);
  IF v_total > 100 THEN
    RETURN '{"outcome":"over_quota"}'::jsonb;
  END IF;
  -- The batch is all or none: a non-object anywhere refuses it before any row is written.
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_batch) e WHERE jsonb_typeof(e) <> 'object') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  FOR v_item IN SELECT value FROM jsonb_array_elements(p_batch) LOOP
    v_row_id := NULL;
    INSERT INTO production.telemetry_sample (
      owner_id, project_key, pool_id, source_kind, source_id, provider,
      acquisition_id, boot_epoch, source_sequence, sequence_origin,
      observed_at_utc, received_at_utc, time_origin, quantity, unit,
      numeric_value, counter_wh, power_w, quality, null_reason,
      calibration_revision, binding_revision, attempt_id, schema_version, retain_until
    ) VALUES (
      v_item->>'owner_id',
      coalesce(v_item->>'project_key', ''),
      nullif(v_item->>'pool_id', ''),
      v_item->>'source_kind',
      v_item->>'source_id',
      v_item->>'provider',
      v_item->>'acquisition_id',
      v_item->>'boot_epoch',
      (v_item->>'source_sequence')::bigint,
      v_item->>'sequence_origin',
      (v_item->>'observed_at_utc')::timestamptz,
      v_now,
      v_item->>'time_origin',
      v_item->>'quantity',
      v_item->>'unit',
      nullif(v_item->>'numeric_value', '')::numeric,
      nullif(v_item->>'counter_wh', '')::numeric,
      nullif(v_item->>'power_w', '')::numeric,
      v_item->>'quality',
      nullif(v_item->>'null_reason', ''),
      v_item->>'calibration_revision',
      nullif(v_item->>'binding_revision', '')::bigint,
      nullif(v_item->>'attempt_id', '')::uuid,
      coalesce(nullif(v_item->>'schema_version', '')::smallint, 1),
      v_now + interval '30 days'
    )
    ON CONFLICT (owner_id, source_kind, source_id, boot_epoch, source_sequence, quantity) DO NOTHING
    RETURNING sample_id INTO v_row_id;

    IF v_row_id IS NOT NULL THEN
      v_inserted := v_inserted + 1;

      v_dropped := coalesce(nullif(v_item->>'dropped_count', '')::bigint, 0);
      v_late := coalesce(nullif(v_item->>'late_count', '')::bigint, 0);
      v_gap := coalesce(nullif(v_item->>'gap_count', '')::bigint, 0);
      IF v_dropped > 0 OR v_late > 0 OR v_gap > 0 THEN
        v_win := date_trunc('hour', coalesce((v_item->>'observed_at_utc')::timestamptz, v_now));
        INSERT INTO production.telemetry_ingest_loss (
          owner_id, project_key, source_kind, source_id, window_start,
          dropped_count, late_count, gap_count, updated_at
        ) VALUES (
          v_item->>'owner_id',
          coalesce(v_item->>'project_key', ''),
          v_item->>'source_kind',
          v_item->>'source_id',
          v_win,
          v_dropped,
          v_late,
          v_gap,
          v_now
        )
        ON CONFLICT (owner_id, source_kind, source_id, window_start) DO UPDATE SET
          dropped_count = production.telemetry_ingest_loss.dropped_count + excluded.dropped_count,
          late_count = production.telemetry_ingest_loss.late_count + excluded.late_count,
          gap_count = production.telemetry_ingest_loss.gap_count + excluded.gap_count,
          updated_at = v_now;
      END IF;
    END IF;
  END LOOP;

  RETURN jsonb_build_object('outcome', 'ok', 'inserted', v_inserted, 'deduped', v_total - v_inserted);
END $$;
