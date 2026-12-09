-- kind: expand
-- Stage 6: Production telemetry, read-only energy metering, tariff/interval attribution,
-- maintenance schedules/counters, analytics rollups, and scoped export jobs.

-- =========================================================================
-- 1. Operational tasks and service_w grants
-- =========================================================================
INSERT INTO ops.task(name) VALUES
  ('production_telemetry_ingest'),
  ('production_maintenance_tick'),
  ('production_analytics_rollup');

INSERT INTO ops.task_grant(process, task) VALUES
  ('service_w', 'production_telemetry_ingest'),
  ('service_w', 'production_maintenance_tick'),
  ('service_w', 'production_analytics_rollup');

-- =========================================================================
-- 2. Stage 6 tables (13 tables, all with ENABLE + FORCE ROW LEVEL SECURITY)
-- =========================================================================

-- 2.1 production.meter_source
CREATE TABLE production.meter_source (
  meter_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  pool_id text,
  parent_meter_id uuid NULL REFERENCES production.meter_source(meter_id),
  name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 160),
  protocol text NOT NULL CHECK (protocol IN ('local_pdu_ro', 'shelly_ro', 'tasmota_ro', 'ha_ro', 'fixture_ro')),
  endpoint_ref text NOT NULL CHECK (length(btrim(endpoint_ref)) BETWEEN 1 AND 256),
  unit text NOT NULL CHECK (unit IN ('Wh', 'kWh', 'W')),
  counter_width_bits smallint NULL CHECK (counter_width_bits IS NULL OR counter_width_bits IN (16, 24, 32, 48, 64)),
  calibration_revision text NOT NULL CHECK (length(btrim(calibration_revision)) BETWEEN 1 AND 64),
  accuracy_envelope_pct numeric(6, 3) NULL CHECK (accuracy_envelope_pct IS NULL OR (accuracy_envelope_pct >= 0 AND accuracy_envelope_pct <= 100)),
  read_only_verified boolean NOT NULL DEFAULT true CHECK (read_only_verified),
  enabled boolean NOT NULL DEFAULT false,
  revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK (parent_meter_id IS DISTINCT FROM meter_id)
);
CREATE INDEX meter_source_owner_idx ON production.meter_source(owner_id, project_key, enabled);
CREATE INDEX meter_source_parent_idx ON production.meter_source(parent_meter_id) WHERE parent_meter_id IS NOT NULL;

-- 2.2 production.meter_binding
CREATE TABLE production.meter_binding (
  binding_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  meter_id uuid NOT NULL REFERENCES production.meter_source(meter_id),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  target_kind text NOT NULL CHECK (target_kind IN ('printer', 'circuit', 'pool')),
  target_id text NOT NULL CHECK (length(btrim(target_id)) BETWEEN 1 AND 160),
  effective_from timestamptz NOT NULL,
  effective_to timestamptz NULL CHECK (effective_to IS NULL OR effective_to > effective_from),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
  reviewer_id text NOT NULL CHECK (length(btrim(reviewer_id)) BETWEEN 1 AND 160),
  site_evidence text NOT NULL CHECK (length(btrim(site_evidence)) BETWEEN 1 AND 1000),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  retain_until timestamptz NOT NULL CHECK (retain_until >= recorded_at + interval '13 months')
);
CREATE INDEX meter_binding_meter_idx ON production.meter_binding(meter_id, effective_from, effective_to);
CREATE INDEX meter_binding_target_idx ON production.meter_binding(target_kind, target_id, effective_from, effective_to);

CREATE FUNCTION production.check_meter_binding_overlap() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  new_span tstzrange := tstzrange(NEW.effective_from, coalesce(NEW.effective_to, 'infinity'::timestamptz), '[)');
BEGIN
  IF EXISTS (
    SELECT 1 FROM production.meter_binding b
    WHERE b.meter_id = NEW.meter_id
      AND b.target_kind = NEW.target_kind
      AND b.target_id = NEW.target_id
      AND tstzrange(b.effective_from, coalesce(b.effective_to, 'infinity'::timestamptz), '[)') && new_span
  ) THEN
    RAISE EXCEPTION 'overlapping meter binding for meter and target' USING ERRCODE = '23P01';
  END IF;

  IF NEW.target_kind = 'printer' AND EXISTS (
    SELECT 1 FROM production.meter_binding b
    WHERE b.target_kind = 'printer'
      AND b.target_id = NEW.target_id
      AND tstzrange(b.effective_from, coalesce(b.effective_to, 'infinity'::timestamptz), '[)') && new_span
  ) THEN
    RAISE EXCEPTION 'overlapping direct printer meter binding' USING ERRCODE = '23P01';
  END IF;

  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_meter_binding_overlap() FROM PUBLIC;

CREATE TRIGGER meter_binding_no_overlap
  BEFORE INSERT ON production.meter_binding
  FOR EACH ROW EXECUTE FUNCTION production.check_meter_binding_overlap();

CREATE TRIGGER meter_binding_immutable
  BEFORE UPDATE OR DELETE ON production.meter_binding
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 2.3 production.telemetry_sample (30-day bounded raw high-rate ledger)
CREATE TABLE production.telemetry_sample (
  sample_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  pool_id text,
  source_kind text NOT NULL CHECK (source_kind IN ('printer', 'meter', 'environment')),
  source_id text NOT NULL CHECK (length(btrim(source_id)) BETWEEN 1 AND 160),
  provider text NOT NULL CHECK (length(btrim(provider)) BETWEEN 1 AND 64),
  acquisition_id text NOT NULL CHECK (length(btrim(acquisition_id)) BETWEEN 1 AND 160),
  boot_epoch text NOT NULL CHECK (length(btrim(boot_epoch)) BETWEEN 1 AND 128),
  source_sequence bigint NOT NULL CHECK (source_sequence >= 0),
  sequence_origin text NOT NULL CHECK (sequence_origin IN ('device', 'host_generated')),
  observed_at_utc timestamptz NOT NULL,
  received_at_utc timestamptz NOT NULL DEFAULT clock_timestamp(),
  time_origin text NOT NULL CHECK (time_origin IN ('device', 'hub_acquisition')),
  quantity text NOT NULL CHECK (length(btrim(quantity)) BETWEEN 1 AND 64),
  unit text NOT NULL CHECK (length(btrim(unit)) BETWEEN 1 AND 32),
  numeric_value numeric NULL,
  counter_wh numeric NULL CHECK (counter_wh IS NULL OR counter_wh >= 0),
  power_w numeric NULL CHECK (power_w IS NULL OR power_w >= 0),
  quality text NOT NULL CHECK (quality IN ('valid', 'stale', 'gap', 'reset', 'suspect', 'unavailable')),
  null_reason text NULL CHECK (null_reason IS NULL OR length(btrim(null_reason)) BETWEEN 1 AND 160),
  calibration_revision text NOT NULL CHECK (length(btrim(calibration_revision)) BETWEEN 1 AND 64),
  binding_revision bigint NULL,
  attempt_id uuid NULL,
  schema_version smallint NOT NULL DEFAULT 1 CHECK (schema_version > 0),
  retain_until timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '30 days'),
  UNIQUE (owner_id, source_kind, source_id, boot_epoch, source_sequence, quantity)
);
CREATE INDEX telemetry_sample_source_obs_idx ON production.telemetry_sample(source_id, observed_at_utc DESC);
CREATE INDEX telemetry_sample_retain_idx ON production.telemetry_sample(retain_until);

-- 2.4 production.telemetry_ingest_loss
CREATE TABLE production.telemetry_ingest_loss (
  loss_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  source_kind text NOT NULL CHECK (source_kind IN ('printer', 'meter', 'environment')),
  source_id text NOT NULL CHECK (length(btrim(source_id)) BETWEEN 1 AND 160),
  window_start timestamptz NOT NULL,
  dropped_count bigint NOT NULL DEFAULT 0 CHECK (dropped_count >= 0),
  late_count bigint NOT NULL DEFAULT 0 CHECK (late_count >= 0),
  gap_count bigint NOT NULL DEFAULT 0 CHECK (gap_count >= 0),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (owner_id, source_kind, source_id, window_start)
);

