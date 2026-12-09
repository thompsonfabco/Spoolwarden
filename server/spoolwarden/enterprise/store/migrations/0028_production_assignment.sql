-- kind: expand
-- Stage 4: Material-aware assignment rules, deterministic decisions, provisional load plans,
-- multi-spool reservations, live reconciliation audit, outbox cursor, and pool endpoint profiles.

-- 1. Immutable assignment rule revisions (PM-401)
CREATE TABLE production.assignment_rule_set (
  rule_set_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  logical_id uuid NOT NULL,
  revision bigint NOT NULL CHECK (revision > 0),
  owner_id text NOT NULL CHECK (length(btrim(owner_id)) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '' CHECK (length(project_key) <= 160),
  pool_id text CHECK (pool_id IS NULL OR length(btrim(pool_id)) BETWEEN 1 AND 160),
  name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 160),
  status text NOT NULL CHECK (status IN ('draft', 'published', 'superseded')),
  mode text NOT NULL CHECK (mode IN ('manual', 'recommend', 'shadow', 'auto_assign')),
  auto_start boolean NOT NULL DEFAULT false CHECK (NOT auto_start),
  definition jsonb NOT NULL CHECK (jsonb_typeof(definition) = 'object' AND octet_length(definition::text) <= 65536),
  definition_digest text NOT NULL CHECK (definition_digest ~ '^[0-9a-f]{64}$'),
  created_by text NOT NULL CHECK (length(btrim(created_by)) BETWEEN 1 AND 160),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  published_by text CHECK (published_by IS NULL OR length(btrim(published_by)) BETWEEN 1 AND 160),
  published_at timestamptz,
  event_epoch uuid NOT NULL,
  UNIQUE (logical_id, revision)
);

CREATE UNIQUE INDEX production_assignment_rule_published
  ON production.assignment_rule_set (owner_id, project_key, coalesce(pool_id, ''))
  WHERE status = 'published';

CREATE FUNCTION production.guard_assignment_rule_set() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'assignment_rule_set rows are immutable' USING ERRCODE = '42501';
  END IF;
  IF OLD.status = 'superseded' THEN
    RAISE EXCEPTION 'superseded assignment_rule_set is immutable' USING ERRCODE = '42501';
  END IF;
  IF OLD.status = 'published' AND (
    NEW.status IS DISTINCT FROM 'superseded'
    OR NEW.rule_set_id IS DISTINCT FROM OLD.rule_set_id
    OR NEW.logical_id IS DISTINCT FROM OLD.logical_id
    OR NEW.revision IS DISTINCT FROM OLD.revision
    OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
    OR NEW.project_key IS DISTINCT FROM OLD.project_key
    OR NEW.pool_id IS DISTINCT FROM OLD.pool_id
    OR NEW.name IS DISTINCT FROM OLD.name
    OR NEW.mode IS DISTINCT FROM OLD.mode
    OR NEW.auto_start IS DISTINCT FROM OLD.auto_start
    OR NEW.definition IS DISTINCT FROM OLD.definition
    OR NEW.definition_digest IS DISTINCT FROM OLD.definition_digest
    OR NEW.created_by IS DISTINCT FROM OLD.created_by
    OR NEW.created_at IS DISTINCT FROM OLD.created_at
    OR NEW.published_by IS DISTINCT FROM OLD.published_by
    OR NEW.published_at IS DISTINCT FROM OLD.published_at
    OR NEW.event_epoch IS DISTINCT FROM OLD.event_epoch
  ) THEN
    RAISE EXCEPTION 'published assignment_rule_set definition is immutable' USING ERRCODE = '42501';
  END IF;
  IF OLD.status = 'draft' AND (
    NEW.status NOT IN ('published', 'superseded')
    OR NEW.rule_set_id IS DISTINCT FROM OLD.rule_set_id
    OR NEW.logical_id IS DISTINCT FROM OLD.logical_id
    OR NEW.revision IS DISTINCT FROM OLD.revision
    OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
    OR NEW.project_key IS DISTINCT FROM OLD.project_key
    OR NEW.pool_id IS DISTINCT FROM OLD.pool_id
    OR NEW.name IS DISTINCT FROM OLD.name
    OR NEW.mode IS DISTINCT FROM OLD.mode
    OR NEW.auto_start IS DISTINCT FROM OLD.auto_start
    OR NEW.definition IS DISTINCT FROM OLD.definition
    OR NEW.definition_digest IS DISTINCT FROM OLD.definition_digest
    OR NEW.created_by IS DISTINCT FROM OLD.created_by
    OR NEW.created_at IS DISTINCT FROM OLD.created_at
  ) THEN
    RAISE EXCEPTION 'draft assignment_rule_set definition is immutable' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.guard_assignment_rule_set() FROM PUBLIC;

CREATE TRIGGER assignment_rule_set_immutable
  BEFORE UPDATE OR DELETE ON production.assignment_rule_set
  FOR EACH ROW EXECUTE FUNCTION production.guard_assignment_rule_set();

-- 2. Append-only assignment decision & shadow audit (PM-403 / PM-405)
CREATE TABLE production.assignment_decision (
  decision_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plate_id uuid NOT NULL,
  owner_id text NOT NULL,
  project_key text NOT NULL,
  pool_id text,
  rule_set_id uuid NOT NULL REFERENCES production.assignment_rule_set (rule_set_id),
  rule_revision bigint NOT NULL CHECK (rule_revision > 0),
  algorithm_revision smallint NOT NULL DEFAULT 1 CHECK (algorithm_revision > 0),
  mode text NOT NULL CHECK (mode IN ('simulate', 'recommend', 'shadow', 'auto_assign')),
  event_epoch uuid NOT NULL,
  plate_revision bigint NOT NULL CHECK (plate_revision > 0),
  required_mass_g numeric(18,3) NOT NULL CHECK (required_mass_g > 0),
  input_snapshot jsonb NOT NULL CHECK (jsonb_typeof(input_snapshot) = 'object'),
  excluded_factors text[] NOT NULL DEFAULT '{}',
  active_weight_sum numeric(18,6) NOT NULL CHECK (active_weight_sum >= 0),
  candidates jsonb NOT NULL CHECK (jsonb_typeof(candidates) = 'array'),
  recommended_printer_id text,
  selected_printer_id text,
  override_reason text CHECK (override_reason IS NULL OR length(btrim(override_reason)) BETWEEN 1 AND 512),
  created_by text NOT NULL CHECK (length(btrim(created_by)) BETWEEN 1 AND 160),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (plate_id, owner_id, project_key)
    REFERENCES production.plate (plate_id, owner_id, project_key)
);

CREATE INDEX production_assignment_decision_plate
  ON production.assignment_decision (plate_id, created_at DESC, decision_id DESC);

CREATE TRIGGER assignment_decision_immutable
  BEFORE UPDATE OR DELETE ON production.assignment_decision
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 3. Provisional multi-spool load plans (PM-402)
CREATE TABLE production.provisional_load_plan (
  load_plan_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plate_id uuid NOT NULL,
  owner_id text NOT NULL,
  project_key text NOT NULL,
  printer_id text NOT NULL REFERENCES production.printer_profile (printer_id),
  authority_id text NOT NULL CHECK (length(btrim(authority_id)) BETWEEN 1 AND 256),
  authority_generation bigint NOT NULL CHECK (authority_generation > 0),
  channels jsonb NOT NULL CHECK (jsonb_typeof(channels) = 'array' AND jsonb_array_length(channels) BETWEEN 1 AND 32),
  status text NOT NULL CHECK (status IN ('provisional', 'verified', 'expired', 'cancelled')),
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (plate_id, owner_id, project_key)
    REFERENCES production.plate (plate_id, owner_id, project_key)
);

CREATE INDEX production_provisional_load_plan_plate
  ON production.provisional_load_plan (plate_id, printer_id, status, expires_at);

-- 4. Multi-spool reservation columns, index, and reconciliation audit (PM-402 / PM-404)
ALTER TABLE production.material_reservation
  ADD COLUMN source_review_id uuid REFERENCES production.material_load_review (review_id),
  ADD COLUMN allocation_group uuid,
  ADD COLUMN spool_sequence smallint NOT NULL DEFAULT 0 CHECK (spool_sequence >= 0),
  ADD COLUMN live_reconciled_at timestamptz,
  ADD COLUMN live_source_revision text,
  ADD COLUMN discrepancy_reason text;

CREATE UNIQUE INDEX production_reserved_channel_spool
  ON production.material_reservation (attempt_id, channel, spool_id);

CREATE TABLE production.reservation_reconciliation_event (
  reconciliation_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  reservation_id uuid NOT NULL REFERENCES production.material_reservation (reservation_id),
  attempt_id uuid NOT NULL,
  owner_id text NOT NULL,
  project_key text NOT NULL,
  event_kind text NOT NULL CHECK (event_kind IN (
    'live_deduction', 'terminal_consumed', 'discrepancy_flagged', 'reviewer_resolved', 'prestart_expired'
  )),
  delta_g numeric(18,3) NOT NULL DEFAULT 0 CHECK (delta_g >= 0),
  observed_lower_g numeric(18,3) CHECK (observed_lower_g IS NULL OR observed_lower_g >= 0),
  source_revision text,
  discrepancy_reason text,
  actor_id text NOT NULL CHECK (length(btrim(actor_id)) BETWEEN 1 AND 160),
  evidence text CHECK (evidence IS NULL OR length(btrim(evidence)) BETWEEN 1 AND 512),
  occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  FOREIGN KEY (attempt_id, owner_id, project_key)
    REFERENCES production.attempt (attempt_id, owner_id, project_key)
);

CREATE INDEX production_reconciliation_event_res
  ON production.reservation_reconciliation_event (reservation_id, occurred_at DESC);