-- 2.5 production.tariff_version
CREATE TABLE production.tariff_version (
  tariff_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 160),
  revision bigint NOT NULL CHECK (revision > 0),
  currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
  iana_timezone text NOT NULL CHECK (length(btrim(iana_timezone)) BETWEEN 1 AND 128),
  effective_from timestamptz NOT NULL,
  effective_to timestamptz NULL CHECK (effective_to IS NULL OR effective_to > effective_from),
  schedule jsonb NOT NULL CHECK (jsonb_typeof(schedule) = 'object'),
  reviewer_id text NOT NULL CHECK (length(btrim(reviewer_id)) BETWEEN 1 AND 160),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  retain_until timestamptz NOT NULL CHECK (retain_until >= recorded_at + interval '13 months'),
  UNIQUE (owner_id, project_key, name, revision)
);
CREATE TRIGGER tariff_version_immutable
  BEFORE UPDATE OR DELETE ON production.tariff_version
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 2.6 production.energy_interval
CREATE TABLE production.energy_interval (
  interval_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  meter_id uuid NOT NULL REFERENCES production.meter_source(meter_id),
  parent_meter_id uuid NULL REFERENCES production.meter_source(meter_id),
  binding_id uuid NULL REFERENCES production.meter_binding(binding_id),
  binding_revision bigint NULL,
  tariff_id uuid NULL REFERENCES production.tariff_version(tariff_id),
  tariff_revision bigint NULL,
  start_utc timestamptz NOT NULL,
  end_utc timestamptz NOT NULL CHECK (end_utc > start_utc),
  local_zone text NOT NULL CHECK (length(btrim(local_zone)) BETWEEN 1 AND 128),
  dst_fold smallint NOT NULL CHECK (dst_fold IN (0, 1)),
  method text NOT NULL CHECK (method IN ('counter_delta', 'trapezoid_power', 'unknown_gap', 'reset_break')),
  source_total_wh numeric(18, 6) NULL CHECK (source_total_wh IS NULL OR source_total_wh >= 0),
  start_counter_wh numeric(18, 6) NULL CHECK (start_counter_wh IS NULL OR start_counter_wh >= 0),
  end_counter_wh numeric(18, 6) NULL CHECK (end_counter_wh IS NULL OR end_counter_wh >= 0),
  start_power_w numeric(18, 6) NULL CHECK (start_power_w IS NULL OR start_power_w >= 0),
  end_power_w numeric(18, 6) NULL CHECK (end_power_w IS NULL OR end_power_w >= 0),
  gap_seconds numeric(18, 3) NOT NULL DEFAULT 0 CHECK (gap_seconds >= 0),
  known_seconds numeric(18, 3) NOT NULL DEFAULT 0 CHECK (known_seconds >= 0),
  quality text NOT NULL CHECK (quality IN ('valid', 'stale', 'gap', 'reset', 'suspect', 'unavailable')),
  calibration_revision text NOT NULL CHECK (length(btrim(calibration_revision)) BETWEEN 1 AND 64),
  calc_version text NOT NULL CHECK (length(btrim(calc_version)) BETWEEN 1 AND 64),
  correction_of uuid NULL REFERENCES production.energy_interval(interval_id),
  reviewer_id text NULL,
  reason text NULL,
  provisional_until timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  retain_until timestamptz NOT NULL CHECK (retain_until >= end_utc + interval '13 months')
);
CREATE UNIQUE INDEX energy_interval_successor_idx
  ON production.energy_interval(correction_of) WHERE correction_of IS NOT NULL;
CREATE INDEX energy_interval_meter_span_idx
  ON production.energy_interval(meter_id, start_utc, end_utc);

CREATE TRIGGER energy_interval_immutable
  BEFORE UPDATE OR DELETE ON production.energy_interval
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

CREATE FUNCTION production.check_energy_interval_overlap() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  new_span tstzrange := tstzrange(NEW.start_utc, NEW.end_utc, '[)');
BEGIN
  IF EXISTS (
    SELECT 1 FROM production.energy_interval ei
    WHERE ei.meter_id = NEW.meter_id
      AND ei.interval_id IS DISTINCT FROM NEW.correction_of
      AND NOT EXISTS (
        SELECT 1 FROM production.energy_interval sup
        WHERE sup.correction_of = ei.interval_id
      )
      AND tstzrange(ei.start_utc, ei.end_utc, '[)') && new_span
  ) THEN
    RAISE EXCEPTION 'overlapping active energy interval for meter' USING ERRCODE = '23P01';
  END IF;

  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_energy_interval_overlap() FROM PUBLIC;

CREATE TRIGGER energy_interval_no_overlap
  BEFORE INSERT ON production.energy_interval
  FOR EACH ROW EXECUTE FUNCTION production.check_energy_interval_overlap();

-- 2.7 production.energy_allocation
CREATE TABLE production.energy_allocation (
  allocation_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  interval_id uuid NOT NULL REFERENCES production.energy_interval(interval_id),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  attempt_id uuid NULL REFERENCES production.attempt(attempt_id),
  printer_id text NULL REFERENCES production.printer_profile(printer_id),
  bucket text NOT NULL CHECK (bucket IN (
    'preheat', 'printing', 'pause', 'cooldown', 'idle', 'off_unknown', 'shared_infrastructure', 'unattributed'
  )),
  attribution_kind text NOT NULL CHECK (attribution_kind IN ('measured_direct', 'modeled', 'unattributed')),
  energy_wh numeric(18, 6) NOT NULL CHECK (energy_wh >= 0),
  rate_per_kwh numeric(18, 6) NULL CHECK (rate_per_kwh IS NULL OR rate_per_kwh >= 0),
  currency text NULL CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
  energy_cost numeric(18, 6) NULL CHECK (energy_cost IS NULL OR energy_cost >= 0),
  calc_version text NOT NULL CHECK (length(btrim(calc_version)) BETWEEN 1 AND 64),
  uncertainty_note text NULL
);
CREATE INDEX energy_allocation_interval_idx ON production.energy_allocation(interval_id);
CREATE INDEX energy_allocation_attempt_idx ON production.energy_allocation(attempt_id) WHERE attempt_id IS NOT NULL;
CREATE INDEX energy_allocation_printer_idx ON production.energy_allocation(printer_id) WHERE printer_id IS NOT NULL;

CREATE TRIGGER energy_allocation_immutable
  BEFORE UPDATE OR DELETE ON production.energy_allocation
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 2.8 production.maintenance_schedule
CREATE TABLE production.maintenance_schedule (
  schedule_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  printer_id text NOT NULL REFERENCES production.printer_profile(printer_id),
  name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 160),
  trigger_kind text NOT NULL CHECK (trigger_kind IN ('hours', 'cycles', 'grams', 'calendar_days')),
  interval_value numeric(18, 3) NOT NULL CHECK (interval_value > 0),
  checklist_version bigint NOT NULL DEFAULT 1 CHECK (checklist_version > 0),
  checklist_schema jsonb NOT NULL CHECK (jsonb_typeof(checklist_schema) IN ('object', 'array')),
  enforce_lock boolean NOT NULL DEFAULT true,
  active boolean NOT NULL DEFAULT true,
  revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
  last_service_counter numeric(18, 3) NOT NULL DEFAULT 0 CHECK (last_service_counter >= 0),
  last_service_at timestamptz NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  UNIQUE (printer_id, name)
);

-- 2.9 production.maintenance_counter
CREATE TABLE production.maintenance_counter (
  printer_id text NOT NULL REFERENCES production.printer_profile(printer_id),
  counter_kind text NOT NULL CHECK (counter_kind IN ('hours', 'cycles', 'grams')),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  total_value numeric(18, 3) NOT NULL DEFAULT 0 CHECK (total_value >= 0),
  last_raw_reading numeric(18, 3) NULL CHECK (last_raw_reading IS NULL OR last_raw_reading >= 0),
  last_source text NULL,
  last_observed_at timestamptz NULL,
  PRIMARY KEY (printer_id, counter_kind)
);

-- 2.10 production.maintenance_due
CREATE TABLE production.maintenance_due (
  due_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  schedule_id uuid NOT NULL REFERENCES production.maintenance_schedule(schedule_id),
  printer_id text NOT NULL REFERENCES production.printer_profile(printer_id),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  due_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  counter_at_due numeric(18, 3) NOT NULL CHECK (counter_at_due >= 0),
  state text NOT NULL CHECK (state IN ('due', 'locked', 'completed', 'overridden')),
  override_reviewer text NULL,
  override_reason text NULL,
  override_expires_at timestamptz NULL,
  completion_ref uuid NULL,
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX maintenance_due_active_idx
  ON production.maintenance_due(schedule_id) WHERE state IN ('due', 'locked', 'overridden');

-- 2.11 production.maintenance_service_log
CREATE TABLE production.maintenance_service_log (
  log_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  schedule_id uuid NOT NULL REFERENCES production.maintenance_schedule(schedule_id),
  printer_id text NOT NULL REFERENCES production.printer_profile(printer_id),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  checklist_version bigint NOT NULL CHECK (checklist_version > 0),
  checklist_result jsonb NOT NULL CHECK (jsonb_typeof(checklist_result) IN ('object', 'array')),
  calibration_ref text NULL,
  actor text NOT NULL CHECK (length(btrim(actor)) BETWEEN 1 AND 160),
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER maintenance_service_log_immutable
  BEFORE UPDATE OR DELETE ON production.maintenance_service_log
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 2.12 production.report_rollup
CREATE TABLE production.report_rollup (
  rollup_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  scope_digest text NOT NULL CHECK (scope_digest ~ '^[0-9a-f]{64}$'),
  report_kind text NOT NULL CHECK (length(btrim(report_kind)) BETWEEN 1 AND 64),
  period_start timestamptz NOT NULL,
  period_end timestamptz NOT NULL CHECK (period_end > period_start),
  iana_timezone text NOT NULL CHECK (length(btrim(iana_timezone)) BETWEEN 1 AND 128),
  currency text NULL CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),
  status text NOT NULL CHECK (status IN ('provisional', 'final', 'corrected', 'unavailable', 'calculation_unavailable')),
  version bigint NOT NULL CHECK (version > 0),
  predecessor_id uuid NULL REFERENCES production.report_rollup(rollup_id),
  calc_version text NOT NULL CHECK (length(btrim(calc_version)) BETWEEN 1 AND 64),
  coverage jsonb NOT NULL CHECK (jsonb_typeof(coverage) = 'object'),
  metrics jsonb NOT NULL CHECK (jsonb_typeof(metrics) = 'object'),
  evidence_horizon_ok boolean NOT NULL,
  unavailable_reasons jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(unavailable_reasons) = 'array'),
  provisional_until timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  retain_until timestamptz NOT NULL CHECK (retain_until >= period_end + interval '13 months'),
  reviewer_id text NULL,
  correction_reason text NULL,
  UNIQUE (owner_id, project_key, scope_digest, report_kind, period_start, period_end, version)
);
CREATE TRIGGER report_rollup_immutable
  BEFORE UPDATE OR DELETE ON production.report_rollup
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 2.13 production.export_job
CREATE TABLE production.export_job (
  export_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  actor_id text NOT NULL CHECK (length(btrim(actor_id)) BETWEEN 1 AND 160),
  report_kind text NOT NULL CHECK (length(btrim(report_kind)) BETWEEN 1 AND 64),
  format text NOT NULL CHECK (format IN ('csv', 'json')),
  filters jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(filters) = 'object'),
  row_count integer NOT NULL CHECK (row_count >= 0),
  byte_size bigint NOT NULL CHECK (byte_size >= 0),
  metric_version text NOT NULL CHECK (length(btrim(metric_version)) BETWEEN 1 AND 64),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL CHECK (expires_at > created_at)
);

-- =========================================================================
-- 3. ENABLE + FORCE ROW LEVEL SECURITY and base policies on all 13 tables
-- =========================================================================
-- =========================================================================
-- 4. ctx.* scoped read functions (owned by sw_ctx)
-- =========================================================================
GRANT SELECT ON
  production.printer_profile,
  production.attempt,
  production.run_observation,
  production.lifecycle_fact,
  production.telemetry_sample,
  production.telemetry_ingest_loss
TO sw_ctx;
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE FUNCTION ctx.production_meters_list(p_project text DEFAULT NULL) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() = 'user' AND ctx.has('production.meters.view', 1::smallint) THEN
      jsonb_build_object(
        'outcome', 'ok',
        'meters', coalesce((
          SELECT jsonb_agg(
            jsonb_build_object(
              'meter_id', m.meter_id,
              'owner_id', m.owner_id,
              'project_key', m.project_key,
              'pool_id', m.pool_id,
              'parent_meter_id', m.parent_meter_id,
              'name', m.name,
              'protocol', m.protocol,
              'endpoint_ref', m.endpoint_ref,
              'unit', m.unit,
              'counter_width_bits', m.counter_width_bits,
              'calibration_revision', m.calibration_revision,
              'accuracy_envelope_pct', m.accuracy_envelope_pct,
              'read_only_verified', m.read_only_verified,
              'enabled', m.enabled,
              'revision', m.revision,
              'bindings', coalesce((
                SELECT jsonb_agg(
                  jsonb_build_object(
                    'binding_id', b.binding_id,
                    'target_kind', b.target_kind,
                    'target_id', b.target_id,
                    'effective_from', b.effective_from,
                    'effective_to', b.effective_to,
                    'revision', b.revision,
                    'reviewer_id', b.reviewer_id
                  )
                  ORDER BY b.effective_from DESC
                )
                FROM production.meter_binding b
                WHERE b.meter_id = m.meter_id
              ), '[]'::jsonb)
            )
            ORDER BY m.name, m.meter_id
          )
          FROM production.meter_source m
          WHERE ctx.production_visible(m.owner_id)
            AND ctx.production_scope_match(m.owner_id, nullif(m.project_key, ''), m.pool_id)
            AND (p_project IS NULL OR m.project_key = p_project)
        ), '[]'::jsonb)
      )
    ELSE '{"outcome":"denied"}'::jsonb
  END
$$;