CREATE TRIGGER reconciliation_event_immutable
  BEFORE UPDATE OR DELETE ON production.reservation_reconciliation_event
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- 5. Assignment outbox cursor + projection deduplication (PM-401)
CREATE TABLE production.assignment_outbox_cursor (
  cursor_name text PRIMARY KEY CHECK (length(btrim(cursor_name)) BETWEEN 1 AND 128),
  event_epoch uuid NOT NULL,
  last_stream_sequence bigint NOT NULL DEFAULT 0 CHECK (last_stream_sequence >= 0),
  last_rule_set_digest text CHECK (last_rule_set_digest IS NULL OR last_rule_set_digest ~ '^[0-9a-f]{64}$'),
  processed_projection_ids uuid[] NOT NULL DEFAULT '{}',
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 6. Pool endpoint compatibility profiles (PM-406)
ALTER TABLE production.gateway_endpoint
  ADD COLUMN allowed_profile_ids text[] NOT NULL DEFAULT '{}';

-- 7. Context reader & actor functions (sw_ctx)
GRANT SELECT ON
  production.assignment_rule_set,
  production.assignment_decision,
  production.provisional_load_plan,
  production.reservation_reconciliation_event,
  production.assignment_outbox_cursor,
  production.material_load_review,
  production.spool_guard,
  production.profile_qualification,
  production.artifact_approval,
  production.circuit_guard,
  production.circuit_profile,
  production.circuit_binding,
  production.inventory_authority,
  production.plate,
  production.job,
  production.attempt,
  production.execution_claim,
  production.material_reservation,
  production.gateway_endpoint,
  production.endpoint_target_revision,
  production.printer_profile,
  production.printer_guard,
  production.run_observation,
  production.usage_link,
  production.usage_source
TO sw_ctx;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE OR REPLACE FUNCTION ctx._production_endpoint_digest(p_kind text, p_target text, p_owner text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN count(*) > 0 AND bool_and(owner_id = p_owner AND config_digest IS NOT NULL)
    THEN encode(ctx._mac(convert_to(jsonb_build_array(
      'gateway-endpoint-binding-v1', p_kind, p_target,
      (SELECT event_epoch FROM production.control WHERE singleton),
      coalesce((SELECT generation FROM production.endpoint_target_revision
        WHERE kind = p_kind AND target_id = p_target), 0),
      coalesce((SELECT allowed_profile_ids FROM production.gateway_endpoint
        WHERE kind = 'pool' AND pool_id = p_target AND owner_id = p_owner
        ORDER BY endpoint_id LIMIT 1), '{}'::text[]),
      jsonb_agg(jsonb_build_array(printer_id, registry_generation, revision, config_digest) ORDER BY printer_id)
    )::text, 'UTF8')), 'hex') END
  FROM production.printer_profile
  WHERE (p_kind = 'physical' AND printer_id = p_target)
     OR (p_kind = 'pool' AND pool_id = p_target)
$$;

CREATE FUNCTION ctx.production_rules_actor(p_action text, p_owner text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  WITH latest AS (SELECT xmlparse(document document) AS doc FROM policy.document ORDER BY version DESC LIMIT 1),
  requirements AS (
    SELECT coalesce(overrides.aal, 1) AS aal,
           least(
             coalesce(nullif(((xpath('/enterprise-policy/sessions/@root_op_max_age_s', doc))[1]::text)::int, 0), 900),
             overrides.age_s,
             nullif(((xpath('/enterprise-policy/step_up/@admin_max_age_s', doc))[1]::text)::int, 0)
           ) AS age_s
    FROM latest LEFT JOIN LATERAL (
      SELECT rule.aal, nullif(rule.max_age, 0) AS age_s
      FROM XMLTABLE('/enterprise-policy/step_up/function[@name="production.rules.publish"]'
        PASSING doc COLUMNS aal integer PATH '@aal', max_age integer PATH '@max_age_s', level text PATH '@level') rule
      WHERE rule.level IS NULL OR rule.level = 'RW'
      ORDER BY rule.level NULLS LAST LIMIT 1
    ) overrides ON true
  )
  SELECT ctx.user_id()
  WHERE ctx.kind() = 'user'
    AND (p_owner IS NULL OR ctx.production_visible(p_owner))
    AND p_action IN ('view', 'simulate', 'publish')
    AND CASE p_action
      WHEN 'view' THEN ctx.has('production.rules.view', 1::smallint)
      WHEN 'simulate' THEN ctx.has('production.rules.simulate', 2::smallint)
      WHEN 'publish' THEN ctx.has('production.rules.publish', 2::smallint)
        AND ctx._floor_ok_p(ctx._get(), 'admin_function', false)
        AND EXISTS (
          SELECT 1 FROM requirements
          JOIN auth.session s ON s.id = (ctx._get())[6]
          WHERE s.aal >= requirements.aal
            AND s.auth_time BETWEEN statement_timestamp() - make_interval(secs => requirements.age_s) AND statement_timestamp()
        )
    END
$$;

CREATE FUNCTION ctx.production_rules_list(p_pool text, p_after uuid, p_limit int) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.production_rules_actor('view', NULL) IS NULL THEN '{"outcome":"denied"}'::jsonb
    ELSE jsonb_build_object(
      'outcome', 'ok',
      'items', coalesce((
        SELECT jsonb_agg(to_jsonb(rows) ORDER BY rows.rule_set_id)
        FROM (
          SELECT r.rule_set_id, r.logical_id, r.revision, r.owner_id, r.project_key, r.pool_id,
                 r.name, r.status, r.mode, r.auto_start, r.definition, r.definition_digest,
                 r.created_by, r.created_at, r.published_by, r.published_at, r.event_epoch
          FROM production.assignment_rule_set r
          WHERE ctx.production_visible(r.owner_id)
            AND ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), r.pool_id)
            AND (p_pool IS NULL OR r.pool_id IS NOT DISTINCT FROM p_pool)
            AND (p_after IS NULL OR r.rule_set_id > p_after)
          ORDER BY r.rule_set_id
          LIMIT greatest(1, least(coalesce(p_limit, 50), 100))
        ) rows
      ), '[]'::jsonb)
    )
  END
$$;

CREATE FUNCTION ctx.production_rule_get(p_rule_set_id uuid, p_action text) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_action text := coalesce(nullif(p_action, ''), 'view');
  r production.assignment_rule_set%ROWTYPE;
BEGIN
  IF ctx.production_rules_actor(v_action, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO r FROM production.assignment_rule_set WHERE rule_set_id = p_rule_set_id;
  IF NOT FOUND
     OR ctx.production_rules_actor(v_action, r.owner_id) IS NULL
     OR NOT ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), r.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  RETURN jsonb_build_object(
    'outcome', 'ok',
    'rule_set', jsonb_build_object(
      'rule_set_id', r.rule_set_id,
      'logical_id', r.logical_id,
      'revision', r.revision,
      'owner_id', r.owner_id,
      'project_key', r.project_key,
      'pool_id', r.pool_id,
      'name', r.name,
      'status', r.status,
      'mode', r.mode,
      'auto_start', r.auto_start,
      'definition', r.definition,
      'definition_digest', r.definition_digest,
      'created_by', r.created_by,
      'created_at', r.created_at,
      'published_by', r.published_by,
      'published_at', r.published_at,
      'event_epoch', r.event_epoch
    )
  );
END $$;

CREATE FUNCTION ctx.production_recompute_policy_snapshot(p_pool text DEFAULT NULL) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN NOT coalesce(ctx.task() = 'production_dispatch', false) THEN '{"outcome":"denied"}'::jsonb
    ELSE jsonb_build_object(
      'outcome', 'ok',
      'event_epoch', (SELECT event_epoch FROM production.control WHERE singleton),
      'rules', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'rule_set_id', r.rule_set_id,
          'logical_id', r.logical_id,
          'revision', r.revision,
          'owner_id', r.owner_id,
          'project_key', r.project_key,
          'pool_id', r.pool_id,
          'mode', r.mode,
          'definition_digest', r.definition_digest,
          'event_epoch', r.event_epoch
        ) ORDER BY r.owner_id, r.project_key, r.pool_id NULLS FIRST, r.rule_set_id)
        FROM production.assignment_rule_set r
        WHERE r.status = 'published'
          AND (p_pool IS NULL OR r.pool_id IS NOT DISTINCT FROM p_pool)
      ), '[]'::jsonb)
    )
  END
$$;

CREATE FUNCTION ctx.production_active_held_reservations() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN NOT coalesce(ctx.task() = 'production_cost_capture', false)
         AND ctx.production_usage_actor(false, NULL) IS NULL
      THEN '{"outcome":"denied"}'::jsonb
    ELSE jsonb_build_object(
      'outcome', 'ok',
      'items', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'reservation_id', mr.reservation_id,
          'attempt_id', mr.attempt_id,
          'spool_id', mr.spool_id,
          'authority_id', mr.authority_id,
          'authority_generation', mr.authority_generation,
          'registration_marker', mr.registration_marker,
          'reserved_g', mr.reserved_g,
          'reconciled_g', mr.reconciled_g,
          'owner_id', mr.owner_id,
          'project_key', mr.project_key
        ) ORDER BY mr.reservation_id)
        FROM production.material_reservation mr
        WHERE mr.state = 'held'
          AND (
            coalesce(ctx.task() = 'production_cost_capture', false)
            OR (ctx.production_usage_actor(false, mr.owner_id) IS NOT NULL
                AND ctx.production_scope_related('attempt', mr.attempt_id))
          )
      ), '[]'::jsonb)
    )
  END
$$;