CREATE FUNCTION ctx.production_telemetry_query(
  p_source text DEFAULT NULL,
  p_from timestamptz DEFAULT NULL,
  p_to timestamptz DEFAULT NULL,
  p_limit integer DEFAULT 100,
  p_offset integer DEFAULT 0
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

CREATE FUNCTION ctx.production_energy_intervals_query(
  p_meter_id uuid DEFAULT NULL,
  p_from timestamptz DEFAULT NULL,
  p_to timestamptz DEFAULT NULL,
  p_limit integer DEFAULT 100,
  p_offset integer DEFAULT 0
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
        'intervals', coalesce((
          SELECT jsonb_agg(row_obj ORDER BY start_utc ASC, interval_id ASC)
          FROM (
            SELECT
              ei.start_utc,
              ei.interval_id,
              jsonb_build_object(
                'interval_id', ei.interval_id,
                'owner_id', ei.owner_id,
                'project_key', ei.project_key,
                'meter_id', ei.meter_id,
                'parent_meter_id', ei.parent_meter_id,
                'binding_id', ei.binding_id,
                'binding_revision', ei.binding_revision,
                'tariff_id', ei.tariff_id,
                'tariff_revision', ei.tariff_revision,
                'start_utc', ei.start_utc,
                'end_utc', ei.end_utc,
                'local_zone', ei.local_zone,
                'dst_fold', ei.dst_fold,
                'method', ei.method,
                'source_total_wh', ei.source_total_wh,
                'gap_seconds', ei.gap_seconds,
                'known_seconds', ei.known_seconds,
                'quality', ei.quality,
                'calibration_revision', ei.calibration_revision,
                'calc_version', ei.calc_version,
                'correction_of', ei.correction_of,
                'provisional_until', ei.provisional_until,
                'allocations', coalesce((
                  SELECT jsonb_agg(
                    jsonb_build_object(
                      'allocation_id', ea.allocation_id,
                      'attempt_id', ea.attempt_id,
                      'printer_id', ea.printer_id,
                      'bucket', ea.bucket,
                      'attribution_kind', ea.attribution_kind,
                      'energy_wh', ea.energy_wh,
                      'rate_per_kwh', ea.rate_per_kwh,
                      'currency', ea.currency,
                      'energy_cost', ea.energy_cost,
                      'calc_version', ea.calc_version,
                      'uncertainty_note', ea.uncertainty_note
                    )
                    ORDER BY ea.allocation_id
                  )
                  FROM production.energy_allocation ea
                  WHERE ea.interval_id = ei.interval_id
                ), '[]'::jsonb)
              ) AS row_obj
            FROM production.energy_interval ei
            JOIN production.meter_source ms ON ms.meter_id = ei.meter_id
            WHERE ctx.production_visible(ei.owner_id)
              AND ctx.production_scope_match(ei.owner_id, nullif(ei.project_key, ''), ms.pool_id)
              AND (p_meter_id IS NULL OR ei.meter_id = p_meter_id)
              AND (p_from IS NULL OR ei.end_utc > p_from)
              AND (p_to IS NULL OR ei.start_utc < p_to)
              AND NOT EXISTS (
                SELECT 1 FROM production.energy_interval sup
                WHERE sup.correction_of = ei.interval_id
                  AND sup.owner_id = ei.owner_id
                  AND sup.meter_id = ei.meter_id
              )
            ORDER BY ei.start_utc ASC, ei.interval_id ASC
            LIMIT coalesce(p_limit, 100)
            OFFSET coalesce(p_offset, 0)
          ) sub
        ), '[]'::jsonb)
      )
  END
$$;

CREATE FUNCTION ctx.production_maintenance_list(p_printer text DEFAULT NULL) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() <> 'user' OR NOT (
      ctx.has('production.fleet.view', 1::smallint) OR ctx.has('production.maintenance.manage', 1::smallint)
    ) THEN
      '{"outcome":"denied"}'::jsonb
    ELSE
      jsonb_build_object(
        'outcome', 'ok',
        'schedules', coalesce((
          SELECT jsonb_agg(
            jsonb_build_object(
              'schedule_id', s.schedule_id,
              'owner_id', s.owner_id,
              'project_key', s.project_key,
              'printer_id', s.printer_id,
              'name', s.name,
              'trigger_kind', s.trigger_kind,
              'interval_value', s.interval_value,
              'checklist_version', s.checklist_version,
              'checklist_schema', s.checklist_schema,
              'enforce_lock', s.enforce_lock,
              'active', s.active,
              'revision', s.revision,
              'last_service_counter', s.last_service_counter,
              'last_service_at', s.last_service_at,
              'active_due', (
                SELECT jsonb_build_object(
                  'due_id', d.due_id,
                  'due_at', d.due_at,
                  'counter_at_due', d.counter_at_due,
                  'state', d.state,
                  'override_reviewer', d.override_reviewer,
                  'override_reason', d.override_reason,
                  'override_expires_at', d.override_expires_at
                )
                FROM production.maintenance_due d
                WHERE d.schedule_id = s.schedule_id AND d.state IN ('due', 'locked', 'overridden')
                LIMIT 1
              )
            )
            ORDER BY s.printer_id, s.name
          )
          FROM production.maintenance_schedule s
          JOIN production.printer_profile p ON p.printer_id = s.printer_id
          WHERE ctx.production_visible(s.owner_id)
            AND ctx.production_scope_match(s.owner_id, nullif(s.project_key, ''), p.pool_id)
            AND (p_printer IS NULL OR s.printer_id = p_printer)
        ), '[]'::jsonb),
        'counters', coalesce((
          SELECT jsonb_agg(
            jsonb_build_object(
              'printer_id', c.printer_id,
              'counter_kind', c.counter_kind,
              'total_value', c.total_value,
              'last_raw_reading', c.last_raw_reading,
              'last_source', c.last_source,
              'last_observed_at', c.last_observed_at
            )
            ORDER BY c.printer_id, c.counter_kind
          )
          FROM production.maintenance_counter c
          JOIN production.printer_profile p ON p.printer_id = c.printer_id
          WHERE ctx.production_visible(c.owner_id)
            AND ctx.production_scope_match(c.owner_id, nullif(c.project_key, ''), p.pool_id)
            AND (p_printer IS NULL OR c.printer_id = p_printer)
        ), '[]'::jsonb),
        'service_logs', coalesce((
          SELECT jsonb_agg(log_obj ORDER BY recorded_at DESC)
          FROM (
            SELECT
              l.recorded_at,
              jsonb_build_object(
                'log_id', l.log_id,
                'schedule_id', l.schedule_id,
                'printer_id', l.printer_id,
                'checklist_version', l.checklist_version,
                'checklist_result', l.checklist_result,
                'calibration_ref', l.calibration_ref,
                'actor', l.actor,
                'recorded_at', l.recorded_at
              ) AS log_obj
            FROM production.maintenance_service_log l
            JOIN production.printer_profile p ON p.printer_id = l.printer_id
            WHERE ctx.production_visible(l.owner_id)
              AND ctx.production_scope_match(l.owner_id, nullif(l.project_key, ''), p.pool_id)
              AND (p_printer IS NULL OR l.printer_id = p_printer)
            ORDER BY l.recorded_at DESC
            LIMIT 50
          ) sub
        ), '[]'::jsonb)
      )
  END
$$;

CREATE FUNCTION ctx.production_report_query(
  p_report_kind text DEFAULT NULL,
  p_from timestamptz DEFAULT NULL,
  p_to timestamptz DEFAULT NULL,
  p_limit integer DEFAULT 50,
  p_offset integer DEFAULT 0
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
        'reports', coalesce((
          SELECT jsonb_agg(row_obj ORDER BY period_end DESC, version DESC)
          FROM (
            SELECT
              r.period_end,
              r.version,
              jsonb_build_object(
                'rollup_id', r.rollup_id,
                'owner_id', r.owner_id,
                'project_key', r.project_key,
                'scope_digest', r.scope_digest,
                'report_kind', r.report_kind,
                'period_start', r.period_start,
                'period_end', r.period_end,
                'iana_timezone', r.iana_timezone,
                'currency', r.currency,
                'status', r.status,
                'version', r.version,
                'predecessor_id', r.predecessor_id,
                'calc_version', r.calc_version,
                'coverage', r.coverage,
                'metrics', r.metrics,
                'evidence_horizon_ok', r.evidence_horizon_ok,
                'unavailable_reasons', r.unavailable_reasons,
                'provisional_until', r.provisional_until,
                'recorded_at', r.recorded_at,
                'reviewer_id', r.reviewer_id,
                'correction_reason', r.correction_reason
              ) AS row_obj
            FROM production.report_rollup r
            WHERE ctx.production_visible(r.owner_id)
              AND ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), NULL)
              AND (p_report_kind IS NULL OR r.report_kind = p_report_kind)
              AND (p_from IS NULL OR r.period_end > p_from)
              AND (p_to IS NULL OR r.period_start < p_to)
            ORDER BY r.period_end DESC, r.version DESC
            LIMIT coalesce(p_limit, 50)
            OFFSET coalesce(p_offset, 0)
          ) sub
        ), '[]'::jsonb)
      )
  END
$$;

CREATE FUNCTION ctx.production_export_get(p_export_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() <> 'user' OR NOT ctx.has('production.analytics.export', 1::smallint) THEN
      '{"outcome":"denied"}'::jsonb
    ELSE
      coalesce((
        SELECT jsonb_build_object(
          'outcome', 'ok',
          'export', jsonb_build_object(
            'export_id', e.export_id,
            'owner_id', e.owner_id,
            'project_key', e.project_key,
            'actor_id', e.actor_id,
            'report_kind', e.report_kind,
            'format', e.format,
            'filters', e.filters,
            'row_count', e.row_count,
            'byte_size', e.byte_size,
            'metric_version', e.metric_version,
            'created_at', e.created_at,
            'expires_at', e.expires_at,
            'expired', e.expires_at <= clock_timestamp()
          )
        )
        FROM production.export_job e
        WHERE e.export_id = p_export_id
          AND ctx.production_visible(e.owner_id)
          AND ctx.production_scope_match(e.owner_id, nullif(e.project_key, ''), NULL)
      ), '{"outcome":"not_found"}'::jsonb)
  END
$$;

REVOKE ALL ON FUNCTION
  ctx.production_meters_list(text),
  ctx.production_telemetry_query(text, timestamptz, timestamptz, integer, integer),
  ctx.production_energy_intervals_query(uuid, timestamptz, timestamptz, integer, integer),
  ctx.production_maintenance_list(text),
  ctx.production_report_query(text, timestamptz, timestamptz, integer, integer),
  ctx.production_export_get(uuid)
FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
  ctx.production_meters_list(text),
  ctx.production_telemetry_query(text, timestamptz, timestamptz, integer, integer),
  ctx.production_energy_intervals_query(uuid, timestamptz, timestamptz, integer, integer),
  ctx.production_maintenance_list(text),
  ctx.production_report_query(text, timestamptz, timestamptz, integer, integer),
  ctx.production_export_get(uuid)
TO sw_service_r, sw_service_w, sw_web_r;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- =========================================================================
-- 5. api.* write & lifecycle functions (owned by sw_owner)
-- =========================================================================

-- 5.1 api.production_ingest_samples
CREATE FUNCTION api.production_ingest_samples(p_batch jsonb) RETURNS jsonb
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

  FOR v_item IN SELECT value FROM jsonb_array_elements(p_batch) LOOP
    IF jsonb_typeof(v_item) <> 'object' THEN
      RETURN '{"outcome":"invalid"}'::jsonb;
    END IF;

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

-- 5.2 api.production_prune_telemetry_samples
CREATE FUNCTION api.production_prune_telemetry_samples(
  p_now timestamptz DEFAULT clock_timestamp(),
  p_limit integer DEFAULT 1000
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_pruned integer := 0;
  v_cap integer := least(greatest(coalesce(p_limit, 1000), 1), 10000);
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_telemetry_ingest' THEN
    RAISE insufficient_privilege;
  END IF;

  WITH doomed AS (
    SELECT s.sample_id
    FROM production.telemetry_sample s
    WHERE s.retain_until <= p_now
      AND (
        s.attempt_id IS NULL
        OR NOT EXISTS (
          SELECT 1
          FROM production.attempt a
          JOIN production.plate pl ON pl.plate_id = a.plate_id
          JOIN production.job j ON j.job_id = pl.job_id
          WHERE a.attempt_id = s.attempt_id AND j.recovery_held
        )
      )
    ORDER BY s.retain_until ASC
    LIMIT v_cap
  )
  DELETE FROM production.telemetry_sample s
  USING doomed d
  WHERE s.sample_id = d.sample_id;

  GET DIAGNOSTICS v_pruned = ROW_COUNT;
  RETURN jsonb_build_object('outcome', 'ok', 'pruned', v_pruned);
END $$;

-- 5.3 api.production_register_meter
CREATE FUNCTION api.production_register_meter(
  p_owner_id text,
  p_project_key text,
  p_pool_id text,
  p_parent_meter_id uuid,
  p_name text,
  p_protocol text,
  p_endpoint_ref text,
  p_unit text,
  p_counter_width_bits smallint,
  p_calibration_revision text,
  p_accuracy_envelope_pct numeric,
  p_read_only_verified boolean,
  p_enabled boolean DEFAULT false
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text;
  v_meter_id uuid;
  v_parent_owner text;
  v_parent_proj text;
  v_parent_pool text;
BEGIN
  SELECT actor_id INTO v_actor
  FROM ctx.production_effective_actor('production.meters.manage', 2::smallint, NULL, NULL, NULL, NULL)
  LIMIT 1;
  IF v_actor IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_owner_id IS NULL OR NOT ctx.production_visible(p_owner_id)
    OR NOT ctx.production_scope_match(p_owner_id, nullif(p_project_key, ''), p_pool_id) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_read_only_verified IS NOT TRUE
    OR p_protocol NOT IN ('local_pdu_ro', 'shelly_ro', 'tasmota_ro', 'ha_ro', 'fixture_ro')
    OR p_unit NOT IN ('Wh', 'kWh', 'W') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF p_parent_meter_id IS NOT NULL THEN
    SELECT pm.owner_id, pm.project_key, pm.pool_id
    INTO v_parent_owner, v_parent_proj, v_parent_pool
    FROM production.meter_source pm
    WHERE pm.meter_id = p_parent_meter_id;
    IF NOT FOUND THEN
      RETURN '{"outcome":"invalid"}'::jsonb;
    END IF;
    IF v_parent_owner IS DISTINCT FROM p_owner_id
      OR NOT ctx.production_visible(v_parent_owner)
      OR NOT ctx.production_scope_match(v_parent_owner, nullif(v_parent_proj, ''), v_parent_pool) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END IF;

  INSERT INTO production.meter_source (
    owner_id, project_key, pool_id, parent_meter_id, name, protocol,
    endpoint_ref, unit, counter_width_bits, calibration_revision,
    accuracy_envelope_pct, read_only_verified, enabled
  ) VALUES (
    p_owner_id, coalesce(p_project_key, ''), nullif(p_pool_id, ''), p_parent_meter_id,
    p_name, p_protocol, p_endpoint_ref, p_unit, p_counter_width_bits,
    p_calibration_revision, p_accuracy_envelope_pct, true, coalesce(p_enabled, false)
  )
  RETURNING meter_id INTO v_meter_id;

  RETURN jsonb_build_object('outcome', 'created', 'meter_id', v_meter_id, 'revision', 1);
END $$;

-- 5.4 api.production_bind_meter
CREATE FUNCTION api.production_bind_meter(
  p_meter_id uuid,
  p_target_kind text,
  p_target_id text,
  p_effective_from timestamptz,
  p_effective_to timestamptz,
  p_site_evidence text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text;
  m production.meter_source%ROWTYPE;
  v_rev bigint;
  v_binding_id uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  SELECT actor_id INTO v_actor
  FROM ctx.production_effective_actor('production.meters.manage', 2::smallint, NULL, NULL, NULL, NULL)
  LIMIT 1;
  IF v_actor IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  SELECT * INTO m FROM production.meter_source WHERE meter_id = p_meter_id FOR SHARE;
  IF m.meter_id IS NULL OR NOT ctx.production_visible(m.owner_id)
    OR NOT ctx.production_scope_match(m.owner_id, nullif(m.project_key, ''), m.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;

  IF p_target_kind NOT IN ('printer', 'circuit', 'pool')
    OR p_target_id IS NULL OR length(btrim(p_target_id)) NOT BETWEEN 1 AND 160
    OR p_effective_from IS NULL
    OR (p_effective_to IS NOT NULL AND p_effective_to <= p_effective_from)
    OR p_site_evidence IS NULL OR length(btrim(p_site_evidence)) NOT BETWEEN 1 AND 1000 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  SELECT coalesce(max(revision), 0) + 1 INTO v_rev
  FROM production.meter_binding
  WHERE meter_id = p_meter_id;

  INSERT INTO production.meter_binding (
    meter_id, owner_id, project_key, target_kind, target_id,
    effective_from, effective_to, revision, reviewer_id, site_evidence,
    recorded_at, retain_until
  ) VALUES (
    p_meter_id, m.owner_id, m.project_key, p_target_kind, p_target_id,
    p_effective_from, p_effective_to, v_rev, v_actor, p_site_evidence,
    v_now, greatest(v_now, coalesce(p_effective_to, v_now)) + interval '13 months'
  )
  RETURNING binding_id INTO v_binding_id;

  RETURN jsonb_build_object('outcome', 'created', 'binding_id', v_binding_id, 'revision', v_rev);
EXCEPTION WHEN exclusion_violation THEN
  RETURN '{"outcome":"conflict"}'::jsonb;
END $$;

-- 5.5 api.production_tariff_create
CREATE FUNCTION api.production_tariff_create(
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

-- 5.6 api.production_commit_energy_intervals
CREATE FUNCTION api.production_commit_energy_intervals(
  p_intervals jsonb,
  p_allocations jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_is_task boolean := coalesce(ctx.task() = 'production_analytics_rollup', false);
  v_actor text;
  v_is_reviewer boolean := false;
  v_item jsonb;
  v_alloc jsonb;
  v_int_count integer := 0;
  v_alloc_count integer := 0;
  v_iid uuid;
  v_alloc_iid uuid;
  v_owner text;
  v_meter_id uuid;
  v_parent_meter_id uuid;
  v_binding_id uuid;
  v_tariff_id uuid;
  v_correction_of uuid;
  v_attempt_id uuid;
  v_printer_id text;
  v_target_owner text;
  v_inserted_ids uuid[] := ARRAY[]::uuid[];
  v_total numeric(18, 6);
  v_alloc_sum numeric(18, 6);
  v_now timestamptz := clock_timestamp();
BEGIN
  IF NOT v_is_task THEN
    SELECT actor_id INTO v_actor
    FROM ctx.production_effective_actor('production.meters.manage', 2::smallint, NULL, NULL, NULL, NULL)
    LIMIT 1;
    v_is_reviewer := (v_actor IS NOT NULL);
  END IF;
  IF NOT v_is_task AND NOT v_is_reviewer THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_intervals IS NULL OR jsonb_typeof(p_intervals) <> 'array'
    OR p_allocations IS NULL OR jsonb_typeof(p_allocations) <> 'array' THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  IF v_is_reviewer AND NOT v_is_task THEN
    FOR v_item IN SELECT value FROM jsonb_array_elements(p_intervals) LOOP
      IF NOT ctx.production_visible(v_item->>'owner_id')
        OR NOT ctx.production_scope_match(v_item->>'owner_id', nullif(v_item->>'project_key', ''), NULL) THEN
        RETURN '{"outcome":"denied"}'::jsonb;
      END IF;
    END LOOP;

    FOR v_alloc IN SELECT value FROM jsonb_array_elements(p_allocations) LOOP
      IF NOT ctx.production_visible(v_alloc->>'owner_id')
        OR NOT ctx.production_scope_match(v_alloc->>'owner_id', nullif(v_alloc->>'project_key', ''), NULL) THEN
        RETURN '{"outcome":"denied"}'::jsonb;
      END IF;
    END LOOP;
  END IF;

  FOR v_item IN SELECT value FROM jsonb_array_elements(p_intervals) LOOP
    v_owner := v_item->>'owner_id';
    IF v_owner IS NULL OR length(btrim(v_owner)) = 0 THEN
      RETURN '{"outcome":"invalid"}'::jsonb;
    END IF;
    v_meter_id := nullif(v_item->>'meter_id', '')::uuid;
    IF v_meter_id IS NULL OR NOT EXISTS (
      SELECT 1 FROM production.meter_source ms
      WHERE ms.meter_id = v_meter_id AND ms.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
    v_parent_meter_id := nullif(v_item->>'parent_meter_id', '')::uuid;
    IF v_parent_meter_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.meter_source ms
      WHERE ms.meter_id = v_parent_meter_id AND ms.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
    v_binding_id := nullif(v_item->>'binding_id', '')::uuid;
    IF v_binding_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.meter_binding mb
      WHERE mb.binding_id = v_binding_id AND mb.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
    v_tariff_id := nullif(v_item->>'tariff_id', '')::uuid;
    IF v_tariff_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.tariff_version tv
      WHERE tv.tariff_id = v_tariff_id AND tv.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
    v_correction_of := nullif(v_item->>'correction_of', '')::uuid;
    IF v_correction_of IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.energy_interval ei
      WHERE ei.interval_id = v_correction_of AND ei.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END LOOP;

  FOR v_alloc IN SELECT value FROM jsonb_array_elements(p_allocations) LOOP
    v_owner := v_alloc->>'owner_id';
    IF v_owner IS NULL OR length(btrim(v_owner)) = 0 THEN
      RETURN '{"outcome":"invalid"}'::jsonb;
    END IF;
    v_attempt_id := nullif(v_alloc->>'attempt_id', '')::uuid;
    IF v_attempt_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.attempt att
      WHERE att.attempt_id = v_attempt_id AND att.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
    v_printer_id := nullif(v_alloc->>'printer_id', '');
    IF v_printer_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.printer_profile pp
      WHERE pp.printer_id = v_printer_id AND pp.owner_id = v_owner
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END LOOP;

  FOR v_item IN SELECT value FROM jsonb_array_elements(p_intervals) LOOP
    v_iid := coalesce(nullif(v_item->>'interval_id', '')::uuid, gen_random_uuid());

    INSERT INTO production.energy_interval (
      interval_id, owner_id, project_key, meter_id, parent_meter_id,
      binding_id, binding_revision, tariff_id, tariff_revision,
      start_utc, end_utc, local_zone, dst_fold, method,
      source_total_wh, start_counter_wh, end_counter_wh, start_power_w, end_power_w,
      gap_seconds, known_seconds, quality, calibration_revision, calc_version,
      correction_of, reviewer_id, reason, provisional_until, recorded_at, retain_until
    ) VALUES (
      v_iid,
      v_item->>'owner_id',
      coalesce(v_item->>'project_key', ''),
      (v_item->>'meter_id')::uuid,
      nullif(v_item->>'parent_meter_id', '')::uuid,
      nullif(v_item->>'binding_id', '')::uuid,
      nullif(v_item->>'binding_revision', '')::bigint,
      nullif(v_item->>'tariff_id', '')::uuid,
      nullif(v_item->>'tariff_revision', '')::bigint,
      (v_item->>'start_utc')::timestamptz,
      (v_item->>'end_utc')::timestamptz,
      v_item->>'local_zone',
      (v_item->>'dst_fold')::smallint,
      v_item->>'method',
      nullif(v_item->>'source_total_wh', '')::numeric(18, 6),
      nullif(v_item->>'start_counter_wh', '')::numeric(18, 6),
      nullif(v_item->>'end_counter_wh', '')::numeric(18, 6),
      nullif(v_item->>'start_power_w', '')::numeric(18, 6),
      nullif(v_item->>'end_power_w', '')::numeric(18, 6),
      coalesce(nullif(v_item->>'gap_seconds', '')::numeric(18, 3), 0),
      coalesce(nullif(v_item->>'known_seconds', '')::numeric(18, 3), 0),
      v_item->>'quality',
      v_item->>'calibration_revision',
      v_item->>'calc_version',
      nullif(v_item->>'correction_of', '')::uuid,
      coalesce(nullif(v_item->>'reviewer_id', ''), CASE WHEN v_is_reviewer THEN v_actor ELSE NULL END),
      nullif(v_item->>'reason', ''),
      coalesce(nullif(v_item->>'provisional_until', '')::timestamptz, (v_item->>'end_utc')::timestamptz + interval '7 days'),
      v_now,
      greatest((v_item->>'end_utc')::timestamptz + interval '13 months', coalesce(nullif(v_item->>'retain_until', '')::timestamptz, (v_item->>'end_utc')::timestamptz + interval '13 months'))
    );
    v_inserted_ids := array_append(v_inserted_ids, v_iid);
    v_int_count := v_int_count + 1;

    IF nullif(v_item->>'correction_of', '') IS NOT NULL THEN
      INSERT INTO production.private_event (
        kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload
      ) VALUES (
        'energy.revised',
        v_item->>'owner_id',
        nullif(v_item->>'project_key', ''),
        NULL,
        NULL,
        v_now,
        'energy_attribution',
        v_iid::text,
        jsonb_build_object(
          'interval_id', v_iid,
          'correction_of', v_item->>'correction_of',
          'meter_id', v_item->>'meter_id',
          'reason', v_item->>'reason'
        )
      );
    END IF;
  END LOOP;

  FOR v_alloc IN SELECT value FROM jsonb_array_elements(p_allocations) LOOP
    v_alloc_iid := nullif(v_alloc->>'interval_id', '')::uuid;
    IF v_alloc_iid IS NULL OR NOT (v_alloc_iid = ANY(v_inserted_ids)) THEN
      RAISE EXCEPTION 'allocation interval_id not in batch' USING ERRCODE = '22023';
    END IF;

    SELECT ei.owner_id INTO v_target_owner
    FROM production.energy_interval ei
    WHERE ei.interval_id = v_alloc_iid;

    IF v_target_owner IS DISTINCT FROM (v_alloc->>'owner_id') THEN
      RAISE EXCEPTION 'allocation owner_id mismatch' USING ERRCODE = '42501';
    END IF;

    INSERT INTO production.energy_allocation (
      allocation_id, interval_id, owner_id, project_key, attempt_id, printer_id,
      bucket, attribution_kind, energy_wh, rate_per_kwh, currency, energy_cost,
      calc_version, uncertainty_note
    ) VALUES (
      coalesce(nullif(v_alloc->>'allocation_id', '')::uuid, gen_random_uuid()),
      v_alloc_iid,
      v_alloc->>'owner_id',
      coalesce(v_alloc->>'project_key', ''),
      nullif(v_alloc->>'attempt_id', '')::uuid,
      nullif(v_alloc->>'printer_id', ''),
      v_alloc->>'bucket',
      v_alloc->>'attribution_kind',
      (v_alloc->>'energy_wh')::numeric(18, 6),
      nullif(v_alloc->>'rate_per_kwh', '')::numeric(18, 6),
      nullif(v_alloc->>'currency', ''),
      nullif(v_alloc->>'energy_cost', '')::numeric(18, 6),
      v_alloc->>'calc_version',
      nullif(v_alloc->>'uncertainty_note', '')
    );
    v_alloc_count := v_alloc_count + 1;
  END LOOP;

  -- Conservation invariant: for every interval in this batch with non-null source_total_wh,
  -- SUM(energy_wh) across allocations must equal source_total_wh exactly.
  FOREACH v_iid IN ARRAY v_inserted_ids LOOP
    SELECT ei.source_total_wh INTO v_total
    FROM production.energy_interval ei
    WHERE ei.interval_id = v_iid;

    IF v_total IS NOT NULL THEN
      SELECT coalesce(sum(ea.energy_wh), 0::numeric(18, 6)) INTO v_alloc_sum
      FROM production.energy_allocation ea
      WHERE ea.interval_id = v_iid;

      IF v_alloc_sum IS DISTINCT FROM v_total THEN
        RAISE EXCEPTION 'energy conservation violated' USING ERRCODE = '22023';
      END IF;
    END IF;
  END LOOP;

  RETURN jsonb_build_object('outcome', 'ok', 'intervals', v_int_count, 'allocations', v_alloc_count);
END $$;

-- 5.7 api.production_maintenance_schedule_upsert
CREATE FUNCTION api.production_maintenance_schedule_upsert(
  p_printer_id text,
  p_name text,
  p_trigger_kind text,
  p_interval_value numeric,
  p_checklist_schema jsonb,
  p_enforce_lock boolean DEFAULT true,
  p_active boolean DEFAULT true
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  p production.printer_profile%ROWTYPE;
  actor text;
  v_schedule_id uuid;
  v_rev bigint;
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO p FROM production.printer_profile WHERE printer_id = p_printer_id FOR SHARE;
  actor := ctx.production_readiness_actor('production.maintenance.manage', p.owner_id);
  IF p.printer_id IS NULL OR actor IS NULL
    OR NOT ctx.production_scope_match(p.owner_id, p.project_id, p.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF p_name IS NULL OR length(btrim(p_name)) NOT BETWEEN 1 AND 160
    OR p_trigger_kind NOT IN ('hours', 'cycles', 'grams', 'calendar_days')
    OR p_interval_value IS NULL OR p_interval_value <= 0
    OR p_checklist_schema IS NULL OR jsonb_typeof(p_checklist_schema) NOT IN ('object', 'array') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  INSERT INTO production.maintenance_schedule (
    owner_id, project_key, printer_id, name, trigger_kind, interval_value,
    checklist_version, checklist_schema, enforce_lock, active
  ) VALUES (
    p.owner_id, coalesce(p.project_id, ''), p_printer_id, p_name, p_trigger_kind,
    p_interval_value, 1, p_checklist_schema, coalesce(p_enforce_lock, true), coalesce(p_active, true)
  )
  ON CONFLICT (printer_id, name) DO UPDATE SET
    trigger_kind = excluded.trigger_kind,
    interval_value = excluded.interval_value,
    checklist_version = CASE
      WHEN production.maintenance_schedule.checklist_schema IS DISTINCT FROM excluded.checklist_schema
      THEN production.maintenance_schedule.checklist_version + 1
      ELSE production.maintenance_schedule.checklist_version
    END,
    checklist_schema = excluded.checklist_schema,
    enforce_lock = excluded.enforce_lock,
    active = excluded.active,
    revision = production.maintenance_schedule.revision + 1,
    updated_at = clock_timestamp()
  RETURNING schedule_id, revision INTO v_schedule_id, v_rev;

  RETURN jsonb_build_object('outcome', 'ok', 'schedule_id', v_schedule_id, 'revision', v_rev);
END $$;

-- 5.8 api.production_maintenance_counter_advance
CREATE FUNCTION api.production_maintenance_counter_advance(
  p_printer_id text,
  p_counter_kind text,
  p_raw_reading numeric,
  p_source text,
  p_observed_at timestamptz DEFAULT clock_timestamp()
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  p production.printer_profile%ROWTYPE;
  cur_row production.maintenance_counter%ROWTYPE;
  v_is_task boolean := coalesce(ctx.task() IN ('production_maintenance_tick', 'production_telemetry_ingest'), false);
  v_actor text;
  v_delta numeric(18, 3);
  v_new_total numeric(18, 3);
BEGIN
  IF NOT v_is_task THEN
    SELECT actor_id INTO v_actor
    FROM ctx.production_effective_actor('production.maintenance.manage', 2::smallint, NULL, NULL, NULL, NULL)
    LIMIT 1;
    IF v_actor IS NULL THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END IF;
  IF p_counter_kind NOT IN ('hours', 'cycles', 'grams') OR p_raw_reading IS NULL OR p_raw_reading < 0 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  SELECT * INTO p FROM production.printer_profile WHERE printer_id = p_printer_id FOR SHARE;
  IF p.printer_id IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF NOT v_is_task THEN
    IF NOT ctx.production_visible(p.owner_id)
      OR NOT ctx.production_scope_match(p.owner_id, p.project_id, p.pool_id) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END IF;

  SELECT * INTO cur_row FROM production.maintenance_counter
  WHERE printer_id = p_printer_id AND counter_kind = p_counter_kind FOR UPDATE;

  IF NOT FOUND THEN
    v_new_total := p_raw_reading::numeric(18, 3);
    INSERT INTO production.maintenance_counter (
      printer_id, counter_kind, owner_id, project_key, total_value,
      last_raw_reading, last_source, last_observed_at
    ) VALUES (
      p_printer_id, p_counter_kind, p.owner_id, coalesce(p.project_id, ''),
      v_new_total, p_raw_reading::numeric(18, 3), p_source, p_observed_at
    );
  ELSE
    IF cur_row.last_raw_reading IS NULL OR p_raw_reading < cur_row.last_raw_reading THEN
      v_delta := p_raw_reading::numeric(18, 3);
    ELSE
      v_delta := (p_raw_reading - cur_row.last_raw_reading)::numeric(18, 3);
    END IF;
    v_new_total := cur_row.total_value + v_delta;
    UPDATE production.maintenance_counter
    SET total_value = v_new_total,
        last_raw_reading = p_raw_reading::numeric(18, 3),
        last_source = p_source,
        last_observed_at = p_observed_at
    WHERE printer_id = p_printer_id AND counter_kind = p_counter_kind;
  END IF;

  RETURN jsonb_build_object('outcome', 'ok', 'total_value', v_new_total);
END $$;

-- 5.9 api.production_maintenance_evaluate
CREATE FUNCTION api.production_maintenance_evaluate(
  p_now timestamptz DEFAULT clock_timestamp(),
  p_enforce_locks boolean DEFAULT true
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  s RECORD;
  v_cur_val numeric(18, 3);
  v_is_due boolean;
  v_due_id uuid;
  v_due_created integer := 0;
  v_locked integer := 0;
  v_target_state text;
  v_active_state text;
  g production.printer_guard%ROWTYPE;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_maintenance_tick' THEN
    RAISE insufficient_privilege;
  END IF;

  FOR s IN
    SELECT ms.*, p.pool_id, p.registry_generation
    FROM production.maintenance_schedule ms
    JOIN production.printer_profile p ON p.printer_id = ms.printer_id
    WHERE ms.active
    ORDER BY ms.printer_id, ms.schedule_id
  LOOP
    v_is_due := false;
    v_cur_val := 0;

    IF s.trigger_kind = 'calendar_days' THEN
      v_cur_val := extract(epoch FROM (p_now - coalesce(s.last_service_at, s.created_at))) / 86400.0;
      v_is_due := (v_cur_val >= s.interval_value);
    ELSE
      SELECT coalesce(mc.total_value, 0) INTO v_cur_val
      FROM production.maintenance_counter mc
      WHERE mc.printer_id = s.printer_id AND mc.counter_kind = s.trigger_kind;
      v_cur_val := coalesce(v_cur_val, 0);
      v_is_due := ((v_cur_val - s.last_service_counter) >= s.interval_value);
    END IF;

    IF v_is_due THEN
      v_target_state := CASE WHEN p_enforce_locks AND s.enforce_lock THEN 'locked' ELSE 'due' END;

      INSERT INTO production.maintenance_due (
        schedule_id, printer_id, owner_id, project_key, due_at, counter_at_due, state, updated_at
      ) VALUES (
        s.schedule_id, s.printer_id, s.owner_id, s.project_key, p_now, v_cur_val, v_target_state, p_now
      )
      ON CONFLICT (schedule_id) WHERE state IN ('due', 'locked', 'overridden') DO NOTHING
      RETURNING due_id INTO v_due_id;

      IF v_due_id IS NOT NULL THEN
        v_due_created := v_due_created + 1;
      END IF;

      -- Expire any overridden due item whose override_expires_at has passed
      UPDATE production.maintenance_due
      SET state = v_target_state, updated_at = p_now
      WHERE schedule_id = s.schedule_id
        AND state = 'overridden'
        AND override_expires_at IS NOT NULL
        AND override_expires_at <= p_now;

      v_active_state := NULL;
      SELECT md.state INTO v_active_state
      FROM production.maintenance_due md
      WHERE md.schedule_id = s.schedule_id
        AND md.state IN ('due', 'locked', 'overridden')
      LIMIT 1;

      IF p_enforce_locks AND s.enforce_lock AND v_active_state IN ('due', 'locked') THEN
        INSERT INTO production.printer_guard(printer_id, generation)
        VALUES (s.printer_id, s.registry_generation) ON CONFLICT DO NOTHING;

        SELECT * INTO STRICT g FROM production.printer_guard WHERE printer_id = s.printer_id FOR UPDATE;
        IF NOT g.maintenance_locked THEN
          UPDATE production.printer_guard
          SET maintenance_locked = true,
              maintenance_revision = maintenance_revision + 1,
              ready_snapshot = NULL,
              idle_epoch = idle_epoch + 1
          WHERE printer_id = s.printer_id;

          UPDATE production.readiness
          SET invalidated_at = p_now
          WHERE printer_id = s.printer_id AND consumed_at IS NULL AND invalidated_at IS NULL;

          INSERT INTO production.private_event (
            kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload
          ) VALUES (
            'maintenance.changed', s.owner_id, nullif(s.project_key, ''), s.pool_id, s.printer_id,
            p_now, 'maintenance_schedule', gen_random_uuid()::text,
            jsonb_build_object(
              'locked', true,
              'schedule_id', s.schedule_id,
              'reason', 'scheduled_maintenance_due',
              'revision', g.maintenance_revision + 1
            )
          );
          v_locked := v_locked + 1;
        END IF;
      END IF;
    END IF;
  END LOOP;

  RETURN jsonb_build_object('outcome', 'ok', 'due_created', v_due_created, 'locked', v_locked);
END $$;

-- 5.10 api.production_maintenance_complete
CREATE FUNCTION api.production_maintenance_complete(
  p_due_id uuid,
  p_checklist_result jsonb,
  p_calibration_ref text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  d production.maintenance_due%ROWTYPE;
  s production.maintenance_schedule%ROWTYPE;
  actor text;
  v_p_owner text;
  v_p_project text;
  v_p_pool text;
  v_log_id uuid;
  v_cur_val numeric(18, 3) := 0;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO d FROM production.maintenance_due WHERE due_id = p_due_id FOR UPDATE;
  IF d.due_id IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_readiness_actor('production.maintenance.manage', d.owner_id);
  IF actor IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT p.owner_id, p.project_id, p.pool_id
  INTO v_p_owner, v_p_project, v_p_pool
  FROM production.printer_profile p
  WHERE p.printer_id = d.printer_id;
  IF NOT FOUND OR NOT ctx.production_scope_match(v_p_owner, v_p_project, v_p_pool) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_checklist_result IS NULL OR jsonb_typeof(p_checklist_result) NOT IN ('object', 'array') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF d.state = 'completed' THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  SELECT * INTO STRICT s FROM production.maintenance_schedule WHERE schedule_id = d.schedule_id FOR UPDATE;

  IF s.trigger_kind <> 'calendar_days' THEN
    SELECT coalesce(mc.total_value, 0) INTO v_cur_val
    FROM production.maintenance_counter mc
    WHERE mc.printer_id = s.printer_id AND mc.counter_kind = s.trigger_kind;
    v_cur_val := coalesce(v_cur_val, 0);
  END IF;

  INSERT INTO production.maintenance_service_log (
    schedule_id, printer_id, owner_id, project_key, checklist_version,
    checklist_result, calibration_ref, actor, recorded_at
  ) VALUES (
    s.schedule_id, s.printer_id, s.owner_id, s.project_key, s.checklist_version,
    p_checklist_result, nullif(p_calibration_ref, ''), actor, v_now
  )
  RETURNING log_id INTO v_log_id;

  UPDATE production.maintenance_due
  SET state = 'completed',
      completion_ref = v_log_id,
      updated_at = v_now
  WHERE due_id = p_due_id;

  UPDATE production.maintenance_schedule
  SET last_service_counter = v_cur_val,
      last_service_at = v_now,
      updated_at = v_now
  WHERE schedule_id = s.schedule_id;

  RETURN jsonb_build_object('outcome', 'ok', 'log_id', v_log_id, 'due_id', p_due_id);
END $$;

-- 5.11 api.production_maintenance_override
CREATE FUNCTION api.production_maintenance_override(
  p_due_id uuid,
  p_reason text,
  p_expires_at timestamptz
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  d production.maintenance_due%ROWTYPE;
  actor text;
  v_p_owner text;
  v_p_project text;
  v_p_pool text;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO d FROM production.maintenance_due WHERE due_id = p_due_id FOR UPDATE;
  IF d.due_id IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_readiness_actor('production.maintenance.manage', d.owner_id);
  IF actor IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT p.owner_id, p.project_id, p.pool_id
  INTO v_p_owner, v_p_project, v_p_pool
  FROM production.printer_profile p
  WHERE p.printer_id = d.printer_id;
  IF NOT FOUND OR NOT ctx.production_scope_match(v_p_owner, v_p_project, v_p_pool) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512
    OR p_expires_at IS NULL OR p_expires_at <= v_now THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF d.state = 'completed' THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  UPDATE production.maintenance_due
  SET state = 'overridden',
      override_reviewer = actor,
      override_reason = p_reason,
      override_expires_at = p_expires_at,
      updated_at = v_now
  WHERE due_id = p_due_id;

  RETURN jsonb_build_object('outcome', 'ok', 'due_id', p_due_id, 'state', 'overridden');
END $$;

-- 5.12 api.production_report_publish
CREATE FUNCTION api.production_report_publish(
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

-- 5.13 api.production_export_create
CREATE FUNCTION api.production_export_create(
  p_owner_id text,
  p_project_key text,
  p_report_kind text,
  p_format text,
  p_filters jsonb,
  p_row_count integer,
  p_byte_size bigint,
  p_metric_version text,
  p_ttl_seconds integer DEFAULT 900
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text;
  v_export_id uuid;
  v_now timestamptz := clock_timestamp();
  v_exp timestamptz := v_now + make_interval(secs => greatest(coalesce(p_ttl_seconds, 900), 60));
BEGIN
  SELECT actor_id INTO v_actor
  FROM ctx.production_effective_actor('production.analytics.export', 2::smallint, NULL, NULL, NULL, NULL)
  LIMIT 1;
  IF v_actor IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_owner_id IS NULL OR NOT ctx.production_visible(p_owner_id)
    OR NOT ctx.production_scope_match(p_owner_id, nullif(p_project_key, ''), NULL) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_format NOT IN ('csv', 'json') OR p_row_count < 0 OR p_byte_size < 0 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  INSERT INTO production.export_job (
    owner_id, project_key, actor_id, report_kind, format, filters,
    row_count, byte_size, metric_version, created_at, expires_at
  ) VALUES (
    p_owner_id, coalesce(p_project_key, ''), v_actor, p_report_kind,
    p_format, coalesce(p_filters, '{}'::jsonb), p_row_count, p_byte_size,
    p_metric_version, v_now, v_exp
  )
  RETURNING export_id INTO v_export_id;

  RETURN jsonb_build_object('outcome', 'created', 'export_id', v_export_id, 'expires_at', v_exp);
END $$;

REVOKE ALL ON FUNCTION
  api.production_ingest_samples(jsonb),
  api.production_prune_telemetry_samples(timestamptz, integer),
  api.production_register_meter(text, text, text, uuid, text, text, text, text, smallint, text, numeric, boolean, boolean),
  api.production_bind_meter(uuid, text, text, timestamptz, timestamptz, text),
  api.production_tariff_create(text, text, text, text, text, timestamptz, timestamptz, jsonb),
  api.production_commit_energy_intervals(jsonb, jsonb),
  api.production_maintenance_schedule_upsert(text, text, text, numeric, jsonb, boolean, boolean),
  api.production_maintenance_counter_advance(text, text, numeric, text, timestamptz),
  api.production_maintenance_evaluate(timestamptz, boolean),
  api.production_maintenance_complete(uuid, jsonb, text),
  api.production_maintenance_override(uuid, text, timestamptz),
  api.production_report_publish(text, text, text, text, timestamptz, timestamptz, text, text, text, uuid, text, jsonb, jsonb, boolean, jsonb, timestamptz, text, text),
  api.production_export_create(text, text, text, text, jsonb, integer, bigint, text, integer)
FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
  api.production_ingest_samples(jsonb),
  api.production_prune_telemetry_samples(timestamptz, integer),
  api.production_register_meter(text, text, text, uuid, text, text, text, text, smallint, text, numeric, boolean, boolean),
  api.production_bind_meter(uuid, text, text, timestamptz, timestamptz, text),
  api.production_tariff_create(text, text, text, text, text, timestamptz, timestamptz, jsonb),
  api.production_commit_energy_intervals(jsonb, jsonb),
  api.production_maintenance_schedule_upsert(text, text, text, numeric, jsonb, boolean, boolean),
  api.production_maintenance_counter_advance(text, text, numeric, text, timestamptz),
  api.production_maintenance_evaluate(timestamptz, boolean),
  api.production_maintenance_complete(uuid, jsonb, text),
  api.production_maintenance_override(uuid, text, timestamptz),
  api.production_report_publish(text, text, text, text, timestamptz, timestamptz, text, text, text, uuid, text, jsonb, jsonb, boolean, jsonb, timestamptz, text, text),
  api.production_export_create(text, text, text, text, jsonb, integer, bigint, text, integer)
TO sw_service_w;