CREATE FUNCTION ctx.production_latest_writer_confirmed_link(p_attempt uuid, p_spool text) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  rec record;
BEGIN
  IF NOT coalesce(ctx.task() = 'production_cost_capture', false)
     AND ctx.production_usage_actor(false, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  SELECT us.evidence_id, ul.usage_id, ul.attempt_id, ul.owner_id, ul.project_key,
         us.authority_id, us.authority_generation, us.spool_id, us.registration_marker,
         us.reported_g, us.source_revision, us.observed_at, ul.recorded_at
  INTO rec
  FROM production.usage_link ul
  JOIN production.usage_source us ON us.evidence_id = ul.evidence_id
  WHERE ul.attempt_id = p_attempt
    AND us.spool_id = p_spool
    AND us.status = 'writer_confirmed'
    AND (
      coalesce(ctx.task() = 'production_cost_capture', false)
      OR (ctx.production_usage_actor(false, ul.owner_id) IS NOT NULL
          AND ctx.production_scope_related('attempt', ul.attempt_id))
    )
  ORDER BY us.observed_at DESC, ul.recorded_at DESC, ul.evidence_id DESC
  LIMIT 1;

  IF NOT FOUND THEN
    RETURN '{"outcome":"ok","found":false}'::jsonb;
  END IF;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'found', true,
    'evidence_id', rec.evidence_id,
    'usage_id', rec.usage_id,
    'attempt_id', rec.attempt_id,
    'authority_id', rec.authority_id,
    'authority_generation', rec.authority_generation,
    'spool_id', rec.spool_id,
    'registration_marker', rec.registration_marker,
    'reported_g', rec.reported_g,
    'source_revision', rec.source_revision,
    'observed_at', rec.observed_at,
    'recorded_at', rec.recorded_at
  );
END $$;

CREATE FUNCTION ctx.production_assignment_candidates_snapshot(p_plate uuid) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  ctrl production.control%ROWTYPE;
  auth production.inventory_authority%ROWTYPE;
  printers_json jsonb;
  spools_json jsonb;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.kind() <> 'user'
     OR (NOT ctx.has('production.assignment.manage', 1::smallint)
         AND ctx.production_rules_actor('simulate', NULL) IS NULL) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id = p_plate;
  IF NOT FOUND OR NOT ctx.production_visible(pl.owner_id)
     OR NOT ctx.production_scope_match(pl.owner_id, nullif(pl.project_key, ''), NULL) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT * INTO j FROM production.job WHERE job_id = pl.job_id;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT * INTO ctrl FROM production.control WHERE singleton;
  SELECT * INTO auth FROM production.inventory_authority WHERE singleton;

  SELECT coalesce(jsonb_agg(jsonb_build_object(
    'printer_id', pr.printer_id,
    'owner_id', pr.owner_id,
    'project_id', pr.project_id,
    'pool_id', pr.pool_id,
    'registry_generation', pr.registry_generation,
    'revision', pr.revision,
    'config_digest', pr.config_digest,
    'endpoint_generation', (SELECT etr.generation FROM production.endpoint_target_revision etr
                            WHERE etr.kind = 'physical' AND etr.target_id = pr.printer_id),
    'guard', (SELECT jsonb_build_object(
      'generation', pg.generation,
      'maintenance_locked', pg.maintenance_locked,
      'unsettled_claim', pg.unsettled_claim,
      'ready_report', (pg.ready_report IS NOT NULL AND pg.ready_report BETWEEN v_now - interval '15 seconds' AND v_now),
      'ready_report_at', pg.ready_report,
      'ready_report_age_s', CASE WHEN pg.ready_report IS NOT NULL THEN extract(epoch FROM v_now - pg.ready_report) END,
      'ready_snapshot', (pg.ready_snapshot IS NOT NULL),
      'ready_snapshot_payload', pg.ready_snapshot,
      'ready_enrollment', (pg.ready_enrollment IS NOT NULL),
      'ready_enrollment_value', pg.ready_enrollment,
      'fresh', (pg.ready_report IS NOT NULL AND pg.ready_report BETWEEN v_now - interval '15 seconds' AND v_now),
      'idle_epoch', pg.idle_epoch
    ) FROM production.printer_guard pg WHERE pg.printer_id = pr.printer_id),
    'qualification', (SELECT jsonb_build_object(
      'qualification_id', q.qualification_id,
      'profile_revision', q.profile_revision,
      'configuration_digest', q.configuration_digest,
      'configuration_revision', q.configuration_revision,
      'registration_generation', q.registration_generation
    ) FROM production.profile_qualification q
      WHERE q.printer_id = pr.printer_id
        AND q.profile_revision = pr.revision
        AND q.configuration_digest = pr.config_digest
        AND q.configuration_revision >= pr.configuration_floor
        AND q.registration_generation = pr.registry_generation
      ORDER BY q.configuration_revision DESC LIMIT 1),
    'load_reviews', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'review_id', lr.review_id,
        'channel', (ch->>'channel')::int,
        'spool_id', ch->>'spool_id',
        'slot', coalesce(ch->>'slot', ch->>'location'),
        'material', sg.stock->>'material',
        'color_hex', coalesce(sg.stock->>'color_hex', ch->>'color_hex'),
        'registration_marker', ch->>'marker',
        'lower_g', (sg.stock->>'lower_g')::numeric,
        'outstanding_g', sg.outstanding_g,
        'uncertain_count', sg.uncertain_count,
        'authority_id', lr.authority_id,
        'authority_generation', lr.authority_generation
      ) ORDER BY (ch->>'channel')::int, ch->>'spool_id')
      FROM (
        SELECT lr0.*
        FROM production.profile_qualification q0
        JOIN production.material_load_review lr0
          ON lr0.qualification_id = q0.qualification_id
         AND lr0.artifact_id = pl.artifact_id
         AND lr0.source_index = pl.source_index
         AND lr0.valid_until > v_now
        WHERE q0.printer_id = pr.printer_id
          AND q0.profile_revision = pr.revision
          AND q0.configuration_digest = pr.config_digest
          AND q0.configuration_revision >= pr.configuration_floor
          AND q0.registration_generation = pr.registry_generation
        ORDER BY q0.configuration_revision DESC, lr0.revision DESC
        LIMIT 1
      ) lr
      CROSS JOIN LATERAL jsonb_array_elements(lr.channels) ch
      LEFT JOIN production.spool_guard sg
        ON sg.authority_id = lr.authority_id
       AND sg.spool_id = ch->>'spool_id'
       AND sg.registration_marker = ch->>'marker'
    ), '[]'::jsonb),
    'mapped_spool_ids', coalesce((
      SELECT jsonb_agg(ch->>'spool_id' ORDER BY (ch->>'channel')::int, ch->>'spool_id')
      FROM (
        SELECT lr0.channels
        FROM production.profile_qualification q0
        JOIN production.material_load_review lr0
          ON lr0.qualification_id = q0.qualification_id
         AND lr0.artifact_id = pl.artifact_id
         AND lr0.source_index = pl.source_index
         AND lr0.valid_until > v_now
        WHERE q0.printer_id = pr.printer_id
          AND q0.profile_revision = pr.revision
          AND q0.configuration_digest = pr.config_digest
          AND q0.configuration_revision >= pr.configuration_floor
          AND q0.registration_generation = pr.registry_generation
        ORDER BY q0.configuration_revision DESC, lr0.revision DESC
        LIMIT 1
      ) lr
      CROSS JOIN LATERAL jsonb_array_elements(lr.channels) ch
    ), '[]'::jsonb),
    'circuit', (SELECT jsonb_build_object(
      'circuit_id', cg.circuit_id,
      'circuit_revision', cg.revision,
      'static_admissible', production.static_circuit(pr.printer_id, cg.circuit_id, cg.revision)
    ) FROM production.circuit_guard cg
      JOIN production.circuit_binding cb USING (circuit_id, revision)
      WHERE cb.printer_id = pr.printer_id AND cb.active
      LIMIT 1),
    'active_minutes_7d', coalesce((
      SELECT count(DISTINCT date_trunc('minute', o.occurred_at))::numeric
      FROM production.run_observation o
      JOIN production.attempt a USING (attempt_id)
      WHERE a.printer_id = pr.printer_id
        AND o.occurred_at >= v_now - interval '7 days'
    ), 0::numeric)
  ) ORDER BY pr.printer_id), '[]'::jsonb)
  INTO printers_json
  FROM production.printer_profile pr
  WHERE pr.owner_id = pl.owner_id
    AND coalesce(pr.project_id, '') = pl.project_key
    AND ctx.production_scope_printer(pl.owner_id, pr.printer_id);

  SELECT coalesce(jsonb_agg(jsonb_build_object(
    'authority_id', sg.authority_id,
    'authority_generation', sg.stock_generation,
    'spool_id', sg.spool_id,
    'registration_marker', sg.registration_marker,
    'observed_at', sg.observed_at,
    'stock_revision', sg.stock_revision,
    'stock_generation', sg.stock_generation,
    'lower_g', (sg.stock->>'lower_g')::numeric,
    'material', sg.stock->>'material',
    'color_hex', sg.stock->>'color_hex',
    'stock', sg.stock,
    'outstanding_g', sg.outstanding_g,
    'uncertain_count', sg.uncertain_count
  ) ORDER BY sg.authority_id, sg.spool_id, sg.registration_marker), '[]'::jsonb)
  INTO spools_json
  FROM production.spool_guard sg
  WHERE auth.authority_id IS NOT NULL AND sg.authority_id = auth.authority_id;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'event_epoch', ctrl.event_epoch,
    'admission_open', ctrl.admission_open,
    'recovery_hold', ctrl.recovery_hold,
    'inventory_authority', CASE WHEN auth.singleton IS NULL THEN NULL ELSE jsonb_build_object(
      'authority_id', auth.authority_id,
      'backend', auth.backend,
      'generation', auth.generation,
      'verified', auth.verified
    ) END,
    'plate', jsonb_build_object(
      'plate_id', pl.plate_id,
      'job_id', pl.job_id,
      'artifact_id', pl.artifact_id,
      'owner_id', pl.owner_id,
      'project_key', pl.project_key,
      'source_index', pl.source_index,
      'revision', pl.revision,
      'state', pl.state
    ),
    'job', jsonb_build_object(
      'job_id', j.job_id,
      'destination', j.destination,
      'recovery_held', j.recovery_held,
      'preflight_valid', production.job_preflight(j.job_id),
      'request_payload', j.request_payload
    ),
    'printers', printers_json,
    'spools', spools_json
  );
END $$;

CREATE FUNCTION ctx.production_pool_status(p_endpoint uuid) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ep production.gateway_endpoint%ROWTYPE;
  v_epoch uuid;
  v_members bigint;
  v_queued bigint;
  v_assigned bigint;
  v_jobs jsonb;
BEGIN
  IF ctx.kind() <> 'user'
     OR NOT ctx.has('production.gateway.status', 1::smallint)
     OR NOT ctx.has('production.fleet.view', 1::smallint) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint AND kind = 'pool';
  IF NOT FOUND OR NOT ctx.production_visible(ep.owner_id)
     OR NOT ctx.production_scope_endpoint(ep.owner_id, ep.kind, ep.physical_binding_id, ep.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;

  SELECT event_epoch INTO v_epoch FROM production.control WHERE singleton;

  SELECT count(*) INTO v_members
  FROM production.printer_profile pr
  WHERE pr.owner_id = ep.owner_id
    AND pr.pool_id = ep.pool_id
    AND ctx.production_scope_printer(ep.owner_id, pr.printer_id);

  SELECT count(*) INTO v_queued
  FROM production.plate pl
  JOIN production.job j ON j.job_id = pl.job_id
  WHERE pl.owner_id = ep.owner_id
    AND pl.state = 'queued'
    AND j.destination = ep.pool_id
    AND ctx.production_scope_match(pl.owner_id, nullif(pl.project_key, ''), ep.pool_id);

  SELECT count(*), coalesce(jsonb_agg(jsonb_build_object(
    'job_id', pl.job_id,
    'plate_id', pl.plate_id,
    'attempt_id', a.attempt_id,
    'state', a.state,
    'printer_id', a.printer_id,
    'assigned_endpoint_id', pe.endpoint_id,
    'assigned_endpoint_revision', pe.revision
  ) ORDER BY pl.plate_id), '[]'::jsonb)
  INTO v_assigned, v_jobs
  FROM production.plate pl
  JOIN production.attempt a ON a.plate_id = pl.plate_id AND a.state NOT IN ('completed', 'failed', 'cancelled')
  JOIN production.printer_profile pr ON pr.printer_id = a.printer_id AND pr.owner_id = ep.owner_id AND pr.pool_id = ep.pool_id
  LEFT JOIN production.endpoint_binding eb ON eb.printer_id = pr.printer_id AND eb.owner_id = pr.owner_id
  LEFT JOIN production.gateway_endpoint pe ON pe.physical_binding_id = eb.endpoint_id AND pe.kind = 'physical'
  WHERE pl.state IN ('assigned', 'executing')
    AND pl.owner_id = ep.owner_id
    AND ctx.production_scope_related('attempt', a.attempt_id)
    AND ctx.production_scope_printer(ep.owner_id, a.printer_id);

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'endpoint_id', ep.endpoint_id,
    'endpoint_kind', 'pool',
    'pool_id', ep.pool_id,
    'endpoint_revision', ep.revision,
    'enabled', ep.enabled,
    'allowed_profile_ids', ep.allowed_profile_ids,
    'event_epoch', v_epoch,
    'member_count', v_members,
    'queued_count', v_queued,
    'assigned_count', v_assigned,
    'assigned_jobs', v_jobs
  );
END $$;

CREATE FUNCTION ctx.production_assignment_decisions_list(p_plate uuid, p_limit int) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.production_assignment_actor(NULL) IS NULL AND ctx.production_rules_actor('view', NULL) IS NULL
      THEN '{"outcome":"denied"}'::jsonb
    ELSE jsonb_build_object(
      'outcome', 'ok',
      'items', coalesce((
        SELECT jsonb_agg(to_jsonb(rows) ORDER BY rows.created_at DESC, rows.decision_id DESC)
        FROM (
          SELECT d.decision_id, d.plate_id, d.owner_id, d.project_key, d.pool_id,
                 d.rule_set_id, d.rule_revision, d.algorithm_revision, d.mode,
                 d.event_epoch, d.plate_revision, d.required_mass_g::text,
                 d.excluded_factors, d.active_weight_sum::text, d.candidates,
                 d.recommended_printer_id, d.selected_printer_id, d.override_reason,
                 d.created_by, d.created_at
          FROM production.assignment_decision d
          WHERE ctx.production_visible(d.owner_id)
            AND ctx.production_scope_match(d.owner_id, nullif(d.project_key, ''), d.pool_id)
            AND (p_plate IS NULL OR d.plate_id = p_plate)
          ORDER BY d.created_at DESC, d.decision_id DESC
          LIMIT greatest(1, least(coalesce(p_limit, 50), 100))
        ) rows
      ), '[]'::jsonb)
    )
  END
$$;

REVOKE ALL ON FUNCTION
  ctx._production_endpoint_digest(text, text, text),
  ctx.production_rules_actor(text, text),
  ctx.production_rules_list(text, uuid, int),
  ctx.production_rule_get(uuid, text),
  ctx.production_recompute_policy_snapshot(text),
  ctx.production_active_held_reservations(),
  ctx.production_latest_writer_confirmed_link(uuid, text),
  ctx.production_assignment_candidates_snapshot(uuid),
  ctx.production_pool_status(uuid),
  ctx.production_assignment_decisions_list(uuid, int)
FROM PUBLIC;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- 8. API mutator functions (sw_owner, SECURITY DEFINER)
CREATE FUNCTION api.production_rule_create_draft(
  p_logical_id uuid, p_owner text, p_project text, p_pool text,
  p_name text, p_mode text, p_definition jsonb, p_digest text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  v_logical uuid := coalesce(p_logical_id, gen_random_uuid());
  v_project text := coalesce(p_project, '');
  v_rev bigint;
  v_epoch uuid;
  v_id uuid;
BEGIN
  IF ctx.production_rules_actor('publish', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  actor := ctx.production_rules_actor('publish', p_owner);
  IF actor IS NULL OR NOT ctx.production_scope_match(p_owner, nullif(v_project, ''), p_pool) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF p_name IS NULL OR length(btrim(p_name)) NOT BETWEEN 1 AND 160
     OR p_mode NOT IN ('manual', 'recommend', 'shadow', 'auto_assign')
     OR p_definition IS NULL OR jsonb_typeof(p_definition) <> 'object'
     OR p_digest IS NULL OR p_digest !~ '^[0-9a-f]{64}$' THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  SELECT event_epoch INTO STRICT v_epoch FROM production.control WHERE singleton FOR SHARE;
  IF EXISTS (
    SELECT 1 FROM production.assignment_rule_set
    WHERE logical_id = v_logical
      AND (owner_id IS DISTINCT FROM p_owner
           OR project_key IS DISTINCT FROM v_project
           OR pool_id IS DISTINCT FROM p_pool)
  ) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT coalesce(max(revision), 0) + 1 INTO v_rev
  FROM production.assignment_rule_set WHERE logical_id = v_logical;

  INSERT INTO production.assignment_rule_set (
    logical_id, revision, owner_id, project_key, pool_id, name, status, mode,
    auto_start, definition, definition_digest, created_by, event_epoch
  ) VALUES (
    v_logical, v_rev, p_owner, v_project, p_pool, btrim(p_name), 'draft', p_mode,
    false, p_definition, p_digest, actor, v_epoch
  ) RETURNING rule_set_id INTO v_id;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'rule_set_id', v_id,
    'logical_id', v_logical,
    'revision', v_rev,
    'status', 'draft',
    'event_epoch', v_epoch
  );
END $$;
REVOKE ALL ON FUNCTION api.production_rule_create_draft(uuid, text, text, text, text, text, jsonb, text) FROM PUBLIC;

CREATE FUNCTION api.production_rule_publish(p_rule_set_id uuid, p_expected_revision bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  r production.assignment_rule_set%ROWTYPE;
  v_epoch uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_rules_actor('publish', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT event_epoch INTO STRICT v_epoch FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO r FROM production.assignment_rule_set WHERE rule_set_id = p_rule_set_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_rules_actor('publish', r.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), r.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF r.status <> 'draft' OR r.revision IS DISTINCT FROM p_expected_revision THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  UPDATE production.assignment_rule_set
  SET status = 'superseded'
  WHERE owner_id = r.owner_id
    AND project_key = r.project_key
    AND coalesce(pool_id, '') = coalesce(r.pool_id, '')
    AND status = 'published';

  UPDATE production.assignment_rule_set
  SET status = 'published', published_by = actor, published_at = v_now, event_epoch = v_epoch
  WHERE rule_set_id = p_rule_set_id;

  INSERT INTO production.private_event (
    kind, owner_id, project_id, pool_id, occurred_at, source, source_key, payload
  ) VALUES (
    'policy.changed', r.owner_id, nullif(r.project_key, ''), r.pool_id, v_now,
    'assignment_rules', r.rule_set_id::text || '/' || r.revision::text,
    jsonb_build_object(
      'rule_set_id', r.rule_set_id,
      'logical_id', r.logical_id,
      'revision', r.revision,
      'definition_digest', r.definition_digest,
      'mode', r.mode,
      'event_epoch', v_epoch,
      'published_by', actor
    )
  );

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'rule_set_id', r.rule_set_id,
    'logical_id', r.logical_id,
    'revision', r.revision,
    'status', 'published',
    'event_epoch', v_epoch
  );
END $$;
REVOKE ALL ON FUNCTION api.production_rule_publish(uuid, bigint) FROM PUBLIC;

CREATE FUNCTION api.production_record_assignment_decision(
  p_plate uuid, p_rule_set_id uuid, p_rule_revision bigint, p_definition_digest text,
  p_event_epoch uuid, p_plate_revision bigint, p_mode text, p_required_mass_g numeric,
  p_input_snapshot jsonb, p_excluded_factors text[], p_active_weight_sum numeric,
  p_candidates jsonb, p_recommended_printer_id text, p_selected_printer_id text,
  p_override_reason text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pl production.plate%ROWTYPE;
  r production.assignment_rule_set%ROWTYPE;
  v_epoch uuid;
  v_id uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF p_mode NOT IN ('recommend', 'shadow', 'auto_assign') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF ctx.production_assignment_actor(NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT event_epoch INTO STRICT v_epoch FROM production.control WHERE singleton FOR SHARE;
  IF v_epoch IS DISTINCT FROM p_event_epoch THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id = p_plate FOR SHARE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_assignment_actor(pl.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(pl.owner_id, nullif(pl.project_key, ''), NULL) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF pl.revision IS DISTINCT FROM p_plate_revision THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  SELECT * INTO r FROM production.assignment_rule_set WHERE rule_set_id = p_rule_set_id FOR SHARE;
  IF NOT FOUND OR r.owner_id IS DISTINCT FROM pl.owner_id
     OR NOT ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), r.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF r.status <> 'published' OR r.revision IS DISTINCT FROM p_rule_revision
     OR r.definition_digest IS DISTINCT FROM p_definition_digest THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  INSERT INTO production.assignment_decision (
    plate_id, owner_id, project_key, pool_id, rule_set_id, rule_revision, mode,
    event_epoch, plate_revision, required_mass_g, input_snapshot, excluded_factors,
    active_weight_sum, candidates, recommended_printer_id, selected_printer_id,
    override_reason, created_by, created_at
  ) VALUES (
    p_plate, pl.owner_id, pl.project_key, r.pool_id, p_rule_set_id, p_rule_revision, p_mode,
    p_event_epoch, p_plate_revision, p_required_mass_g, p_input_snapshot,
    coalesce(p_excluded_factors, '{}'::text[]), p_active_weight_sum, p_candidates,
    p_recommended_printer_id, p_selected_printer_id, p_override_reason, actor, v_now
  ) RETURNING decision_id INTO v_id;

  INSERT INTO production.private_event (
    kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload
  ) VALUES (
    'assignment.decided', pl.owner_id, nullif(pl.project_key, ''), r.pool_id,
    coalesce(p_selected_printer_id, p_recommended_printer_id), v_now,
    'assignment_engine', v_id::text,
    jsonb_build_object(
      'decision_id', v_id,
      'plate_id', p_plate,
      'rule_set_id', p_rule_set_id,
      'rule_revision', p_rule_revision,
      'mode', p_mode,
      'recommended_printer_id', p_recommended_printer_id,
      'selected_printer_id', p_selected_printer_id
    )
  );

  RETURN jsonb_build_object('outcome', 'ok', 'decision_id', v_id);
END $$;
REVOKE ALL ON FUNCTION api.production_record_assignment_decision(
  uuid, uuid, bigint, text, uuid, bigint, text, numeric, jsonb, text[], numeric, jsonb, text, text, text
) FROM PUBLIC;

CREATE FUNCTION api.production_provisional_load_plan_upsert(
  p_plate uuid, p_printer text, p_authority_id text, p_authority_generation bigint,
  p_channels jsonb, p_expires_at timestamptz
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pl production.plate%ROWTYPE;
  v_id uuid;
BEGIN
  IF ctx.production_assignment_actor(NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id = p_plate FOR SHARE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_assignment_actor(pl.owner_id);
  IF actor IS NULL
     OR NOT ctx.production_scope_printer(pl.owner_id, p_printer)
     OR NOT EXISTS (
       SELECT 1 FROM production.printer_profile pr
       WHERE pr.printer_id = p_printer
         AND pr.owner_id = pl.owner_id
         AND coalesce(pr.project_id, '') = pl.project_key
     ) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF p_channels IS NULL OR jsonb_typeof(p_channels) <> 'array'
     OR jsonb_array_length(p_channels) NOT BETWEEN 1 AND 32
     OR p_expires_at IS NULL OR p_expires_at <= clock_timestamp() THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  UPDATE production.provisional_load_plan
  SET status = 'cancelled'
  WHERE plate_id = p_plate AND printer_id = p_printer AND status = 'provisional';

  INSERT INTO production.provisional_load_plan (
    plate_id, owner_id, project_key, printer_id, authority_id, authority_generation,
    channels, status, expires_at
  ) VALUES (
    p_plate, pl.owner_id, pl.project_key, p_printer, p_authority_id, p_authority_generation,
    p_channels, 'provisional', p_expires_at
  ) RETURNING load_plan_id INTO v_id;

  RETURN jsonb_build_object('outcome', 'ok', 'load_plan_id', v_id, 'status', 'provisional');
END $$;
REVOKE ALL ON FUNCTION api.production_provisional_load_plan_upsert(uuid, text, text, bigint, jsonb, timestamptz) FROM PUBLIC;

CREATE FUNCTION api.production_assign_plate_multi(
  p_plate uuid, p_printer text, p_qual uuid, p_approval uuid, p_attempt uuid, p_revision bigint,
  p_review uuid, p_circuit uuid, p_circuit_revision bigint, p_epoch uuid,
  p_sources jsonb, p_allocations jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  plan jsonb;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  load production.material_load_review%ROWTYPE;
  q production.profile_qualification%ROWTYPE;
  entry jsonb;
  requirements jsonb;
  channel jsonb;
  alloc jsonb;
  guard production.spool_guard%ROWTYPE;
  requirements_g numeric;
  alloc_sum_g numeric;
  by_spool jsonb := '{}';
  allocations jsonb := '[]';
  keys jsonb;
  basis jsonb;
  item record;
  now_at timestamptz;
  actor text;
  claim uuid;
  v_group uuid := gen_random_uuid();
  v_seq smallint;
BEGIN
  IF ctx.production_assignment_actor(NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_allocations IS NULL OR jsonb_typeof(p_allocations) <> 'array' OR jsonb_array_length(p_allocations) = 0 THEN
    RETURN api.production_assign_plate(
      p_plate, p_printer, p_qual, p_approval, p_attempt, p_revision,
      p_review, p_circuit, p_circuit_revision, p_epoch, p_sources
    );
  END IF;

  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_allocations) v
    WHERE jsonb_typeof(v) <> 'object'
       OR CASE
            WHEN jsonb_typeof(v->'channel') <> 'number' THEN true
            ELSE (v->>'channel')::numeric < 0
              OR (v->>'channel')::numeric > 2147483647
              OR (v->>'channel')::numeric <> trunc((v->>'channel')::numeric)
          END
       OR CASE
            WHEN NOT (v ? 'spool_sequence') OR jsonb_typeof(v->'spool_sequence') = 'null' THEN false
            WHEN jsonb_typeof(v->'spool_sequence') <> 'number' THEN true
            ELSE (v->>'spool_sequence')::numeric < 0
              OR (v->>'spool_sequence')::numeric > 2147483647
              OR (v->>'spool_sequence')::numeric <> trunc((v->>'spool_sequence')::numeric)
          END
       OR v->>'spool_id' IS NULL OR length(btrim(v->>'spool_id')) = 0
       OR v->>'marker' IS NULL OR length(btrim(v->>'marker')) = 0
       OR CASE
            WHEN jsonb_typeof(v->'grams') <> 'number' THEN true
            ELSE (v->>'grams')::numeric <= 0
          END
  ) THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF (SELECT count(*) FROM jsonb_array_elements(p_allocations))
     <> (SELECT count(DISTINCT ((v->>'channel')::int, v->>'spool_id')) FROM jsonb_array_elements(p_allocations) v) THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  PERFORM 1 FROM production.control
  WHERE singleton AND admission_open AND NOT recovery_hold AND admission_epoch = p_epoch FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}'::jsonb;
  END IF;
  SELECT * INTO load FROM production.material_load_review WHERE review_id = p_review;
  IF NOT FOUND THEN
    RETURN '{"outcome":"held","reason_code":"mapping_required"}'::jsonb;
  END IF;

  SELECT jsonb_agg(DISTINCT jsonb_build_object(
    'authority_id', load.authority_id,
    'spool_id', v->>'spool_id',
    'registration_marker', v->>'marker'
  ))
  INTO keys
  FROM jsonb_array_elements(p_allocations) v;

  PERFORM production.lock_manual_guards(ARRAY[p_circuit], ARRAY[p_printer], p_plate, p_attempt, keys, NULL);
  plan := api.production_assignment_plan(p_plate, p_printer, p_qual, p_approval, p_attempt, p_revision);
  IF plan->>'outcome' <> 'ok' THEN
    RETURN plan;
  END IF;
  IF (plan->>'review')::uuid <> p_review
     OR (plan->>'circuit')::uuid <> p_circuit
     OR (plan->>'circuit_revision')::bigint <> p_circuit_revision THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = p_plate;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO STRICT q FROM production.profile_qualification WHERE qualification_id = p_qual;
  actor := ctx.production_assignment_actor(pl.owner_id);
  now_at := clock_timestamp();

  IF EXISTS (
    SELECT 1 FROM production.attempt
    WHERE attempt_id = p_attempt OR (plate_id = p_plate AND state NOT IN ('completed', 'failed', 'cancelled'))
  ) THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  SELECT v->'material_channels' INTO requirements
  FROM jsonb_array_elements(j.request_payload->'plates') v
  WHERE (v->>'plate_index')::int = pl.source_index;
  IF jsonb_typeof(requirements) IS DISTINCT FROM 'array' OR jsonb_array_length(requirements) = 0 THEN
    RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
  END IF;

  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(p_allocations) a_el
    WHERE NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(requirements) r_el
      WHERE (r_el->>'channel')::int = (a_el->>'channel')::int
    )
  ) THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  FOR channel IN SELECT value FROM jsonb_array_elements(requirements) LOOP
    SELECT value INTO entry FROM jsonb_array_elements(load.channels)
    WHERE (value->>'channel')::int = (channel->>'channel')::int;
    IF entry IS NULL
       OR channel->>'material' IS NULL
       OR jsonb_typeof(channel->'estimated_print_g') IS DISTINCT FROM 'number'
       OR jsonb_typeof(channel->'estimated_purge_g') IS DISTINCT FROM 'number' THEN
      RETURN '{"outcome":"held","reason_code":"mapping_required"}'::jsonb;
    END IF;
    IF (channel->>'estimated_print_g')::numeric < 0 OR (channel->>'estimated_purge_g')::numeric < 0 THEN
      RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
    END IF;
    requirements_g := (channel->>'estimated_print_g')::numeric + (channel->>'estimated_purge_g')::numeric;
    IF requirements_g <= 0 THEN
      RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
    END IF;
    requirements_g := ceil(greatest(requirements_g * 1.10, requirements_g + 10) * 1000) / 1000;

    alloc_sum_g := 0;
    v_seq := 0;
    FOR alloc IN
      SELECT value FROM jsonb_array_elements(p_allocations)
      WHERE (value->>'channel')::int = (channel->>'channel')::int
      ORDER BY coalesce((value->>'spool_sequence')::int, 0), value->>'spool_id'
    LOOP
      SELECT * INTO guard FROM production.spool_guard
      WHERE authority_id = load.authority_id
        AND spool_id = alloc->>'spool_id'
        AND registration_marker = alloc->>'marker';
      IF NOT FOUND OR guard.stock_generation IS DISTINCT FROM load.authority_generation
         OR guard.observed_at IS NULL OR guard.observed_at NOT BETWEEN now_at - interval '15 seconds' AND now_at
         OR guard.stock_revision IS DISTINCT FROM (p_sources->>guard.spool_id)
         OR guard.stock->>'lower_g' IS NULL
         OR ((v_seq = 0 OR guard.spool_id = entry->>'spool_id') AND guard.stock->>'location' IS DISTINCT FROM entry->>'location')
         OR guard.stock->>'material' IS DISTINCT FROM channel->>'material'
         OR (channel ? 'color' AND (channel->>'color' IS DISTINCT FROM entry->>'color'
              OR (entry->>'color_hex' IS NOT NULL AND guard.stock->>'color_hex' IS DISTINCT FROM entry->>'color_hex')))
         OR (channel ? 'color_hex' AND (
              upper(ltrim(coalesce(channel->>'color_hex', ''), '#')) IS DISTINCT FROM guard.stock->>'color_hex'
              OR (entry->>'color_hex' IS NOT NULL AND upper(ltrim(coalesce(channel->>'color_hex', ''), '#')) IS DISTINCT FROM entry->>'color_hex')))
         OR (alloc->>'grams')::numeric <= 0 THEN
        RETURN '{"outcome":"held","reason_code":"material_unavailable"}'::jsonb;
      END IF;
      alloc_sum_g := alloc_sum_g + (alloc->>'grams')::numeric;
      by_spool := jsonb_set(
        by_spool,
        ARRAY[guard.spool_id],
        to_jsonb(coalesce((by_spool->>guard.spool_id)::numeric, 0) + (alloc->>'grams')::numeric)
      );
      allocations := allocations || jsonb_build_array(jsonb_build_object(
        'channel', (channel->>'channel')::int,
        'spool_sequence', v_seq,
        'spool_id', guard.spool_id,
        'marker', guard.registration_marker,
        'lower', guard.stock->'lower_g',
        'grams', (alloc->>'grams')::numeric,
        'revision', guard.stock_revision,
        'basis', guard.stock->'basis'
      ));
      v_seq := v_seq + 1;
    END LOOP;

    IF alloc_sum_g < requirements_g THEN
      RETURN '{"outcome":"held","reason_code":"material_shortage"}'::jsonb;
    END IF;
  END LOOP;

  FOR item IN SELECT key, value FROM jsonb_each_text(by_spool) ORDER BY key LOOP
    SELECT * INTO STRICT guard FROM production.spool_guard
    WHERE authority_id = load.authority_id
      AND spool_id = item.key
      AND registration_marker = (
        SELECT v->>'marker' FROM jsonb_array_elements(allocations) v WHERE v->>'spool_id' = item.key LIMIT 1
      );
    IF guard.uncertain_count > 0 OR (guard.stock->>'lower_g')::numeric - guard.outstanding_g < item.value::numeric THEN
      RETURN '{"outcome":"held","reason_code":"material_shortage"}'::jsonb;
    END IF;
  END LOOP;

  PERFORM production.assignment_fact(
    'plate', p_plate, 'queued', 'assigned', pl.revision + 1, actor,
    ARRAY['current_actor_authorized', 'preflight_valid', 'claim_and_commitments_valid', 'no_recovery_hold'],
    jsonb_build_object('attempt_id', p_attempt, 'load_review', p_review, 'circuit_revision', p_circuit_revision, 'allocation_group', v_group)
  );
  UPDATE production.plate SET state = 'assigned', revision = revision + 1 WHERE plate_id = p_plate;

  basis := allocations->0->'basis';
  INSERT INTO production.cost_basis_snapshot (
    attempt_id, plate_id, owner_id, project_key, captured_at, effective_at, authority_id,
    source_spool_id, registration_marker, source_revision, source_price, source_unit, priced_grams,
    currency, missing_reason, usage_input_id, rate_evidence, currency_revision, retain_until
  ) VALUES (
    p_attempt, p_plate, pl.owner_id, pl.project_key, now_at, (basis->>'effective_at')::timestamptz,
    load.authority_id, allocations->0->>'spool_id', allocations->0->>'marker', basis->>'source_revision',
    (basis->>'price')::numeric, basis->>'unit', (basis->>'priced_grams')::numeric, basis->>'currency',
    basis->>'missing_reason', basis->>'usage_input_id', basis->'rates', basis->>'currency_revision',
    now_at + interval '13 months'
  );

  INSERT INTO production.attempt (
    attempt_id, plate_id, artifact_id, approval_id, owner_id, project_key, printer_id,
    qualification_id, configuration_digest, configuration_revision
  ) VALUES (
    p_attempt, p_plate, pl.artifact_id, p_approval, pl.owner_id, pl.project_key, p_printer,
    p_qual, q.configuration_digest, q.configuration_revision
  );

  INSERT INTO production.execution_claim (
    attempt_id, printer_id, generation, lease_owner, lease_until, state
  ) VALUES (
    p_attempt, p_printer, q.registration_generation, actor,
    least(load.valid_until, now_at + interval '15 minutes'), 'active'
  ) RETURNING claim_id INTO claim;

  FOR entry IN SELECT value FROM jsonb_array_elements(allocations) LOOP
    v_seq := (entry->>'spool_sequence')::smallint;
    INSERT INTO production.material_reservation (
      attempt_id, owner_id, project_key, channel, spool_sequence, allocation_group,
      authority_id, spool_id, registration_marker, authority_generation, mapping_revision,
      source_revision, remaining_lower_g, reserved_g, expires_at, state, review_id,
      source_review_id, source_basis, circuit_id, circuit_revision
    ) VALUES (
      p_attempt, pl.owner_id, pl.project_key, (entry->>'channel')::int, v_seq,
      v_group, load.authority_id, entry->>'spool_id', entry->>'marker', load.authority_generation,
      load.revision, entry->>'revision', (entry->>'lower')::numeric, (entry->>'grams')::numeric,
      least(load.valid_until, now_at + interval '15 minutes'), 'held',
      CASE WHEN v_seq = 0 THEN p_review ELSE NULL END,
      p_review, entry->'basis', p_circuit, p_circuit_revision
    );
  END LOOP;

  INSERT INTO production.private_event (kind, owner_id, project_id, printer_id, occurred_at, source, source_key, payload)
  VALUES
    ('attempt.state_changed', pl.owner_id, nullif(pl.project_key, ''), p_printer, now_at,
     'manual_prepare', p_attempt::text, jsonb_build_object('attempt_id', p_attempt, 'state', 'not_started')),
    ('reservation.changed', pl.owner_id, nullif(pl.project_key, ''), p_printer, now_at,
     'job_plate', p_plate::text || '/' || (pl.revision + 1)::text,
     jsonb_build_object('plate_id', p_plate, 'attempt_id', p_attempt, 'state', 'assigned', 'allocation_group', v_group));

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'attempt_id', p_attempt,
    'claim_id', claim,
    'plate_id', p_plate,
    'revision', pl.revision + 1,
    'allocation_group', v_group
  );
END $$;
REVOKE ALL ON FUNCTION api.production_assign_plate_multi(
  uuid, text, uuid, uuid, uuid, bigint, uuid, uuid, bigint, uuid, jsonb, jsonb
) FROM PUBLIC;

CREATE FUNCTION api.production_expire_prestart_reservations(p_now timestamptz) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_now timestamptz := coalesce(p_now, clock_timestamp());
  v_actor text := coalesce(ctx.production_assignment_actor(NULL), ctx.production_usage_actor(true, NULL), ctx.task(), 'system');
  v_is_task boolean := coalesce(ctx.task() IN ('production_cost_capture', 'production_dispatch'), false);
  v_attempts int := 0;
  v_res_count int := 0;
  v_attempt_ids uuid[];
  v_plate_ids uuid[];
  v_printer_ids text[];
  circuits uuid[];
  keys jsonb;
  rec record;
  pl production.plate%ROWTYPE;
  a production.attempt%ROWTYPE;
  r_row production.material_reservation%ROWTYPE;
  ev jsonb;
BEGIN
  IF NOT v_is_task
     AND ctx.production_assignment_actor(NULL) IS NULL
     AND ctx.production_usage_actor(true, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  SELECT array_agg(DISTINCT t.attempt_id ORDER BY t.attempt_id),
         array_agg(DISTINCT t.plate_id ORDER BY t.plate_id),
         array_agg(DISTINCT t.printer_id ORDER BY t.printer_id)
  INTO v_attempt_ids, v_plate_ids, v_printer_ids
  FROM (
    SELECT a0.attempt_id, a0.plate_id, a0.printer_id
    FROM production.attempt a0
    WHERE a0.state = 'not_started'
      AND NOT a0.no_start_proven
      AND NOT EXISTS (SELECT 1 FROM production.command_intent ci WHERE ci.attempt_id = a0.attempt_id)
      AND EXISTS (
        SELECT 1 FROM production.material_reservation r0
        WHERE r0.attempt_id = a0.attempt_id AND r0.state = 'held' AND r0.expires_at <= v_now
      )
      AND NOT EXISTS (
        SELECT 1 FROM production.material_reservation r1
        WHERE r1.attempt_id = a0.attempt_id AND r1.state <> 'held'
      )
      AND (
        v_is_task
        OR (
          ctx.production_visible(a0.owner_id)
          AND (ctx.production_assignment_actor(a0.owner_id) IS NOT NULL
               OR ctx.production_usage_actor(true, a0.owner_id) IS NOT NULL)
          AND ctx.production_scope_related('attempt', a0.attempt_id)
        )
      )
  ) t;

  IF v_attempt_ids IS NULL OR cardinality(v_attempt_ids) = 0 THEN
    RETURN jsonb_build_object('outcome', 'ok', 'expired_attempts', 0, 'released_reservations', 0);
  END IF;

  SELECT array_agg(DISTINCT circuit_id) FILTER (WHERE circuit_id IS NOT NULL),
         jsonb_agg(DISTINCT jsonb_build_object(
           'authority_id', authority_id,
           'spool_id', spool_id,
           'registration_marker', registration_marker
         ))
  INTO circuits, keys
  FROM production.material_reservation
  WHERE attempt_id = ANY(v_attempt_ids);

  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  PERFORM 1 FROM production.circuit_guard WHERE circuit_id = ANY(coalesce(circuits, '{}'::uuid[])) ORDER BY circuit_id FOR UPDATE;
  PERFORM 1 FROM production.printer_guard WHERE printer_id = ANY(coalesce(v_printer_ids, '{}'::text[])) ORDER BY printer_id FOR UPDATE;
  PERFORM 1 FROM production.plate WHERE plate_id = ANY(coalesce(v_plate_ids, '{}'::uuid[])) ORDER BY plate_id FOR UPDATE;
  PERFORM 1 FROM production.attempt WHERE attempt_id = ANY(v_attempt_ids) ORDER BY attempt_id FOR UPDATE;
  PERFORM 1 FROM production.spool_guard g
  WHERE EXISTS (
    SELECT 1 FROM jsonb_to_recordset(coalesce(keys, '[]'::jsonb)) k(authority_id text, spool_id text, registration_marker text)
    WHERE (k.authority_id, k.spool_id, k.registration_marker) = (g.authority_id, g.spool_id, g.registration_marker)
  )
  ORDER BY g.authority_id, g.spool_id, g.registration_marker FOR UPDATE;

  FOR rec IN
    SELECT attempt_id, plate_id, printer_id
    FROM production.attempt
    WHERE attempt_id = ANY(v_attempt_ids)
    ORDER BY attempt_id
  LOOP
    SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = rec.attempt_id;
    SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = rec.plate_id;
    IF a.state <> 'not_started' OR a.no_start_proven
       OR EXISTS (SELECT 1 FROM production.command_intent WHERE attempt_id = rec.attempt_id)
       OR EXISTS (SELECT 1 FROM production.material_reservation WHERE attempt_id = rec.attempt_id AND state <> 'held')
       OR NOT EXISTS (SELECT 1 FROM production.material_reservation WHERE attempt_id = rec.attempt_id AND state = 'held' AND expires_at <= v_now) THEN
      CONTINUE;
    END IF;

    ev := jsonb_build_object('attempt_id', rec.attempt_id, 'reason', 'prestart_reservation_expired', 'expired_at', v_now);
    PERFORM production.assignment_fact(
      'attempt', rec.attempt_id, 'allocated', 'not_started', a.revision + 1, v_actor,
      ARRAY['prestart_withdrawal_authorized', 'no_start_admission_proven'], ev
    );
    UPDATE production.attempt
    SET state = 'cancelled', no_start_proven = true, previous_known_state = 'allocated', revision = revision + 1
    WHERE attempt_id = rec.attempt_id;
    UPDATE production.execution_claim
    SET state = 'released'
    WHERE attempt_id = rec.attempt_id AND state = 'active';

    FOR r_row IN
      UPDATE production.material_reservation
      SET state = 'released'
      WHERE attempt_id = rec.attempt_id AND state = 'held'
      RETURNING *
    LOOP
      INSERT INTO production.reservation_reconciliation_event (
        reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g, actor_id, evidence, occurred_at
      ) VALUES (
        r_row.reservation_id, r_row.attempt_id, r_row.owner_id, r_row.project_key,
        'prestart_expired', 0, v_actor, 'prestart_reservation_expired', v_now
      );
      v_res_count := v_res_count + 1;
    END LOOP;

    IF pl.state = 'assigned' THEN
      UPDATE production.readiness
      SET invalidated_at = v_now
      WHERE plate_id = rec.plate_id AND invalidated_at IS NULL AND consumed_at IS NULL;
      PERFORM production.assignment_fact(
        'plate', rec.plate_id, 'assigned', 'queued', pl.revision + 1, v_actor,
        ARRAY['current_actor_authorized', 'safe_prestart_release', 'commitments_released_or_reviewed'], ev
      );
      UPDATE production.plate SET state = 'queued', revision = revision + 1 WHERE plate_id = rec.plate_id;
    END IF;

    v_attempts := v_attempts + 1;
  END LOOP;

  RETURN jsonb_build_object('outcome', 'ok', 'expired_attempts', v_attempts, 'released_reservations', v_res_count);
END $$;
REVOKE ALL ON FUNCTION api.production_expire_prestart_reservations(timestamptz) FROM PUBLIC;

CREATE FUNCTION api.production_reconcile_live_deduction(
  p_attempt uuid, p_authority text, p_generation bigint, p_spool text,
  p_marker text, p_confirmed_g numeric, p_observed_lower_g numeric, p_source_revision text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text := coalesce(ctx.production_usage_actor(true, NULL), ctx.task(), 'system');
  v_is_task boolean := coalesce(ctx.task() IN ('production_cost_capture', 'production_dispatch'), false);
  a production.attempt%ROWTYPE;
  sg production.spool_guard%ROWTYPE;
  r_row production.material_reservation%ROWTYPE;
  v_now timestamptz := clock_timestamp();
  prior_lower numeric;
  v_remaining numeric;
  v_step numeric;
  v_applied numeric := 0;
  v_reason text;
BEGIN
  IF NOT v_is_task
     AND ctx.production_usage_actor(true, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF NOT v_is_task THEN
    IF ctx.production_usage_actor(true, a.owner_id) IS NULL
       OR NOT ctx.production_scope_related('attempt', a.attempt_id) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  END IF;

  PERFORM 1 FROM production.spool_guard sg0
  WHERE (sg0.authority_id = p_authority AND sg0.spool_id = p_spool AND sg0.registration_marker = p_marker)
     OR EXISTS (
       SELECT 1 FROM production.material_reservation mr0
       WHERE mr0.attempt_id = p_attempt
         AND mr0.spool_id = p_spool
         AND mr0.state = 'held'
         AND mr0.authority_id = sg0.authority_id
         AND mr0.registration_marker = sg0.registration_marker
     )
  ORDER BY sg0.authority_id, sg0.spool_id, sg0.registration_marker
  FOR UPDATE;

  SELECT * INTO sg FROM production.spool_guard
  WHERE authority_id = p_authority AND spool_id = p_spool AND registration_marker = p_marker;

  IF p_source_revision IS NOT NULL AND EXISTS (
    SELECT 1
    FROM production.reservation_reconciliation_event e
    JOIN production.material_reservation mr ON mr.reservation_id = e.reservation_id
    WHERE e.attempt_id = p_attempt
      AND mr.spool_id = p_spool
      AND e.source_revision = p_source_revision
  ) THEN
    RETURN jsonb_build_object(
      'outcome', 'ok',
      'idempotent', true,
      'applied_g', 0,
      'outstanding_g', coalesce(sg.outstanding_g, 0),
      'free_g', CASE
        WHEN sg.spool_id IS NOT NULL AND (sg.stock->>'lower_g') IS NOT NULL
          THEN greatest(0, (sg.stock->>'lower_g')::numeric - sg.outstanding_g)
        ELSE 0
      END
    );
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM production.inventory_authority
    WHERE singleton AND verified AND authority_id = p_authority AND generation = p_generation
  ) OR sg.spool_id IS NULL THEN
    v_reason := 'authority_or_marker_mismatch';
    FOR r_row IN
      UPDATE production.material_reservation
      SET state = 'uncertain',
          discrepancy_reason = v_reason,
          live_source_revision = coalesce(p_source_revision, live_source_revision)
      WHERE attempt_id = p_attempt
        AND spool_id = p_spool
        AND state = 'held'
      RETURNING *
    LOOP
      INSERT INTO production.reservation_reconciliation_event (
        reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
        observed_lower_g, source_revision, discrepancy_reason, actor_id, occurred_at
      ) VALUES (
        r_row.reservation_id, r_row.attempt_id, r_row.owner_id, r_row.project_key,
        'discrepancy_flagged', 0, p_observed_lower_g, p_source_revision, v_reason, v_actor, v_now
      );
    END LOOP;
    RETURN jsonb_build_object('outcome', 'uncertain', 'reason_code', v_reason);
  END IF;

  prior_lower := (sg.stock->>'lower_g')::numeric;

  IF prior_lower IS NULL
     OR p_observed_lower_g IS NULL OR p_observed_lower_g < 0
     OR p_observed_lower_g > prior_lower
     OR p_confirmed_g IS NULL OR p_confirmed_g <= 0
     OR p_confirmed_g > (prior_lower - p_observed_lower_g) THEN
    v_reason := 'unverified_deduction';
    IF prior_lower IS NOT NULL AND p_observed_lower_g IS NOT NULL AND p_observed_lower_g >= 0 AND p_observed_lower_g < prior_lower THEN
      UPDATE production.spool_guard
      SET observed_at = v_now,
          stock_generation = p_generation,
          stock_revision = coalesce(p_source_revision, stock_revision),
          stock = jsonb_set(coalesce(stock, '{}'::jsonb), '{lower_g}', to_jsonb(p_observed_lower_g))
      WHERE authority_id = p_authority AND spool_id = p_spool AND registration_marker = p_marker;
    END IF;
    FOR r_row IN
      UPDATE production.material_reservation
      SET state = 'uncertain',
          discrepancy_reason = v_reason,
          live_source_revision = coalesce(p_source_revision, live_source_revision)
      WHERE attempt_id = p_attempt
        AND authority_id = p_authority
        AND spool_id = p_spool
        AND registration_marker = p_marker
        AND state = 'held'
      RETURNING *
    LOOP
      INSERT INTO production.reservation_reconciliation_event (
        reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
        observed_lower_g, source_revision, discrepancy_reason, actor_id, occurred_at
      ) VALUES (
        r_row.reservation_id, r_row.attempt_id, r_row.owner_id, r_row.project_key,
        'discrepancy_flagged', 0, p_observed_lower_g, p_source_revision, v_reason, v_actor, v_now
      );
    END LOOP;
    RETURN jsonb_build_object('outcome', 'uncertain', 'reason_code', v_reason);
  END IF;

  v_remaining := p_confirmed_g;
  FOR r_row IN
    SELECT * FROM production.material_reservation
    WHERE attempt_id = p_attempt
      AND authority_id = p_authority
      AND authority_generation = p_generation
      AND spool_id = p_spool
      AND registration_marker = p_marker
      AND state = 'held'
    ORDER BY channel, spool_sequence
    FOR UPDATE
  LOOP
    EXIT WHEN v_remaining <= 0;
    v_step := least(r_row.reserved_g - r_row.reconciled_g, v_remaining);
    IF v_step > 0 THEN
      UPDATE production.material_reservation
      SET reconciled_g = reconciled_g + v_step,
          live_reconciled_at = v_now,
          live_source_revision = coalesce(p_source_revision, live_source_revision)
      WHERE reservation_id = r_row.reservation_id;

      INSERT INTO production.reservation_reconciliation_event (
        reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
        observed_lower_g, source_revision, actor_id, occurred_at
      ) VALUES (
        r_row.reservation_id, r_row.attempt_id, r_row.owner_id, r_row.project_key,
        'live_deduction', v_step, p_observed_lower_g, p_source_revision, v_actor, v_now
      );
      v_applied := v_applied + v_step;
      v_remaining := v_remaining - v_step;
    END IF;
  END LOOP;

  IF v_applied > 0 OR EXISTS (
    SELECT 1 FROM production.material_reservation
    WHERE attempt_id = p_attempt
      AND spool_id = p_spool
      AND state = 'held'
  ) THEN
    UPDATE production.spool_guard
    SET observed_at = v_now,
        stock_generation = p_generation,
        stock_revision = coalesce(p_source_revision, stock_revision),
        stock = jsonb_set(coalesce(stock, '{}'::jsonb), '{lower_g}', to_jsonb(p_observed_lower_g))
    WHERE authority_id = p_authority AND spool_id = p_spool AND registration_marker = p_marker
    RETURNING * INTO STRICT sg;
  END IF;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'applied_g', v_applied,
    'outstanding_g', sg.outstanding_g,
    'free_g', greatest(0, (sg.stock->>'lower_g')::numeric - sg.outstanding_g)
  );
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_live_deduction(
  uuid, text, bigint, text, text, numeric, numeric, text
) FROM PUBLIC;

CREATE FUNCTION api.production_reconcile_terminal_usage(
  p_attempt uuid, p_authority text, p_generation bigint, p_spool text, p_marker text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text := coalesce(ctx.task(), 'production_cost_capture');
  a production.attempt%ROWTYPE;
  sg production.spool_guard%ROWTYPE;
  r_row production.material_reservation%ROWTYPE;
  v_evidence_id uuid;
  v_source_revision text;
  v_now timestamptz := clock_timestamp();
  v_count int := 0;
BEGIN
  IF NOT coalesce(ctx.task() = 'production_cost_capture', false) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT * INTO sg FROM production.spool_guard
  WHERE authority_id = p_authority AND spool_id = p_spool AND registration_marker = p_marker
  FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;

  SELECT ul.evidence_id, us.source_revision
  INTO v_evidence_id, v_source_revision
  FROM production.usage_link ul
  JOIN production.usage_source us ON us.evidence_id = ul.evidence_id
  WHERE ul.attempt_id = p_attempt
    AND us.status = 'writer_confirmed'
    AND us.authority_id = p_authority
    AND us.authority_generation = p_generation
    AND us.spool_id = p_spool
    AND us.registration_marker = p_marker
  ORDER BY us.observed_at DESC, ul.recorded_at DESC, ul.evidence_id DESC
  LIMIT 1;
  IF NOT FOUND THEN
    RETURN '{"outcome":"conflict","reason_code":"writer_confirmed_link_missing"}'::jsonb;
  END IF;

  FOR r_row IN
    UPDATE production.material_reservation
    SET state = 'consumed'
    WHERE attempt_id = p_attempt
      AND authority_id = p_authority
      AND authority_generation = p_generation
      AND spool_id = p_spool
      AND registration_marker = p_marker
      AND state = 'held'
    RETURNING *
  LOOP
    INSERT INTO production.reservation_reconciliation_event (
      reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
      source_revision, actor_id, evidence, occurred_at
    ) VALUES (
      r_row.reservation_id, r_row.attempt_id, r_row.owner_id, r_row.project_key,
      'terminal_consumed', 0, v_source_revision, v_actor, v_evidence_id::text, v_now
    );
    v_count := v_count + 1;
  END LOOP;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'consumed_count', v_count,
    'evidence_id', v_evidence_id
  );
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_terminal_usage(uuid, text, bigint, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_reconcile_reservation_resolve(
  p_reservation uuid, p_action text, p_evidence text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  r production.material_reservation%ROWTYPE;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_usage_actor(true, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_action NOT IN ('consumed', 'released')
     OR p_evidence IS NULL OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO r FROM production.material_reservation WHERE reservation_id = p_reservation FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_usage_actor(true, r.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), NULL) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF r.state <> 'uncertain' THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  PERFORM 1 FROM production.spool_guard
  WHERE authority_id = r.authority_id AND spool_id = r.spool_id AND registration_marker = r.registration_marker
  FOR UPDATE;

  UPDATE production.material_reservation
  SET state = p_action, discrepancy_reason = NULL
  WHERE reservation_id = p_reservation;

  INSERT INTO production.reservation_reconciliation_event (
    reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
    actor_id, evidence, occurred_at
  ) VALUES (
    r.reservation_id, r.attempt_id, r.owner_id, r.project_key,
    'reviewer_resolved', 0, actor, btrim(p_evidence), v_now
  );

  RETURN jsonb_build_object('outcome', 'ok', 'reservation_id', p_reservation, 'state', p_action);
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_reservation_resolve(uuid, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_assignment_outbox_advance(
  p_cursor_name text, p_event_epoch uuid, p_last_sequence bigint,
  p_rule_set_digest text, p_projection_id uuid
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  cur production.assignment_outbox_cursor%ROWTYPE;
  v_now timestamptz := clock_timestamp();
  v_ids uuid[];
BEGIN
  IF NOT coalesce(ctx.task() IN ('production_cost_capture', 'production_dispatch'), false)
    AND ctx.production_rules_actor('publish', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_cursor_name IS NULL OR length(btrim(p_cursor_name)) NOT BETWEEN 1 AND 128
     OR p_event_epoch IS NULL OR p_last_sequence IS NULL OR p_last_sequence < 0 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  SELECT * INTO cur FROM production.assignment_outbox_cursor WHERE cursor_name = p_cursor_name FOR UPDATE;
  IF FOUND AND cur.event_epoch = p_event_epoch
     AND p_projection_id IS NOT NULL
     AND p_projection_id = ANY(cur.processed_projection_ids) THEN
    RETURN jsonb_build_object('outcome', 'duplicate', 'cursor_name', p_cursor_name);
  END IF;

  IF NOT FOUND OR cur.event_epoch IS DISTINCT FROM p_event_epoch THEN
    v_ids := CASE WHEN p_projection_id IS NULL THEN '{}'::uuid[] ELSE ARRAY[p_projection_id] END;
    INSERT INTO production.assignment_outbox_cursor (
      cursor_name, event_epoch, last_stream_sequence, last_rule_set_digest, processed_projection_ids, updated_at
    ) VALUES (
      p_cursor_name, p_event_epoch, p_last_sequence, p_rule_set_digest, v_ids, v_now
    )
    ON CONFLICT (cursor_name) DO UPDATE SET
      event_epoch = EXCLUDED.event_epoch,
      last_stream_sequence = EXCLUDED.last_stream_sequence,
      last_rule_set_digest = EXCLUDED.last_rule_set_digest,
      processed_projection_ids = EXCLUDED.processed_projection_ids,
      updated_at = EXCLUDED.updated_at;
  ELSE
    v_ids := CASE
      WHEN p_projection_id IS NULL THEN cur.processed_projection_ids
      ELSE (cur.processed_projection_ids || p_projection_id)[greatest(1, cardinality(cur.processed_projection_ids) - 254):]
    END;
    UPDATE production.assignment_outbox_cursor
    SET last_stream_sequence = greatest(cur.last_stream_sequence, p_last_sequence),
        last_rule_set_digest = coalesce(p_rule_set_digest, cur.last_rule_set_digest),
        processed_projection_ids = v_ids,
        updated_at = v_now
    WHERE cursor_name = p_cursor_name;
  END IF;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'cursor_name', p_cursor_name,
    'event_epoch', p_event_epoch,
    'last_stream_sequence', p_last_sequence
  );
END $$;
REVOKE ALL ON FUNCTION api.production_assignment_outbox_advance(text, uuid, bigint, text, uuid) FROM PUBLIC;
