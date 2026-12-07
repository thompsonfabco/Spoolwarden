-- kind: expand
-- Stage 5: Delegated automation, arming latches, external exclusion qualification,
-- work orders, operator tasks, and shift handoffs.

INSERT INTO ops.task(name) VALUES ('production_automation');
INSERT INTO ops.task_grant(process, task) VALUES ('service_w', 'production_automation');

-- ---------------------------------------------------------------------------
-- 1. New Stage 5 tables (all ENABLE + FORCE ROW LEVEL SECURITY)
-- ---------------------------------------------------------------------------

CREATE TABLE production.external_exclusion_qualification (
  exclusion_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  printer_id text NOT NULL REFERENCES production.printer_profile(printer_id),
  qualification_id uuid NOT NULL REFERENCES production.profile_qualification(qualification_id),
  mode text NOT NULL CHECK (mode IN ('conditional_device_guard', 'external_exclusion', 'unqualified')),
  resident_queue_verified boolean NOT NULL DEFAULT false,
  startup_macro_verified boolean NOT NULL DEFAULT false,
  delayed_action_verified boolean NOT NULL DEFAULT false,
  alternate_paths_inventory jsonb NOT NULL CHECK (jsonb_typeof(alternate_paths_inventory) = 'object'),
  residual_limits text NOT NULL CHECK (length(btrim(residual_limits)) BETWEEN 1 AND 2000),
  evidence_digest text NOT NULL CHECK (evidence_digest ~ '^[0-9a-f]{64}$'),
  reviewer_id text NOT NULL CHECK (length(btrim(reviewer_id)) BETWEEN 1 AND 160),
  reviewed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  invalidated_at timestamptz,
  invalidation_reason text CHECK (invalidation_reason IS NULL OR length(btrim(invalidation_reason)) BETWEEN 1 AND 512)
);

CREATE FUNCTION production.keep_exclusion_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'retained external exclusion qualification is immutable' USING ERRCODE = '23514';
  END IF;
  IF OLD.invalidated_at IS NOT NULL OR NEW.invalidated_at IS NULL THEN
    RAISE EXCEPTION 'retained external exclusion qualification is immutable' USING ERRCODE = '23514';
  END IF;
  IF (OLD.exclusion_id, OLD.printer_id, OLD.qualification_id, OLD.mode, OLD.resident_queue_verified,
      OLD.startup_macro_verified, OLD.delayed_action_verified, OLD.alternate_paths_inventory,
      OLD.residual_limits, OLD.evidence_digest, OLD.reviewer_id, OLD.reviewed_at)
    IS DISTINCT FROM
     (NEW.exclusion_id, NEW.printer_id, NEW.qualification_id, NEW.mode, NEW.resident_queue_verified,
      NEW.startup_macro_verified, NEW.delayed_action_verified, NEW.alternate_paths_inventory,
      NEW.residual_limits, NEW.evidence_digest, NEW.reviewer_id, NEW.reviewed_at) THEN
    RAISE EXCEPTION 'retained external exclusion qualification is immutable' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.keep_exclusion_history() FROM PUBLIC;

CREATE TRIGGER external_exclusion_qualification_immutable
  BEFORE UPDATE OR DELETE ON production.external_exclusion_qualification
  FOR EACH ROW EXECUTE FUNCTION production.keep_exclusion_history();

CREATE TABLE production.automation_grant (
  grant_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(btrim(owner_id)) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '',
  scope_kind text NOT NULL CHECK (scope_kind IN ('site', 'pool', 'printer')),
  scope_id text NOT NULL CHECK (length(btrim(scope_id)) BETWEEN 1 AND 160),
  pool_id text,
  printer_id text REFERENCES production.printer_profile(printer_id),
  allowed_actions text[] NOT NULL CHECK (allowed_actions <@ ARRAY['stage', 'start'] AND cardinality(allowed_actions) >= 1),
  job_class text NOT NULL DEFAULT 'standard' CHECK (length(btrim(job_class)) BETWEEN 1 AND 64),
  armed_by text NOT NULL CHECK (length(btrim(armed_by)) BETWEEN 1 AND 160),
  arm_generation bigint NOT NULL CHECK (arm_generation > 0),
  policy_revision bigint NOT NULL CHECK (policy_revision > 0),
  qualification_id uuid REFERENCES production.profile_qualification(qualification_id),
  exclusion_qualification_id uuid REFERENCES production.external_exclusion_qualification(exclusion_id),
  window_start timestamptz NOT NULL,
  window_end timestamptz NOT NULL CHECK (window_end > window_start),
  armed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  revoked_at timestamptz,
  revoked_by text,
  revoke_reason text CHECK (revoke_reason IS NULL OR length(btrim(revoke_reason)) BETWEEN 1 AND 512)
);

CREATE UNIQUE INDEX production_one_active_automation_grant
  ON production.automation_grant(scope_kind, scope_id)
  WHERE revoked_at IS NULL;

CREATE FUNCTION production.keep_automation_grant_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'retained automation grant is immutable' USING ERRCODE = '23514';
  END IF;
  IF OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL THEN
    RAISE EXCEPTION 'retained automation grant is immutable' USING ERRCODE = '23514';
  END IF;
  IF (OLD.grant_id, OLD.owner_id, OLD.project_key, OLD.scope_kind, OLD.scope_id, OLD.pool_id, OLD.printer_id,
      OLD.allowed_actions, OLD.job_class, OLD.armed_by, OLD.arm_generation, OLD.policy_revision,
      OLD.qualification_id, OLD.exclusion_qualification_id, OLD.window_start, OLD.window_end, OLD.armed_at)
    IS DISTINCT FROM
     (NEW.grant_id, NEW.owner_id, NEW.project_key, NEW.scope_kind, NEW.scope_id, NEW.pool_id, NEW.printer_id,
      NEW.allowed_actions, NEW.job_class, NEW.armed_by, NEW.arm_generation, NEW.policy_revision,
      NEW.qualification_id, NEW.exclusion_qualification_id, NEW.window_start, NEW.window_end, NEW.armed_at) THEN
    RAISE EXCEPTION 'retained automation grant is immutable' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.keep_automation_grant_history() FROM PUBLIC;

CREATE TRIGGER automation_grant_immutable
  BEFORE UPDATE OR DELETE ON production.automation_grant
  FOR EACH ROW EXECUTE FUNCTION production.keep_automation_grant_history();

CREATE TABLE production.automation_latch (
  scope_kind text NOT NULL CHECK (scope_kind IN ('site', 'pool', 'printer')),
  scope_id text NOT NULL CHECK (length(btrim(scope_id)) BETWEEN 1 AND 160),
  owner_id text NOT NULL CHECK (length(btrim(owner_id)) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '',
  pool_id text,
  armed boolean NOT NULL DEFAULT false,
  latch_generation bigint NOT NULL DEFAULT 1 CHECK (latch_generation > 0),
  active_grant_id uuid REFERENCES production.automation_grant(grant_id),
  disarmed_at timestamptz,
  disarmed_by text,
  disarm_reason text CHECK (disarm_reason IS NULL OR length(btrim(disarm_reason)) BETWEEN 1 AND 512),
  PRIMARY KEY (scope_kind, scope_id),
  CHECK ((armed = false AND active_grant_id IS NULL) OR (armed = true AND active_grant_id IS NOT NULL))
);

CREATE TABLE production.work_order (
  work_order_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(btrim(owner_id)) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '',
  title text NOT NULL CHECK (length(btrim(title)) BETWEEN 1 AND 200),
  customer_ref text CHECK (customer_ref IS NULL OR length(btrim(customer_ref)) <= 160),
  priority integer NOT NULL DEFAULT 50 CHECK (priority BETWEEN 0 AND 100),
  aging_cap_bonus integer NOT NULL DEFAULT 25 CHECK (aging_cap_bonus BETWEEN 0 AND 100),
  due_at timestamptz,
  requested_quantity integer NOT NULL CHECK (requested_quantity > 0),
  routing_policy text NOT NULL DEFAULT 'manual' CHECK (routing_policy IN ('manual', 'recommend', 'auto_assign', 'auto_start_eligible')),
  state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'held', 'fulfilled', 'cancelled')),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE production.operator_task (
  task_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(btrim(owner_id)) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '',
  pool_id text,
  printer_id text REFERENCES production.printer_profile(printer_id),
  plate_id uuid REFERENCES production.plate(plate_id),
  attempt_id uuid REFERENCES production.attempt(attempt_id),
  work_order_id uuid REFERENCES production.work_order(work_order_id),
  task_kind text NOT NULL CHECK (task_kind IN ('bed_clearance', 'material_load', 'qa_inspection', 'rework_review', 'shift_handoff')),
  state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'claimed', 'completed', 'invalidated', 'escalated')),
  printer_generation bigint,
  idle_epoch bigint,
  config_revision bigint,
  evidence jsonb,
  assigned_to text,
  completed_by text,
  completed_at timestamptz,
  escalate_after timestamptz,
  escalated_at timestamptz,
  invalidated_at timestamptz,
  invalidation_reason text CHECK (invalidation_reason IS NULL OR length(btrim(invalidation_reason)) BETWEEN 1 AND 512),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE UNIQUE INDEX production_one_open_attempt_task
  ON production.operator_task(attempt_id, task_kind)
  WHERE attempt_id IS NOT NULL
    AND task_kind IN ('bed_clearance', 'qa_inspection')
    AND state IN ('open', 'claimed', 'escalated');

CREATE TABLE production.shift_handoff (
  handoff_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (length(btrim(owner_id)) BETWEEN 1 AND 160),
  project_key text NOT NULL DEFAULT '',
  pool_id text,
  outgoing_actor text NOT NULL CHECK (length(btrim(outgoing_actor)) BETWEEN 1 AND 160),
  incoming_actor text CHECK (incoming_actor IS NULL OR length(btrim(incoming_actor)) BETWEEN 1 AND 160),
  snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
  notes text NOT NULL DEFAULT '' CHECK (length(notes) <= 2000),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  acknowledged_at timestamptz
);

CREATE FUNCTION production.keep_shift_handoff_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'retained shift handoff is immutable' USING ERRCODE = '23514';
  END IF;
  IF OLD.acknowledged_at IS NOT NULL OR NEW.acknowledged_at IS NULL OR NEW.incoming_actor IS NULL THEN
    RAISE EXCEPTION 'retained shift handoff is immutable' USING ERRCODE = '23514';
  END IF;
  IF (OLD.handoff_id, OLD.owner_id, OLD.project_key, OLD.pool_id, OLD.outgoing_actor,
      OLD.snapshot, OLD.notes, OLD.created_at)
    IS DISTINCT FROM
     (NEW.handoff_id, NEW.owner_id, NEW.project_key, NEW.pool_id, NEW.outgoing_actor,
      NEW.snapshot, NEW.notes, NEW.created_at) THEN
    RAISE EXCEPTION 'retained shift handoff is immutable' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.keep_shift_handoff_history() FROM PUBLIC;

CREATE TRIGGER shift_handoff_immutable
  BEFORE UPDATE OR DELETE ON production.shift_handoff
  FOR EACH ROW EXECUTE FUNCTION production.keep_shift_handoff_history();

-- ---------------------------------------------------------------------------
-- 2. Extensions to existing Stage 2 tables
-- ---------------------------------------------------------------------------

ALTER TABLE production.job
  ADD COLUMN work_order_id uuid REFERENCES production.work_order(work_order_id),
  ADD COLUMN priority integer NOT NULL DEFAULT 50,
  ADD COLUMN due_at timestamptz;

ALTER TABLE production.command_intent
  ADD COLUMN grant_id uuid REFERENCES production.automation_grant(grant_id),
  ADD COLUMN latch_generation bigint,
  ADD COLUMN origin text NOT NULL DEFAULT 'manual' CHECK (origin IN ('manual', 'automation')),
  ADD COLUMN delegated_by text;

ALTER TABLE production.run_inspection
  ADD COLUMN uninspected integer NOT NULL DEFAULT 0 CHECK (uninspected >= 0),
  ADD COLUMN material_lot text,
  ADD COLUMN qualification_id uuid REFERENCES production.profile_qualification(qualification_id),
  ADD COLUMN defect_codes text[] NOT NULL DEFAULT '{}',
  ADD COLUMN checklist jsonb;

-- ---------------------------------------------------------------------------
-- 3. ctx.* functions (owned by sw_ctx)
-- ---------------------------------------------------------------------------

GRANT SELECT ON
  production.automation_grant,
  production.automation_latch,
  production.external_exclusion_qualification,
  production.work_order,
  production.operator_task,
  production.shift_handoff,
  production.run_inspection,
  production.plate,
  production.job,
  production.attempt,
  production.command_intent,
  production.command_outbox,
  production.printer_profile,
  production.printer_guard
TO sw_ctx;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE FUNCTION ctx._op_scope_mac() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT encode(ctx._mac(convert_to('pm_op_scope|' || coalesce(ctx.user_id(), '') || '|' || session_user::text || '|' || pg_backend_pid()::text || '|' || ((extract(epoch FROM transaction_timestamp()) * 1000000)::bigint)::text, 'UTF8')), 'hex');
$$;

CREATE FUNCTION ctx.production_set_operator_scope(p_enable boolean) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF p_enable AND ctx.kind() = 'user' THEN
    PERFORM set_config('app.pm_op_scope', coalesce(ctx._op_scope_mac(), ''), true);
  ELSE
    PERFORM set_config('app.pm_op_scope', '', true);
  END IF;
END $$;

CREATE OR REPLACE FUNCTION ctx.production_scope_match(
  p_owner text, p_project text, p_pool text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  mode integer := ctx.production_scope_mode();
  op_scope boolean := (
    ctx.kind() = 'user'
    AND current_setting('app.pm_op_scope', true) = ctx._op_scope_mac()
  );
BEGIN
  IF mode <> 1 THEN RETURN mode = 0; END IF;
  IF ctx.kind() = 'service_account' THEN
    RETURN EXISTS (
      SELECT 1
        FROM identity.service_account s
        JOIN production.gateway_client_binding b ON b.service_account_id = s.id
        JOIN production.scope_project_map m ON m.owner_id = b.owner_id
        JOIN production.scope_membership person USING (department_key, site_key, project_scope)
       WHERE s.id = nullif((ctx._get())[6], '')
         AND s.active
         AND s.expires_at IS NOT NULL
         AND s.expires_at > clock_timestamp()
         AND NOT EXISTS (
           SELECT 1 FROM identity.service_account_disable d
            WHERE d.service_account_id = s.id
         )
         AND b.enabled
         AND b.revoked_at IS NULL
         AND s.owner_id = b.owner_id
         AND (ctx._get())[9] <> '1'
         AND b.owner_id = p_owner
         AND (cardinality(b.allowed_projects) = 0 OR coalesce(p_project, '') = ANY(b.allowed_projects))
         AND m.project_key = coalesce(p_project, '')
         AND person.user_id = b.owner_id
         AND person.pool_scope = ''
         AND (
           p_pool IS NULL
           OR EXISTS (
             SELECT 1
               FROM production.scope_pool_map pm
               JOIN production.scope_membership member
                 ON member.pool_scope = pm.pool_scope
                AND member.department_key = m.department_key
                AND member.site_key = m.site_key
                AND member.project_scope = m.project_scope
                AND member.user_id = person.user_id
              WHERE pm.owner_id = m.owner_id
                AND pm.project_key = m.project_key
                AND pm.pool_id = p_pool
           )
         )
    );
  END IF;
  IF NOT op_scope AND NOT coalesce(ctx.production_visible(p_owner), false) THEN RETURN false; END IF;
  RETURN EXISTS (
    SELECT 1
    FROM production.scope_project_map m
    JOIN production.scope_membership person
      USING (department_key, site_key, project_scope)
    WHERE m.owner_id = p_owner
      AND m.project_key = coalesce(p_project, '')
      AND person.user_id = ctx.user_id()
      AND person.pool_scope = ''
      AND (p_pool IS NULL OR EXISTS (
        SELECT 1
        FROM production.scope_pool_map pm
        JOIN production.scope_membership member
          ON member.pool_scope = pm.pool_scope
         AND member.department_key = m.department_key
         AND member.site_key = m.site_key
         AND member.project_scope = m.project_scope
         AND member.user_id = person.user_id
        WHERE pm.owner_id = m.owner_id
          AND pm.project_key = m.project_key
          AND pm.pool_id = p_pool
      ))
  );
END $$;

CREATE FUNCTION ctx.production_operator_scope_match(
  p_owner text, p_project text, p_pool text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  mode integer := ctx.production_scope_mode();
BEGIN
  IF ctx.kind() IS DISTINCT FROM 'user' OR ctx.user_id() IS NULL THEN RETURN false; END IF;
  IF mode <> 1 THEN RETURN mode = 0 AND coalesce(ctx.production_visible(p_owner), false); END IF;
  IF p_pool IS NULL AND NOT coalesce(ctx.production_visible(p_owner), false) THEN RETURN false; END IF;
  RETURN EXISTS (
    SELECT 1
    FROM production.scope_project_map m
    JOIN production.scope_membership person
      USING (department_key, site_key, project_scope)
    WHERE m.owner_id = p_owner
      AND m.project_key = coalesce(p_project, '')
      AND person.user_id = ctx.user_id()
      AND person.pool_scope = ''
      AND (p_pool IS NULL OR EXISTS (
        SELECT 1
        FROM production.scope_pool_map pm
        JOIN production.scope_membership member
          ON member.pool_scope = pm.pool_scope
         AND member.department_key = m.department_key
         AND member.site_key = m.site_key
         AND member.project_scope = m.project_scope
         AND member.user_id = person.user_id
        WHERE pm.owner_id = m.owner_id
          AND pm.project_key = m.project_key
          AND pm.pool_id = p_pool
      ))
  );
END $$;

CREATE OR REPLACE FUNCTION ctx.production_scope_event(p_owner text, p_project text, p_pool text, p_printer text, p_source text, p_payload jsonb)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE mode integer := ctx.production_scope_mode(); subject uuid;
BEGIN
  IF mode <> 1 THEN RETURN mode = 0; END IF;
  IF p_source = 'automation_latch' AND p_payload ? 'armed_by' AND p_payload->>'scope_kind' = 'site' THEN
    RETURN coalesce(ctx.production_visible(p_owner), false)
      AND ctx.production_scope_match(p_owner, p_project, NULL)
      AND p_pool IS NULL
      AND p_printer IS NULL
      AND EXISTS (
        SELECT 1 FROM production.automation_latch al
        WHERE al.scope_kind = 'site'
          AND al.scope_id = p_payload->>'scope_id'
          AND al.owner_id = p_owner
          AND al.project_key = coalesce(p_project, '')
          AND al.pool_id IS NULL
      );
  END IF;
  IF p_source = 'automation_latch' AND p_payload ? 'disarmed_by' THEN
    RETURN (p_payload->>'scope_kind' <> 'site' OR coalesce(ctx.production_visible(p_owner), false))
      AND ctx.production_operator_scope_match(p_owner, p_project, p_pool)
      AND (p_printer IS NULL OR EXISTS (
        SELECT 1 FROM production.printer_profile p
        WHERE p.printer_id = p_printer AND p.owner_id = p_owner
          AND ctx.production_operator_scope_match(p.owner_id, p.project_id, p.pool_id)
      ))
      AND (p_printer IS NOT NULL OR p_pool IS NOT NULL OR p_payload->>'scope_kind' = 'site')
      AND EXISTS (
        SELECT 1 FROM production.automation_latch al
        WHERE al.scope_kind = p_payload->>'scope_kind'
          AND al.scope_id = p_payload->>'scope_id'
          AND al.owner_id = p_owner
          AND al.project_key = coalesce(p_project, '')
          AND al.pool_id IS NOT DISTINCT FROM p_pool
      );
  END IF;
  IF NOT ctx.production_scope_match(p_owner, p_project, p_pool)
    OR (p_printer IS NOT NULL AND NOT ctx.production_scope_printer(p_owner, p_printer)) THEN RETURN false; END IF;
  IF p_source = 'configuration_drift' AND p_payload->>'reason' = 'station_configuration_drift' THEN
    RETURN coalesce(p_payload ?& ARRAY['reason','event_epoch','enrollment','registration_generation','profile_revision',
                  'approved_configuration_digest','observed_configuration_digest']
      AND (p_payload - ARRAY['reason','event_epoch','enrollment','registration_generation','profile_revision',
                  'approved_configuration_digest','observed_configuration_digest']) = '{}'::jsonb
      AND p_payload->>'event_epoch' = ctx.production_event_epoch()::text
      AND jsonb_typeof(p_payload->'enrollment') = 'number' AND p_payload->>'enrollment' ~ '^[0-9]+$'
      AND jsonb_typeof(p_payload->'registration_generation') = 'number' AND p_payload->>'registration_generation' ~ '^[0-9]+$'
      AND jsonb_typeof(p_payload->'profile_revision') = 'number' AND p_payload->>'profile_revision' ~ '^[1-9][0-9]*$'
      AND jsonb_typeof(p_payload->'approved_configuration_digest') = 'string'
      AND p_payload->>'approved_configuration_digest' ~ '^[0-9a-f]{64}$'
      AND jsonb_typeof(p_payload->'observed_configuration_digest') = 'string'
      AND p_payload->>'observed_configuration_digest' ~ '^[0-9a-f]{64}$'
      AND p_payload->>'approved_configuration_digest' <> p_payload->>'observed_configuration_digest'
      AND EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.printer_id = p_printer AND p.owner_id = p_owner
        AND coalesce(p.project_id, '') = coalesce(p_project, '') AND p.pool_id IS NOT DISTINCT FROM p_pool), false);
  END IF;
  CASE p_source
  WHEN 'job_admission' THEN
    subject := (p_payload->>'job_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.job WHERE job_id = subject AND owner_id = p_owner AND project_key = coalesce(p_project, ''));
  WHEN 'job_plate' THEN
    subject := (p_payload->>'plate_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.plate WHERE plate_id = subject AND owner_id = p_owner AND project_key = coalesce(p_project, ''));
  WHEN 'manual_inspection','manual_prepare','run_observation','work_withdrawal','configuration_drift','managed_usage','manual_dispatch','manual_reconcile' THEN
    subject := (p_payload->>'attempt_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id = subject AND owner_id = p_owner AND project_key = coalesce(p_project, ''));
  ELSE RETURN p_printer IS NOT NULL OR p_pool IS NOT NULL;
  END CASE;
EXCEPTION WHEN invalid_text_representation THEN RETURN false;
END $$;

CREATE FUNCTION ctx.production_automation_actor(
  p_action text, p_owner text, p_project text, p_pool text, p_printer text
) RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  perm text;
  need_step_up boolean := false;
  req_aal integer := 1;
  req_age integer := 900;
  sess_aal integer;
  sess_auth timestamptz;
BEGIN
  IF ctx.kind() IS DISTINCT FROM 'user' THEN RETURN NULL; END IF;
  IF p_action NOT IN ('arm', 'disarm', 'qualify', 'view') THEN RETURN NULL; END IF;
  IF p_owner IS NOT NULL THEN
    IF p_action IN ('arm', 'qualify') THEN
      IF NOT ctx.production_visible(p_owner) THEN RETURN NULL; END IF;
      IF NOT ctx.production_scope_match(p_owner, nullif(p_project, ''), p_pool) THEN RETURN NULL; END IF;
      IF p_printer IS NOT NULL AND NOT ctx.production_scope_printer(p_owner, p_printer) THEN RETURN NULL; END IF;
    ELSE
      IF p_action = 'disarm' AND p_pool IS NULL AND NOT coalesce(ctx.production_visible(p_owner), false) THEN RETURN NULL; END IF;
      IF NOT ctx.production_operator_scope_match(p_owner, nullif(p_project, ''), p_pool) THEN RETURN NULL; END IF;
      IF p_printer IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM production.printer_profile p
        WHERE p.printer_id = p_printer AND p.owner_id = p_owner
          AND ctx.production_operator_scope_match(p.owner_id, p.project_id, p.pool_id)
      ) THEN RETURN NULL; END IF;
    END IF;
  END IF;
  IF p_action = 'view' THEN
    IF ctx.has('production.fleet.view', 1::smallint) THEN RETURN ctx.user_id(); END IF;
    RETURN NULL;
  ELSIF p_action = 'disarm' THEN
    IF ctx.has('production.automation.disarm', 2::smallint) THEN RETURN ctx.user_id(); END IF;
    RETURN NULL;
  ELSIF p_action = 'arm' THEN
    perm := 'production.automation.arm';
    need_step_up := true;
  ELSE
    perm := 'production.fleet.configure';
    need_step_up := true;
  END IF;
  IF NOT ctx.has(perm, 2::smallint) THEN RETURN NULL; END IF;
  IF need_step_up THEN
    IF NOT ctx._floor_ok_p(ctx._get(), 'admin_function', false) THEN RETURN NULL; END IF;
    SELECT coalesce(overrides.aal, 1),
           least(
             coalesce(nullif(((xpath('/enterprise-policy/sessions/@root_op_max_age_s', doc))[1]::text)::int, 0), 900),
             overrides.age_s,
             nullif(((xpath('/enterprise-policy/step_up/@admin_max_age_s', doc))[1]::text)::int, 0)
           )
      INTO req_aal, req_age
      FROM (SELECT xmlparse(document document) AS doc FROM policy.document ORDER BY version DESC LIMIT 1) latest
      LEFT JOIN LATERAL (
        SELECT rule.aal, nullif(rule.max_age, 0) AS age_s
          FROM XMLTABLE('/enterprise-policy/step_up/function'
            PASSING doc COLUMNS fn text PATH '@name', aal integer PATH '@aal', max_age integer PATH '@max_age_s', level text PATH '@level') rule
         WHERE rule.fn = perm AND (rule.level IS NULL OR rule.level = 'RW')
         ORDER BY rule.level NULLS LAST LIMIT 1
      ) overrides ON true;
    SELECT s.aal, s.auth_time INTO sess_aal, sess_auth
      FROM auth.session s WHERE s.id = (ctx._get())[6];
    IF NOT FOUND OR sess_aal < coalesce(req_aal, 1)
      OR sess_auth IS NULL
      OR sess_auth NOT BETWEEN statement_timestamp() - make_interval(secs => coalesce(req_age, 900)) AND statement_timestamp() THEN
      RETURN NULL;
    END IF;
  END IF;
  RETURN ctx.user_id();
END $$;

CREATE FUNCTION ctx.production_automation_latch_status(p_scope_kind text, p_scope_id text)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  res jsonb;
BEGIN
  IF ctx.kind() IS DISTINCT FROM 'user'
    OR (NOT ctx.has('production.fleet.view', 1::smallint)
        AND NOT ctx.has('production.automation.disarm', 2::smallint)
        AND NOT ctx.has('production.automation.arm', 2::smallint)) THEN
    RETURN NULL;
  END IF;

  PERFORM set_config('app.pm_op_scope', coalesce(ctx._op_scope_mac(), ''), true);
  BEGIN
    SELECT jsonb_build_object(
      'latches', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'scope_kind', al.scope_kind,
          'scope_id', al.scope_id,
          'owner_id', al.owner_id,
          'project_key', al.project_key,
          'pool_id', al.pool_id,
          'armed', al.armed,
          'latch_generation', al.latch_generation,
          'active_grant_id', al.active_grant_id,
          'disarmed_at', al.disarmed_at,
          'disarmed_by', al.disarmed_by,
          'disarm_reason', al.disarm_reason,
          'grant', CASE WHEN ag.grant_id IS NULL THEN NULL ELSE jsonb_build_object(
            'grant_id', ag.grant_id,
            'allowed_actions', ag.allowed_actions,
            'job_class', ag.job_class,
            'armed_by', ag.armed_by,
            'arm_generation', ag.arm_generation,
            'policy_revision', ag.policy_revision,
            'qualification_id', ag.qualification_id,
            'exclusion_qualification_id', ag.exclusion_qualification_id,
            'window_start', ag.window_start,
            'window_end', ag.window_end,
            'armed_at', ag.armed_at,
            'revoked_at', ag.revoked_at
          ) END
        ) ORDER BY al.scope_kind, al.scope_id)
        FROM production.automation_latch al
        LEFT JOIN production.automation_grant ag ON ag.grant_id = al.active_grant_id
        WHERE (p_scope_kind IS NULL OR al.scope_kind = p_scope_kind)
          AND (p_scope_id IS NULL OR al.scope_id = p_scope_id)
          AND ctx.production_operator_scope_match(al.owner_id, nullif(al.project_key, ''), al.pool_id)
      ), '[]'::jsonb),
      'admitted_commands', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'command_id', ci.command_id,
          'attempt_id', ci.attempt_id,
          'printer_id', a.printer_id,
          'action', ci.action,
          'state', ci.state,
          'grant_id', ci.grant_id,
          'latch_generation', ci.latch_generation,
          'send_admitted_at', co.send_admitted_at,
          'acknowledged_at', co.acknowledged_at
        ) ORDER BY ci.created_at ASC, ci.command_id ASC)
        FROM production.command_intent ci
        JOIN production.command_outbox co ON co.command_id = ci.command_id
        JOIN production.attempt a ON a.attempt_id = ci.attempt_id
        JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
        WHERE ci.origin = 'automation'
          AND ci.state IN ('send_admitted', 'acknowledged', 'uncertain')
          AND ctx.production_operator_scope_match(ci.owner_id, nullif(ci.project_key, ''), pr.pool_id)
          AND (p_scope_kind IS NULL OR p_scope_id IS NULL
               OR (p_scope_kind = 'site' AND ci.owner_id = p_scope_id)
               OR (p_scope_kind = 'pool' AND pr.pool_id = p_scope_id)
               OR (p_scope_kind = 'printer' AND a.printer_id = p_scope_id))
      ), '[]'::jsonb)
    ) INTO res;
  EXCEPTION WHEN OTHERS THEN
    PERFORM set_config('app.pm_op_scope', '', true);
    RAISE;
  END;
  PERFORM set_config('app.pm_op_scope', '', true);
  RETURN res;
END $$;

CREATE FUNCTION ctx.production_work_order_summary(p_work_order uuid)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  WITH wo AS (
    SELECT *
    FROM production.work_order w
    WHERE w.work_order_id = p_work_order
      AND ctx.kind() = 'user'
      AND ctx.has('production.jobs.view', 1::smallint)
      AND ctx.production_visible(w.owner_id)
      AND ctx.production_scope_match(w.owner_id, nullif(w.project_key, ''), NULL)
  ),
  latest_qa AS (
    SELECT DISTINCT ON (ri.plate_id)
      ri.plate_id, ri.accepted, ri.rejected, ri.uninspected
    FROM production.run_inspection ri
    JOIN production.plate pl ON pl.plate_id = ri.plate_id
    JOIN production.job j ON j.job_id = pl.job_id
    JOIN wo ON wo.work_order_id = j.work_order_id
    WHERE NOT EXISTS (
      SELECT 1 FROM production.run_inspection newer WHERE newer.correction_of = ri.inspection_id
    )
    ORDER BY ri.plate_id, ri.recorded_at DESC, ri.revision DESC
  ),
  plate_stats AS (
    SELECT
      pl.plate_id,
      pl.job_id,
      pl.state,
      pl.expected_quantity,
      coalesce(qa.accepted, 0) AS accepted,
      coalesce(qa.rejected, 0) AS rejected,
      coalesce(qa.uninspected, 0) AS uninspected,
      j.created_at AS job_created_at,
      coalesce(j.due_at, wo.due_at) AS effective_due_at,
      least(
        wo.priority + greatest(0, floor(extract(epoch FROM clock_timestamp() - wo.created_at) / 3600))::integer,
        wo.priority + wo.aging_cap_bonus
      ) AS effective_priority
    FROM wo
    JOIN production.job j ON j.work_order_id = wo.work_order_id
    JOIN production.plate pl ON pl.job_id = j.job_id
    LEFT JOIN latest_qa qa ON qa.plate_id = pl.plate_id
  )
  SELECT jsonb_build_object(
    'work_order_id', wo.work_order_id,
    'owner_id', wo.owner_id,
    'project_key', wo.project_key,
    'title', wo.title,
    'customer_ref', wo.customer_ref,
    'priority', wo.priority,
    'aging_cap_bonus', wo.aging_cap_bonus,
    'effective_priority', least(
      wo.priority + greatest(0, floor(extract(epoch FROM clock_timestamp() - wo.created_at) / 3600))::integer,
      wo.priority + wo.aging_cap_bonus
    ),
    'due_at', wo.due_at,
    'requested_quantity', wo.requested_quantity,
    'routing_policy', wo.routing_policy,
    'state', wo.state,
    'revision', wo.revision,
    'created_at', wo.created_at,
    'updated_at', wo.updated_at,
    'requested', wo.requested_quantity,
    'accepted', coalesce((SELECT sum(ps.accepted)::integer FROM plate_stats ps), 0),
    'rejected', coalesce((SELECT sum(ps.rejected)::integer FROM plate_stats ps), 0),
    'uninspected', coalesce((SELECT sum(ps.uninspected)::integer FROM plate_stats ps), 0),
    'outstanding', greatest(0, wo.requested_quantity - coalesce((SELECT sum(ps.accepted)::integer FROM plate_stats ps), 0)),
    'surplus', greatest(0, coalesce((SELECT sum(ps.accepted)::integer FROM plate_stats ps), 0) - wo.requested_quantity),
    'unresolved_attempts', coalesce((
      SELECT count(*)::integer
      FROM production.attempt a
      JOIN production.plate pl ON pl.plate_id = a.plate_id
      JOIN production.job j ON j.job_id = pl.job_id
      WHERE j.work_order_id = wo.work_order_id
        AND a.state NOT IN ('completed', 'failed', 'cancelled')
    ), 0),
    'plates', coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'plate_id', ps.plate_id,
        'job_id', ps.job_id,
        'state', ps.state,
        'expected_quantity', ps.expected_quantity,
        'accepted', ps.accepted,
        'rejected', ps.rejected,
        'uninspected', ps.uninspected,
        'effective_priority', ps.effective_priority,
        'due_at', ps.effective_due_at
      ) ORDER BY ps.effective_priority DESC, ps.effective_due_at ASC NULLS LAST, ps.job_created_at ASC, ps.plate_id ASC)
      FROM plate_stats ps
    ), '[]'::jsonb)
  )
  FROM wo
$$;

CREATE FUNCTION ctx.production_work_order_list(p_state text, p_offset integer, p_limit integer)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() IS DISTINCT FROM 'user' OR NOT ctx.has('production.jobs.view', 1::smallint) THEN NULL
    ELSE coalesce((
      SELECT jsonb_agg(item)
      FROM (
        SELECT ctx.production_work_order_summary(w.work_order_id) AS item
        FROM production.work_order w
        WHERE ctx.production_visible(w.owner_id)
          AND ctx.production_scope_match(w.owner_id, nullif(w.project_key, ''), NULL)
          AND (p_state IS NULL OR w.state = p_state)
        ORDER BY least(
          w.priority + greatest(0, floor(extract(epoch FROM clock_timestamp() - w.created_at) / 3600))::integer,
          w.priority + w.aging_cap_bonus
        ) DESC,
        w.due_at ASC NULLS LAST,
        w.created_at ASC,
        w.work_order_id ASC
        OFFSET greatest(0, coalesce(p_offset, 0))
        LIMIT least(100, greatest(1, coalesce(p_limit, 50)))
      ) sub
    ), '[]'::jsonb)
  END
$$;

CREATE FUNCTION ctx.production_operator_tasks(
  p_pool text, p_kind text, p_state text, p_offset integer, p_limit integer
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() IS DISTINCT FROM 'user'
      OR (NOT ctx.has('production.fleet.view', 1::smallint) AND NOT ctx.has('production.fleet.ready', 1::smallint)) THEN NULL
    ELSE coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'task_id', t.task_id,
        'owner_id', t.owner_id,
        'project_key', t.project_key,
        'pool_id', t.pool_id,
        'printer_id', t.printer_id,
        'plate_id', t.plate_id,
        'attempt_id', t.attempt_id,
        'work_order_id', t.work_order_id,
        'task_kind', t.task_kind,
        'state', t.state,
        'printer_generation', t.printer_generation,
        'idle_epoch', t.idle_epoch,
        'config_revision', t.config_revision,
        'evidence', t.evidence,
        'assigned_to', t.assigned_to,
        'completed_by', t.completed_by,
        'completed_at', t.completed_at,
        'escalate_after', t.escalate_after,
        'escalated_at', t.escalated_at,
        'overdue', (t.escalate_after IS NOT NULL AND t.escalate_after < clock_timestamp() AND t.state IN ('open', 'claimed')),
        'invalidated_at', t.invalidated_at,
        'invalidation_reason', t.invalidation_reason,
        'revision', t.revision,
        'created_at', t.created_at
      ) ORDER BY (t.state = 'escalated') DESC, t.escalate_after ASC NULLS LAST, t.created_at ASC, t.task_id ASC)
      FROM (
        SELECT *
        FROM production.operator_task t0
        WHERE ctx.production_operator_scope_match(t0.owner_id, nullif(t0.project_key, ''), t0.pool_id)
          AND (p_pool IS NULL OR t0.pool_id = p_pool)
          AND (p_kind IS NULL OR t0.task_kind = p_kind)
          AND (p_state IS NULL OR t0.state = p_state)
        ORDER BY (t0.state = 'escalated') DESC, t0.escalate_after ASC NULLS LAST, t0.created_at ASC, t0.task_id ASC
        OFFSET greatest(0, coalesce(p_offset, 0))
        LIMIT least(100, greatest(1, coalesce(p_limit, 50)))
      ) t
    ), '[]'::jsonb)
  END
$$;

CREATE FUNCTION ctx.production_shift_handoffs(p_pool text, p_offset integer, p_limit integer)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() IS DISTINCT FROM 'user' OR NOT ctx.has('production.fleet.view', 1::smallint) THEN NULL
    ELSE coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'handoff_id', h.handoff_id,
        'owner_id', h.owner_id,
        'project_key', h.project_key,
        'pool_id', h.pool_id,
        'outgoing_actor', h.outgoing_actor,
        'incoming_actor', h.incoming_actor,
        'snapshot', h.snapshot,
        'notes', h.notes,
        'created_at', h.created_at,
        'acknowledged_at', h.acknowledged_at
      ) ORDER BY h.created_at DESC, h.handoff_id DESC)
      FROM (
        SELECT *
        FROM production.shift_handoff h0
        WHERE ctx.production_operator_scope_match(h0.owner_id, nullif(h0.project_key, ''), h0.pool_id)
          AND (p_pool IS NULL OR h0.pool_id = p_pool)
        ORDER BY h0.created_at DESC, h0.handoff_id DESC
        OFFSET greatest(0, coalesce(p_offset, 0))
        LIMIT least(100, greatest(1, coalesce(p_limit, 50)))
      ) h
    ), '[]'::jsonb)
  END
$$;

CREATE FUNCTION ctx.production_exclusion_qualifications(p_printer text)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN ctx.kind() IS DISTINCT FROM 'user' OR NOT ctx.has('production.fleet.view', 1::smallint) THEN NULL
    ELSE coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'exclusion_id', eq.exclusion_id,
        'printer_id', eq.printer_id,
        'qualification_id', eq.qualification_id,
        'mode', eq.mode,
        'resident_queue_verified', eq.resident_queue_verified,
        'startup_macro_verified', eq.startup_macro_verified,
        'delayed_action_verified', eq.delayed_action_verified,
        'alternate_paths_inventory', eq.alternate_paths_inventory,
        'residual_limits', eq.residual_limits,
        'evidence_digest', eq.evidence_digest,
        'reviewer_id', eq.reviewer_id,
        'reviewed_at', eq.reviewed_at,
        'invalidated_at', eq.invalidated_at,
        'invalidation_reason', eq.invalidation_reason
      ) ORDER BY eq.reviewed_at DESC, eq.exclusion_id DESC)
      FROM production.external_exclusion_qualification eq
      JOIN production.printer_profile pr ON pr.printer_id = eq.printer_id
      WHERE (p_printer IS NULL OR eq.printer_id = p_printer)
        AND ctx.production_visible(pr.owner_id)
        AND ctx.production_scope_match(pr.owner_id, nullif(pr.project_id, ''), pr.pool_id)
        AND ctx.production_scope_printer(pr.owner_id, pr.printer_id)
    ), '[]'::jsonb)
  END
$$;

REVOKE ALL ON FUNCTION
  ctx._op_scope_mac(),
  ctx.production_set_operator_scope(boolean),
  ctx.production_operator_scope_match(text, text, text),
  ctx.production_scope_event(text, text, text, text, text, jsonb),
  ctx.production_automation_actor(text, text, text, text, text),
  ctx.production_automation_latch_status(text, text),
  ctx.production_work_order_summary(uuid),
  ctx.production_work_order_list(text, integer, integer),
  ctx.production_operator_tasks(text, text, text, integer, integer),
  ctx.production_shift_handoffs(text, integer, integer),
  ctx.production_exclusion_qualifications(text)
FROM PUBLIC;

GRANT EXECUTE ON FUNCTION ctx.production_set_operator_scope(boolean) TO sw_owner;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- ---------------------------------------------------------------------------
-- 4. Extended production.fence_managed_recovery()
--    Preserves all 0026 behavior + disarms automation latches, revokes open
--    automation grants, invalidates open bed_clearance tasks, and disables
--    gateway_endpoint.native_enabled / revokes gateway_media_ticket when present.
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION production.fence_managed_recovery() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  a record;
  cmd record;
  facts text[];
  target text;
  from_phase text;
  evidence jsonb := jsonb_build_object('reason', 'guarded_restore');
  now_at timestamptz := clock_timestamp();
BEGIN
  IF NOT EXISTS (SELECT 1 FROM production.control WHERE singleton AND recovery_hold AND NOT admission_open FOR UPDATE) THEN
    RAISE EXCEPTION 'recovery fence required' USING ERRCODE = '23514';
  END IF;

  -- Stage 5 recovery fencing: unconditionally disarm latches, revoke open grants,
  -- invalidate open bed_clearance tasks, and fence Stage 3 native/media state if present.
  UPDATE production.automation_latch
    SET armed = false,
        active_grant_id = NULL,
        latch_generation = latch_generation + 1,
        disarmed_at = now_at,
        disarmed_by = COALESCE(disarmed_by, 'guarded_restore'),
        disarm_reason = 'guarded_restore';

  UPDATE production.automation_grant
    SET revoked_at = now_at,
        revoked_by = 'guarded_restore',
        revoke_reason = 'guarded_restore'
    WHERE revoked_at IS NULL;

  UPDATE production.operator_task
    SET state = 'invalidated',
        invalidated_at = now_at,
        invalidation_reason = 'guarded_restore',
        revision = revision + 1
    WHERE task_kind = 'bed_clearance'
      AND invalidated_at IS NULL;

  UPDATE production.gateway_endpoint
    SET native_enabled = false,
        revision = revision + 1
    WHERE native_enabled;

  UPDATE production.gateway_media_ticket
    SET revoked_at = now_at
    WHERE revoked_at IS NULL;

  -- Preserved 0026 recovery behavior:
  UPDATE production.job SET recovery_held = true WHERE request_payload IS NOT NULL;
  FOR cmd IN SELECT i.*, o.command_id AS delivery, o.send_admitted_at, o.acknowledged_at
    FROM production.command_intent i
    JOIN production.attempt a0 USING (attempt_id)
    JOIN production.plate p ON p.plate_id = a0.plate_id
    JOIN production.job j ON j.job_id = p.job_id
    LEFT JOIN production.command_outbox o ON o.command_id = i.command_id
    WHERE j.request_payload IS NOT NULL
      AND i.state IN ('pending', 'claimed', 'send_admitted', 'acknowledged')
    ORDER BY i.command_id FOR UPDATE OF i LOOP
    IF cmd.state IN ('pending', 'claimed') AND cmd.delivery IS NOT NULL AND cmd.send_admitted_at IS NULL AND cmd.acknowledged_at IS NULL THEN
      target := 'cancelled';
      facts := ARRAY['intent_withdrawal_authorized', 'no_prior_send_admission'];
    ELSIF cmd.state IN ('send_admitted', 'acknowledged') THEN
      target := 'uncertain';
      facts := ARRAY[CASE WHEN cmd.state = 'acknowledged' THEN 'command_response_or_effect_uncertain' ELSE 'command_response_uncertain' END, 'no_retry'];
    ELSE
      CONTINUE;
    END IF;
    PERFORM production.record_edge('command', cmd.command_id, cmd.state, target, cmd.revision + 1, 'guarded_restore', facts, evidence);
    UPDATE production.command_intent SET state = target, revision = revision + 1 WHERE command_id = cmd.command_id;
  END LOOP;

  FOR a IN SELECT a0.* FROM production.attempt a0 JOIN production.plate p USING (plate_id) JOIN production.job j USING (job_id)
    WHERE j.request_payload IS NOT NULL AND NOT a0.no_start_proven AND (
      (a0.state IN ('staging', 'starting', 'running', 'paused')
        AND EXISTS (SELECT 1 FROM production.execution_claim c WHERE c.attempt_id = a0.attempt_id AND c.state <> 'released'))
      OR (a0.state IN ('not_started', 'staged')
        AND (EXISTS (SELECT 1 FROM production.execution_claim c WHERE c.attempt_id = a0.attempt_id AND c.state <> 'released')
          OR EXISTS (SELECT 1 FROM production.material_reservation m WHERE m.attempt_id = a0.attempt_id AND m.state IN ('held', 'uncertain'))
          OR EXISTS (SELECT 1 FROM production.work_guard w WHERE w.printer_id = a0.printer_id)
          OR EXISTS (SELECT 1 FROM production.command_intent ci WHERE ci.attempt_id = a0.attempt_id AND ci.state NOT IN ('confirmed', 'rejected', 'cancelled'))))
    )
    ORDER BY a0.attempt_id FOR UPDATE OF a0 LOOP
    from_phase := production.attempt_phase(a.state, a.no_start_proven);
    facts := ARRAY[CASE WHEN from_phase = 'staging' THEN 'stage_outcome_ambiguous' ELSE 'observation_uncertain' END, 'claim_retained'];
    PERFORM production.record_edge('attempt', a.attempt_id, from_phase, 'uncertain', a.revision + 1, 'guarded_restore', facts, evidence);
    UPDATE production.attempt SET previous_known_state = from_phase, state = 'uncertain', revision = revision + 1 WHERE attempt_id = a.attempt_id;
  END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- 5. Extended api.production_admit_command_send(...)
--    Preserves all 0025/0026 behavior + enforces automation_latch, automation_grant,
--    active armed_by principal, and external_exclusion_qualification when origin='automation'.
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION api.production_admit_command_send(
  p_command uuid, p_expected_gen bigint, p_worker text, p_epoch uuid,
  p_observed_config text, p_circuit uuid, p_circuit_revision bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ctrl production.control%ROWTYPE;
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  ag production.automation_grant%ROWTYPE;
  al production.automation_latch%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  now_at timestamptz;
  evt_id uuid;
  reject_reason text;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_command IS NULL OR p_expected_gen IS NULL OR p_worker IS NULL
    OR length(btrim(p_worker)) NOT BETWEEN 1 AND 160 OR p_epoch IS NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  SELECT * INTO ctrl FROM production.control WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
  SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF NOT ctrl.admission_open AND ci.action NOT IN ('pause', 'cancel') THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  SELECT * INTO co FROM production.command_outbox WHERE command_id = p_command;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = ci.attempt_id;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;

  -- Canonical lock order: control -> automation_latch -> circuit_guard -> printer_guard -> plate -> attempt -> command
  IF ci.origin = 'automation' THEN
    PERFORM 1 FROM production.automation_latch
      WHERE (scope_kind = 'site' AND scope_id = a.owner_id)
         OR (scope_kind = 'pool' AND pr.pool_id IS NOT NULL AND scope_id = pr.pool_id)
         OR (scope_kind = 'printer' AND scope_id = a.printer_id)
      ORDER BY scope_kind, scope_id
      FOR SHARE;
  END IF;

  PERFORM production.lock_manual_guards(
    ARRAY(SELECT DISTINCT x FROM unnest(ARRAY[p_circuit, co.expected_circuit_id]) AS x WHERE x IS NOT NULL),
    ARRAY[a.printer_id], a.plate_id, a.attempt_id, '[]'::jsonb, p_command
  );
  now_at := clock_timestamp();
  SELECT * INTO STRICT ci FROM production.command_intent WHERE command_id = p_command;
  SELECT * INTO STRICT co FROM production.command_outbox WHERE command_id = p_command;
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = ci.attempt_id;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
  SELECT * INTO claim FROM production.execution_claim WHERE claim_id = ci.claim_id;
  IF ci.state IS DISTINCT FROM 'claimed' OR co.send_admitted_at IS NOT NULL OR co.delivery_epoch IS DISTINCT FROM p_epoch
    OR co.lease_generation IS DISTINCT FROM p_expected_gen OR co.lease_owner IS DISTINCT FROM p_worker
    OR co.lease_until IS NULL OR co.lease_until <= now_at
    OR claim.claim_id IS NULL OR claim.state IS DISTINCT FROM 'active'
    OR claim.generation IS DISTINCT FROM ci.claim_generation OR claim.lease_until <= now_at THEN
    RETURN '{"outcome":"conflict"}';
  END IF;

  IF NOT ctx.production_actor_authorized_for_dispatch(ci.actor_id, ci.action, ci.owner_id, nullif(ci.project_key, ''), pr.pool_id, a.printer_id) THEN
    reject_reason := 'actor_unauthorized';
  ELSIF ci.origin = 'automation' THEN
    IF ci.grant_id IS NULL OR ci.latch_generation IS NULL THEN
      reject_reason := 'automation_disarmed';
    ELSE
      SELECT * INTO ag FROM production.automation_grant WHERE grant_id = ci.grant_id;
      IF NOT FOUND OR ag.revoked_at IS NOT NULL
        OR now_at < ag.window_start OR now_at > ag.window_end
        OR NOT (ci.action = ANY(ag.allowed_actions)) THEN
        reject_reason := 'automation_disarmed';
      ELSE
        SELECT * INTO al FROM production.automation_latch
          WHERE scope_kind = ag.scope_kind AND scope_id = ag.scope_id;
        IF NOT FOUND OR NOT al.armed
          OR al.active_grant_id IS DISTINCT FROM ag.grant_id
          OR al.latch_generation IS DISTINCT FROM ci.latch_generation THEN
          reject_reason := 'automation_disarmed';
        ELSIF EXISTS (
          SELECT 1 FROM production.automation_latch other_l
          WHERE ((other_l.scope_kind = 'site' AND other_l.scope_id = a.owner_id)
              OR (other_l.scope_kind = 'pool' AND pr.pool_id IS NOT NULL AND other_l.scope_id = pr.pool_id)
              OR (other_l.scope_kind = 'printer' AND other_l.scope_id = a.printer_id))
            AND NOT other_l.armed
            AND other_l.disarmed_at IS NOT NULL
            AND other_l.disarmed_at >= ag.armed_at
        ) THEN
          reject_reason := 'automation_disarmed';
        ELSIF NOT EXISTS (
          SELECT 1 FROM identity.app_user u
          JOIN policy.function f ON f.canonical_key = 'production.automation.arm'
          JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u.role_id
          WHERE u.id = ag.armed_by AND u.active AND g.level >= 2
        ) THEN
          reject_reason := 'automation_disarmed';
        ELSIF ci.action = 'start' THEN
          IF ag.scope_kind = 'printer' THEN
            IF ag.exclusion_qualification_id IS NULL THEN
              reject_reason := 'external_exclusion_unqualified';
            ELSE
              SELECT * INTO eq FROM production.external_exclusion_qualification
                WHERE exclusion_id = ag.exclusion_qualification_id;
              IF NOT FOUND OR eq.printer_id IS DISTINCT FROM a.printer_id
                OR eq.invalidated_at IS NOT NULL
                OR eq.mode NOT IN ('conditional_device_guard', 'external_exclusion')
                OR (eq.mode = 'external_exclusion'
                    AND NOT (eq.resident_queue_verified AND eq.startup_macro_verified AND eq.delayed_action_verified)) THEN
                reject_reason := 'external_exclusion_unqualified';
              END IF;
            END IF;
          ELSE
            SELECT * INTO eq FROM production.external_exclusion_qualification
              WHERE printer_id = a.printer_id
                AND invalidated_at IS NULL
                AND mode IN ('conditional_device_guard', 'external_exclusion')
                AND (mode <> 'external_exclusion'
                     OR (resident_queue_verified AND startup_macro_verified AND delayed_action_verified))
              ORDER BY reviewed_at DESC, exclusion_id DESC
              LIMIT 1;
            IF NOT FOUND THEN
              reject_reason := 'external_exclusion_unqualified';
            END IF;
          END IF;
        END IF;
      END IF;
    END IF;
  END IF;

  IF reject_reason IS NOT NULL THEN
    NULL;
  ELSIF ci.action IN ('stage', 'start', 'resume') AND production.artifact_blob_held(a.artifact_id) THEN
    reject_reason := 'missing_blob';
  ELSIF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    reject_reason := 'recovery_hold';
  ELSIF coalesce(pg.maintenance_locked, false) THEN
    reject_reason := 'maintenance_locked';
  ELSIF pr.configuration_floor > a.configuration_revision OR a.configuration_digest IS DISTINCT FROM pr.config_digest THEN
    reject_reason := 'configuration_drift';
  ELSIF co.expected_configuration_revision IS NOT NULL
    AND a.configuration_revision IS DISTINCT FROM co.expected_configuration_revision THEN
    reject_reason := 'configuration_drift';
  ELSIF p_observed_config IS NOT NULL
    AND (p_observed_config !~ '^[0-9a-f]{64}$' OR pr.config_digest IS DISTINCT FROM p_observed_config OR a.configuration_digest IS DISTINCT FROM p_observed_config) THEN
    reject_reason := 'configuration_drift';
  ELSIF ci.action = 'stage' AND (a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned') THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action = 'start' AND (a.state <> 'staged' OR pl.state <> 'assigned' OR co.readiness_id IS NULL
    OR (co.expected_circuit_id IS NOT NULL AND (p_circuit IS DISTINCT FROM co.expected_circuit_id OR p_circuit_revision IS DISTINCT FROM co.expected_circuit_revision))) THEN
    reject_reason := 'readiness_or_circuit_invalid';
  ELSIF ci.action = 'resume' AND (
    co.expected_circuit_id IS NULL OR co.expected_circuit_revision IS NULL
    OR p_circuit IS DISTINCT FROM co.expected_circuit_id OR p_circuit_revision IS DISTINCT FROM co.expected_circuit_revision
    OR NOT production.static_circuit(a.printer_id, co.expected_circuit_id, co.expected_circuit_revision)
  ) THEN
    reject_reason := 'readiness_or_circuit_invalid';
  ELSIF ci.action = 'resume' AND (a.state <> 'paused' OR pl.state <> 'executing' OR NOT co.confirm_intervention OR co.observation_id IS NULL) THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action = 'pause' AND (a.state <> 'running' OR pl.state <> 'executing' OR co.confirm_intervention OR co.observation_id IS NULL) THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action = 'cancel' AND (a.state NOT IN ('running', 'paused') OR pl.state <> 'executing' OR co.confirm_intervention OR co.observation_id IS NULL) THEN
    reject_reason := 'state_mismatch';
  ELSIF ci.action IN ('resume', 'pause', 'cancel') AND NOT EXISTS (
    SELECT 1
    FROM production.run_observation o
    JOIN production.observation_checkpoint c ON c.printer_id = a.printer_id
    JOIN production.endpoint_target_revision v ON v.kind = 'physical' AND v.target_id = a.printer_id
    WHERE o.observation_id = co.observation_id
      AND o.attempt_id = a.attempt_id
      AND o.identity_proof IN ('correlated_run', 'reconciled_run')
      AND o.run_identity = a.run_identity
      AND o.observed_state = a.state
      AND c.connectivity = 'online'
      AND c.event_epoch = ctrl.event_epoch
      AND o.event_epoch = c.event_epoch
      AND o.enrollment = v.generation
      AND c.registry_generation = pr.registry_generation
      AND o.generation = pr.registry_generation
      AND c.last_state = CASE WHEN a.state = 'running' THEN 'printing' ELSE 'paused' END
      AND o.occurred_at = c.last_report
      AND c.last_report BETWEEN now_at - interval '15 seconds' AND now_at
      AND NOT EXISTS (
        SELECT 1 FROM production.run_observation newer
        WHERE newer.attempt_id = a.attempt_id
          AND newer.observation_id <> co.observation_id
          AND newer.occurred_at >= o.occurred_at
      )
  ) THEN
    reject_reason := 'state_mismatch';
  END IF;

  IF reject_reason IS NULL AND ci.action = 'start' THEN
    IF NOT production.consume_start_readiness(p_command, co.readiness_id, p_epoch) THEN
      reject_reason := 'readiness_invalid';
    END IF;
  END IF;

  IF reject_reason IS NOT NULL THEN
    PERFORM production.dispatch_fact(
      'command', p_command, 'claimed', 'rejected', ci.revision + 1, p_worker,
      ARRAY['current_gate_rejection_recorded', 'no_prior_send_admission'],
      jsonb_build_object('reason', reject_reason, 'worker', p_worker)
    );
    UPDATE production.command_intent SET state = 'rejected', revision = revision + 1 WHERE command_id = p_command;
    UPDATE production.command_outbox
      SET lease_owner = NULL, lease_until = NULL, result_detail = jsonb_build_object('reason', reject_reason)
      WHERE command_id = p_command;
    RETURN jsonb_build_object('outcome', 'rejected', 'command_id', p_command, 'reason_code', reject_reason, 'revision', ci.revision + 1);
  END IF;

  IF ci.action = 'stage' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'allocated', 'staging', a.revision + 1, p_worker,
      ARRAY['current_stage_authority', 'claim_and_commitments_valid', 'no_recovery_hold'],
      jsonb_build_object('command_id', p_command, 'worker', p_worker)
    );
    UPDATE production.attempt SET state = 'staging', previous_known_state = 'allocated', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
  ELSIF ci.action = 'start' THEN
    PERFORM production.dispatch_fact(
      'attempt', a.attempt_id, 'staged', 'starting', a.revision + 1, p_worker,
      ARRAY['send_admission_committed_for_current_start', 'readiness_consumed_atomically'],
      jsonb_build_object('command_id', p_command, 'readiness_id', co.readiness_id, 'worker', p_worker)
    );
    UPDATE production.attempt SET state = 'starting', previous_known_state = 'staged', revision = revision + 1
      WHERE attempt_id = a.attempt_id;
    PERFORM production.dispatch_fact(
      'plate', pl.plate_id, 'assigned', 'executing', pl.revision + 1, p_worker,
      ARRAY['send_admission_committed_for_current_start', 'coupled_attempt_starting'],
      jsonb_build_object('command_id', p_command, 'attempt_id', a.attempt_id, 'worker', p_worker)
    );
    UPDATE production.plate SET state = 'executing', revision = revision + 1 WHERE plate_id = pl.plate_id;
  END IF;

  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.admitted', ci.owner_id, nullif(ci.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_dispatch', p_command::text || '/admitted',
      jsonb_build_object('command_id', p_command, 'attempt_id', a.attempt_id, 'action', ci.action,
        'actor_id', ci.actor_id, 'worker', p_worker, 'lease_generation', co.lease_generation,
        'origin', ci.origin, 'grant_id', ci.grant_id, 'latch_generation', ci.latch_generation));

  PERFORM production.dispatch_fact(
    'command', p_command, 'claimed', 'send_admitted', ci.revision + 1, p_worker,
    ARRAY['current_action_authority', 'all_action_specific_gates', 'durable_positive_audit', 'canonical_locks', 'generation_current'],
    jsonb_build_object('event_id', evt_id, 'worker', p_worker, 'lease_generation', co.lease_generation)
  );
  UPDATE production.command_intent SET state = 'send_admitted', revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox SET send_admitted_at = now_at, admitted_event_id = evt_id WHERE command_id = p_command;

  RETURN jsonb_build_object('outcome', 'ok', 'command_id', p_command, 'state', 'send_admitted',
    'revision', ci.revision + 1, 'admitted_event_id', evt_id, 'send_admitted_at', now_at,
    'exclusion_mode', eq.mode);
END $$;

-- ---------------------------------------------------------------------------
-- 5b. Extended Stage 2 functions with Stage 5 hooks
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION production.fence_station_configuration() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF OLD.config_digest IS DISTINCT FROM NEW.config_digest THEN
    NEW.revision := greatest(NEW.revision, OLD.revision + 1);
    NEW.configuration_floor := greatest(NEW.configuration_floor, OLD.configuration_floor + 1,
      (SELECT max(configuration_revision) + 1 FROM production.profile_qualification WHERE printer_id = OLD.printer_id));
    IF NEW.configuration_changed_at IS NULL OR OLD.configuration_changed_at IS NOT NULL
       AND NEW.configuration_changed_at <= OLD.configuration_changed_at THEN
      NEW.configuration_changed_at := clock_timestamp();
    END IF;
    UPDATE production.printer_guard SET ready_snapshot = NULL, idle_epoch = idle_epoch + 1 WHERE printer_id = OLD.printer_id;
    UPDATE production.readiness SET invalidated_at = NEW.configuration_changed_at WHERE printer_id = OLD.printer_id
      AND invalidated_at IS NULL AND consumed_at IS NULL;
    UPDATE production.external_exclusion_qualification
      SET invalidated_at = NEW.configuration_changed_at,
          invalidation_reason = 'configuration_drift'
      WHERE printer_id = OLD.printer_id AND invalidated_at IS NULL;
    UPDATE production.operator_task
      SET state = 'invalidated',
          invalidated_at = NEW.configuration_changed_at,
          invalidation_reason = 'configuration_drift',
          revision = revision + 1
      WHERE printer_id = OLD.printer_id
        AND task_kind IN ('bed_clearance', 'material_load')
        AND invalidated_at IS NULL
        AND state IN ('open', 'claimed', 'escalated', 'completed');
    UPDATE production.automation_grant
      SET revoked_at = NEW.configuration_changed_at,
          revoked_by = 'configuration_drift',
          revoke_reason = 'configuration_drift'
      WHERE grant_id IN (
        SELECT active_grant_id FROM production.automation_latch
        WHERE scope_kind = 'printer' AND scope_id = OLD.printer_id AND active_grant_id IS NOT NULL
      ) AND revoked_at IS NULL;
    UPDATE production.automation_latch
      SET armed = false,
          active_grant_id = NULL,
          latch_generation = latch_generation + 1,
          disarmed_at = NEW.configuration_changed_at,
          disarmed_by = 'configuration_drift',
          disarm_reason = 'configuration_drift'
      WHERE scope_kind = 'printer' AND scope_id = OLD.printer_id AND armed;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.fence_station_configuration() FROM PUBLIC;

CREATE OR REPLACE FUNCTION api.production_maintenance(
  p_printer text, p_locked boolean, p_reason text, p_revision bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  p production.printer_profile%ROWTYPE;
  actor text;
  guard production.printer_guard%ROWTYPE;
  now_at timestamptz;
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO p FROM production.printer_profile WHERE printer_id = p_printer FOR SHARE;
  actor := ctx.production_readiness_actor('production.maintenance.manage', p.owner_id);
  IF p.printer_id IS NULL OR actor IS NULL THEN RETURN '{"outcome":"not_found"}'; END IF;
  INSERT INTO production.printer_guard(printer_id, generation) VALUES (p_printer, p.registry_generation) ON CONFLICT DO NOTHING;
  SELECT * INTO STRICT guard FROM production.printer_guard WHERE printer_id = p_printer FOR UPDATE;
  IF p_locked IS NULL AND p_revision IS NULL AND p_reason IS NULL THEN
    RETURN jsonb_build_object('outcome', 'ok', 'maintenance_locked', guard.maintenance_locked, 'revision', guard.maintenance_revision);
  END IF;
  IF p_revision IS NULL OR p_locked IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  IF p_revision IS DISTINCT FROM guard.maintenance_revision OR (NOT p_locked AND guard.unsettled_claim IS NOT NULL) THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  now_at := clock_timestamp();
  UPDATE production.printer_guard
    SET maintenance_locked = p_locked, maintenance_revision = maintenance_revision + 1, ready_snapshot = NULL, idle_epoch = idle_epoch + 1
    WHERE printer_id = p_printer;
  UPDATE production.readiness SET invalidated_at = now_at WHERE printer_id = p_printer
    AND consumed_at IS NULL AND invalidated_at IS NULL;
  UPDATE production.operator_task
    SET state = 'invalidated',
        invalidated_at = now_at,
        invalidation_reason = 'maintenance',
        revision = revision + 1
    WHERE printer_id = p_printer
      AND task_kind IN ('bed_clearance', 'material_load')
      AND invalidated_at IS NULL
      AND state IN ('open', 'claimed', 'escalated', 'completed');
  UPDATE production.automation_grant
    SET revoked_at = now_at,
        revoked_by = actor,
        revoke_reason = p_reason
    WHERE grant_id IN (
      SELECT active_grant_id FROM production.automation_latch
      WHERE scope_kind = 'printer' AND scope_id = p_printer AND active_grant_id IS NOT NULL
    ) AND revoked_at IS NULL;
  UPDATE production.automation_latch
    SET armed = false,
        active_grant_id = NULL,
        latch_generation = latch_generation + 1,
        disarmed_at = now_at,
        disarmed_by = actor,
        disarm_reason = p_reason
    WHERE scope_kind = 'printer' AND scope_id = p_printer AND armed;
  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('maintenance.changed', p.owner_id, p.project_id, p.pool_id, p_printer, now_at, 'manual_maintenance',
      gen_random_uuid()::text, jsonb_build_object('locked', p_locked, 'actor', actor, 'reason', p_reason, 'revision', guard.maintenance_revision + 1));
  RETURN jsonb_build_object('outcome', 'ok', 'maintenance_locked', p_locked, 'revision', guard.maintenance_revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_maintenance(text, boolean, text, bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION api.production_claim_command(
  p_command uuid, p_worker text, p_epoch uuid, p_lease_s integer
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  ci production.command_intent%ROWTYPE;
  co production.command_outbox%ROWTYPE;
  a production.attempt%ROWTYPE;
  art production.artifact%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  ag production.automation_grant%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  now_at timestamptz;
  new_gen bigint;
  until_at timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_dispatch' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_command IS NULL OR p_worker IS NULL OR length(btrim(p_worker)) NOT BETWEEN 1 AND 160
    OR p_epoch IS NULL OR p_lease_s IS NULL OR p_lease_s NOT BETWEEN 1 AND 300 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch FOR SHARE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;
  SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF NOT EXISTS (
    SELECT 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch
      AND (admission_open OR ci.action IN ('pause', 'cancel'))
  ) THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  SELECT * INTO co FROM production.command_outbox WHERE command_id = p_command FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = ci.attempt_id;
  SELECT * INTO STRICT art FROM production.artifact WHERE artifact_id = a.artifact_id;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  IF ci.origin = 'automation' AND ci.grant_id IS NOT NULL THEN
    SELECT * INTO ag FROM production.automation_grant WHERE grant_id = ci.grant_id;
    IF FOUND THEN
      IF ag.scope_kind = 'printer' THEN
        IF ag.exclusion_qualification_id IS NOT NULL THEN
          SELECT * INTO eq FROM production.external_exclusion_qualification WHERE exclusion_id = ag.exclusion_qualification_id;
        END IF;
      ELSE
        SELECT * INTO eq FROM production.external_exclusion_qualification
          WHERE printer_id = a.printer_id
            AND invalidated_at IS NULL
            AND mode IN ('conditional_device_guard', 'external_exclusion')
            AND (mode <> 'external_exclusion'
                 OR (resident_queue_verified AND startup_macro_verified AND delayed_action_verified))
          ORDER BY reviewed_at DESC, exclusion_id DESC
          LIMIT 1;
      END IF;
    END IF;
  END IF;
  IF ci.state IS DISTINCT FROM 'pending' OR co.delivery_epoch IS DISTINCT FROM p_epoch OR co.send_admitted_at IS NOT NULL THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  new_gen := co.lease_generation + 1;
  now_at := clock_timestamp();
  until_at := now_at + make_interval(secs => p_lease_s);
  PERFORM production.dispatch_fact(
    'command', p_command, 'pending', 'claimed', ci.revision + 1, p_worker,
    ARRAY['eligible_intent', 'lease_generation_claimed_atomically', 'no_prior_send_admission'],
    jsonb_build_object('worker', p_worker, 'lease_generation', new_gen, 'epoch', p_epoch)
  );
  UPDATE production.command_intent SET state = 'claimed', revision = revision + 1 WHERE command_id = p_command;
  UPDATE production.command_outbox
    SET lease_owner = p_worker, lease_until = until_at, lease_generation = new_gen
    WHERE command_id = p_command;
  RETURN jsonb_build_object(
    'outcome', 'ok',
    'command_id', p_command,
    'attempt_id', ci.attempt_id,
    'printer_id', a.printer_id,
    'action', ci.action,
    'state', 'claimed',
    'revision', ci.revision + 1,
    'lease_generation', new_gen,
    'lease_until', until_at,
    'artifact_digest', art.digest,
    'byte_count', art.byte_length,
    'configuration_digest', a.configuration_digest,
    'configuration_revision', a.configuration_revision,
    'circuit_id', co.expected_circuit_id,
    'circuit_revision', co.expected_circuit_revision,
    'origin', ci.origin,
    'grant_id', ci.grant_id,
    'latch_generation', ci.latch_generation,
    'exclusion_mode', eq.mode,
    'armed_at', ag.armed_at,
    'grant_scope_kind', ag.scope_kind,
    'grant_scope_id', ag.scope_id,
    'owner_id', a.owner_id,
    'pool_id', pr.pool_id
  );
END $$;
REVOKE ALL ON FUNCTION api.production_claim_command(uuid, text, uuid, integer) FROM PUBLIC;

CREATE OR REPLACE FUNCTION api.production_observe_attempt(
  p_id uuid, p_attempt uuid, p_printer text, p_generation bigint, p_run text,
  p_state text, p_digest text, p_plate uuid, p_operation uuid, p_seen timestamptz,
  p_proof text, p_epoch uuid, p_enrollment bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  cmd production.command_intent%ROWTYPE;
  ctrl_cmd production.command_intent%ROWTYPE;
  ob production.run_observation%ROWTYPE;
  sent timestamptz;
  old_phase text;
  facts text[];
  evidence jsonb;
  terminal boolean;
  stored text;
  currently_held boolean;
  now_at timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_run_observe' THEN RETURN jsonb_build_object('outcome', 'denied'); END IF;
  IF p_id IS NULL OR p_operation IS NULL OR p_plate IS NULL OR p_generation IS NULL OR p_printer IS NULL OR p_run IS NULL
    OR p_digest IS NULL OR p_seen IS NULL OR p_seen > clock_timestamp() OR length(btrim(p_run)) NOT BETWEEN 1 AND 160
    OR p_state IS NULL OR p_state NOT IN ('running', 'paused', 'completed', 'failed', 'cancelled', 'uncertain', 'not_started')
    OR p_proof IS NULL OR p_proof NOT IN ('correlated_run', 'reconciled_run', 'confirmed_no_start', 'reconciled_no_start', 'ambiguous') THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  SELECT recovery_hold INTO currently_held FROM production.control WHERE singleton AND event_epoch = p_epoch FOR UPDATE;
  IF NOT FOUND OR NOT EXISTS (
    SELECT 1 FROM production.endpoint_target_revision
    WHERE kind = 'physical' AND target_id = p_printer AND generation = p_enrollment AND changed_at <= p_seen
  ) THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  SELECT * INTO ob FROM production.run_observation WHERE observation_id = p_id;
  IF FOUND THEN
    IF (ob.attempt_id, ob.printer_id, ob.generation, ob.run_identity, ob.observed_state, ob.identity_proof,
        ob.operation_id, ob.occurred_at, ob.artifact_digest, ob.plate_id, ob.event_epoch, ob.enrollment)
      IS NOT DISTINCT FROM
       (p_attempt, p_printer, p_generation, p_run, p_state, p_proof,
        p_operation, p_seen, p_digest, p_plate, p_epoch, p_enrollment) THEN
      RETURN jsonb_build_object('outcome', 'existing', 'observation_id', p_id);
    END IF;
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id = p_plate FOR UPDATE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt AND plate_id = pl.plate_id AND printer_id = p_printer FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome', 'not_found'); END IF;
  SELECT * INTO claim FROM production.execution_claim
    WHERE attempt_id = p_attempt AND printer_id = p_printer AND state IN ('active', 'uncertain') FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome', 'conflict'); END IF;
  SELECT * INTO cmd FROM production.command_intent
    WHERE operation_key = p_operation AND attempt_id = p_attempt
      AND action IN ('start', 'pause', 'resume', 'cancel')
      AND claim_id = claim.claim_id AND claim_generation = claim.generation
      AND state IN ('send_admitted', 'acknowledged', 'confirmed', 'uncertain') FOR UPDATE;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome', 'conflict'); END IF;
  SELECT send_admitted_at INTO sent FROM production.command_outbox WHERE command_id = cmd.command_id FOR UPDATE;
  IF sent IS NULL OR p_seen < sent OR EXISTS (SELECT 1 FROM production.run_observation WHERE attempt_id = p_attempt AND occurred_at > p_seen)
    OR (a.run_identity IS NOT NULL AND a.run_identity <> p_run)
    OR NOT EXISTS (SELECT 1 FROM production.artifact WHERE artifact_id = a.artifact_id AND digest = p_digest)
    OR NOT EXISTS (
      SELECT 1 FROM production.profile_qualification q
      JOIN production.printer_profile p ON p.printer_id = q.printer_id
      WHERE q.qualification_id = a.qualification_id AND q.registration_generation = p_generation
        AND p.registry_generation = p_generation AND p.owner_id = a.owner_id AND coalesce(p.project_id, '') = a.project_key
    ) THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  old_phase := production.attempt_phase(a.state, a.no_start_proven);
  terminal := p_state IN ('completed', 'failed', 'cancelled', 'not_started');
  IF p_state = 'not_started' AND (a.run_identity IS NOT NULL OR a.previous_known_state IN ('running', 'paused')) THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  IF old_phase = 'uncertain' THEN
    IF p_state = 'not_started' AND p_proof = 'reconciled_no_start' THEN
      facts := ARRAY['reconciliation_no_start_effect_proven'];
    ELSIF p_state <> 'not_started' AND p_proof = 'reconciled_run' THEN
      facts := ARRAY['reconciliation_' || p_state || '_evidence', 'exact_run_identity', 'terminal_identity_proven'];
    ELSE
      RETURN jsonb_build_object('outcome', 'conflict');
    END IF;
  ELSIF p_state = 'uncertain' AND p_proof = 'ambiguous' THEN
    facts := ARRAY['observation_uncertain', 'claim_retained'];
  ELSIF p_state = 'not_started' AND p_proof = 'confirmed_no_start' THEN
    facts := ARRAY['no_start_effect_proven'];
  ELSIF p_state NOT IN ('uncertain', 'not_started') AND p_proof = 'correlated_run' THEN
    facts := ARRAY['correlated_run_' || p_state, 'terminal_identity_proven'];
  ELSE
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM production.lifecycle_edge WHERE machine = 'attempt' AND from_state = old_phase AND to_state = p_state) THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  evidence := jsonb_build_object('observation', p_id, 'operation', p_operation, 'artifact_digest', p_digest, 'plate_id', p_plate);
  INSERT INTO production.run_observation(
    observation_id, attempt_id, printer_id, generation, run_identity, observed_state, identity_proof,
    operation_id, occurred_at, artifact_digest, plate_id, event_epoch, enrollment
  ) VALUES (
    p_id, p_attempt, p_printer, p_generation, p_run, p_state, p_proof,
    p_operation, p_seen, p_digest, p_plate, p_epoch, p_enrollment
  );
  PERFORM production.record_edge('attempt', p_attempt, old_phase, p_state, a.revision + 1, 'production_run_observe', facts, evidence);
  stored := CASE WHEN p_state = 'not_started' THEN 'cancelled' ELSE p_state END;
  UPDATE production.attempt
    SET state = stored,
        no_start_proven = (p_state = 'not_started'),
        revision = revision + 1,
        run_identity = CASE WHEN p_state = 'uncertain' THEN run_identity ELSE p_run END,
        previous_known_state = CASE WHEN p_state = 'uncertain' THEN old_phase ELSE previous_known_state END
    WHERE attempt_id = p_attempt;
  IF p_state = 'uncertain' THEN
    UPDATE production.execution_claim SET state = 'uncertain' WHERE claim_id = claim.claim_id;
  ELSIF terminal THEN
    now_at := clock_timestamp();
    UPDATE production.execution_claim SET state = 'released' WHERE claim_id = claim.claim_id;
    UPDATE production.readiness SET invalidated_at = now_at WHERE plate_id = p_plate AND invalidated_at IS NULL;
    IF pl.state = 'executing' THEN
      PERFORM production.move_plate(
        p_plate, CASE WHEN p_state = 'completed' THEN 'quality_review' ELSE 'rework_required' END,
        'production_run_observe',
        CASE WHEN p_state = 'completed' THEN ARRAY['attempt_completed_evidence', 'qa_inspection_pending']
             ELSE ARRAY['attempt_failed_cancelled_or_not_started_evidence', 'demand_still_open'] END,
        evidence
      );
    END IF;
    SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id;
    SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
    SELECT * INTO j FROM production.job WHERE job_id = pl.job_id;
    UPDATE production.operator_task
      SET state = 'invalidated',
          invalidated_at = now_at,
          invalidation_reason = 'terminal_attempt',
          revision = revision + 1
      WHERE printer_id = a.printer_id
        AND task_kind IN ('bed_clearance', 'material_load')
        AND invalidated_at IS NULL
        AND state IN ('open', 'claimed', 'escalated', 'completed');
    INSERT INTO production.operator_task(
      owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
      task_kind, state, printer_generation, idle_epoch, config_revision
    ) VALUES (
      a.owner_id, a.project_key, pr.pool_id, a.printer_id, a.plate_id, a.attempt_id, j.work_order_id,
      'bed_clearance', 'open', pg.generation, pg.idle_epoch, a.configuration_revision
    ) ON CONFLICT DO NOTHING;
    IF p_state = 'completed' THEN
      INSERT INTO production.operator_task(
        owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
        task_kind, state
      ) VALUES (
        a.owner_id, a.project_key, pr.pool_id, a.printer_id, a.plate_id, a.attempt_id, j.work_order_id,
        'qa_inspection', 'open'
      ) ON CONFLICT DO NOTHING;
    ELSIF NOT EXISTS (
      SELECT 1 FROM production.operator_task t
      WHERE t.attempt_id = a.attempt_id AND t.task_kind = 'rework_review' AND t.state IN ('open', 'claimed', 'escalated')
    ) THEN
      INSERT INTO production.operator_task(
        owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
        task_kind, state
      ) VALUES (
        a.owner_id, a.project_key, pr.pool_id, a.printer_id, a.plate_id, a.attempt_id, j.work_order_id,
        'rework_review', 'open'
      );
    END IF;
  END IF;
  IF cmd.state IN ('send_admitted', 'acknowledged', 'uncertain') AND p_state <> 'uncertain' THEN
    IF cmd.action = 'start' THEN
      stored := CASE WHEN p_state = 'not_started' THEN 'rejected' ELSE 'confirmed' END;
    ELSIF (cmd.action = 'resume' AND p_state = 'running')
       OR (cmd.action = 'pause' AND p_state = 'paused')
       OR (cmd.action = 'cancel' AND p_state IN ('cancelled', 'failed', 'not_started')) THEN
      stored := 'confirmed';
    ELSE
      stored := NULL;
    END IF;
    IF stored IS NOT NULL THEN
      facts := ARRAY[CASE WHEN cmd.state = 'uncertain' THEN 'reconciliation_command_' ELSE 'command_' END ||
        CASE WHEN stored = 'confirmed' THEN 'effect_proven' ELSE 'no_effect_proven' END, 'exact_operation_identity'];
      PERFORM production.record_edge('command', cmd.command_id, cmd.state, stored, cmd.revision + 1, 'production_run_observe', facts, evidence);
      UPDATE production.command_intent SET state = stored, revision = revision + 1 WHERE command_id = cmd.command_id;
      UPDATE production.command_outbox SET lease_owner = NULL, lease_until = NULL WHERE command_id = cmd.command_id;
    END IF;
  END IF;
  IF p_state <> 'uncertain' THEN
    FOR ctrl_cmd IN
      SELECT * FROM production.command_intent
      WHERE attempt_id = p_attempt AND command_id <> cmd.command_id
        AND claim_id = claim.claim_id AND claim_generation = claim.generation
        AND state IN ('send_admitted', 'acknowledged', 'uncertain')
        AND ((action = 'resume' AND p_state = 'running')
          OR (action = 'pause' AND p_state = 'paused')
          OR (action = 'cancel' AND p_state IN ('cancelled', 'failed', 'not_started')))
      ORDER BY created_at, command_id FOR UPDATE
    LOOP
      facts := ARRAY[CASE WHEN ctrl_cmd.state = 'uncertain' THEN 'reconciliation_command_' ELSE 'command_' END ||
        'effect_proven', 'exact_operation_identity'];
      PERFORM production.record_edge('command', ctrl_cmd.command_id, ctrl_cmd.state, 'confirmed', ctrl_cmd.revision + 1, 'production_run_observe', facts, evidence);
      UPDATE production.command_intent SET state = 'confirmed', revision = revision + 1 WHERE command_id = ctrl_cmd.command_id;
      UPDATE production.command_outbox SET lease_owner = NULL, lease_until = NULL WHERE command_id = ctrl_cmd.command_id;
    END LOOP;
  END IF;
  UPDATE production.job SET revision = revision + 1 WHERE job_id = pl.job_id;
  INSERT INTO production.private_event(kind, owner_id, project_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('attempt.state_changed', a.owner_id, nullif(a.project_key, ''), a.printer_id, p_seen, 'run_observation', p_id::text,
      jsonb_build_object('attempt_id', p_attempt, 'state', p_state));
  RETURN jsonb_build_object('outcome', 'ok', 'state', p_state, 'revision', a.revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_observe_attempt(uuid, uuid, text, bigint, text, text, text, uuid, uuid, timestamptz, text, uuid, bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION api.production_reconcile_attempt(
  p_attempt uuid, p_revision bigint, p_target_state text, p_run_identity text,
  p_evidence text, p_command_id uuid, p_command_outcome text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  ci production.command_intent%ROWTYPE;
  facts text[];
  cmd_facts text[];
  now_at timestamptz;
BEGIN
  IF ctx.production_execution_actor('reconcile', NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_attempt IS NULL OR p_revision IS NULL
    OR p_target_state NOT IN ('running', 'paused', 'completed', 'failed', 'cancelled', 'not_started')
    OR p_evidence IS NULL OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 1000
    OR (p_command_id IS NOT NULL AND p_command_outcome NOT IN ('confirmed', 'rejected')) THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  IF p_target_state <> 'not_started' AND (p_run_identity IS NULL OR length(btrim(p_run_identity)) NOT BETWEEN 1 AND 160) THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;
  actor := ctx.production_execution_actor('reconcile', a.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  PERFORM production.lock_manual_guards('{}'::uuid[], ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, p_command_id);
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  IF a.revision IS DISTINCT FROM p_revision OR production.attempt_phase(a.state, a.no_start_proven) <> 'uncertain' THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF p_target_state <> 'not_started' AND a.run_identity IS NOT NULL AND a.run_identity IS DISTINCT FROM p_run_identity THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF p_target_state = 'not_started' AND (a.run_identity IS NOT NULL OR a.previous_known_state IN ('running', 'paused')) THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF p_command_id IS NOT NULL THEN
    SELECT * INTO ci FROM production.command_intent WHERE command_id = p_command_id AND attempt_id = p_attempt;
    IF NOT FOUND OR ci.state <> 'uncertain' THEN RETURN '{"outcome":"conflict"}'; END IF;
  END IF;

  facts := CASE p_target_state
    WHEN 'running' THEN ARRAY['reconciliation_running_evidence', 'exact_run_identity']
    WHEN 'paused' THEN ARRAY['reconciliation_paused_evidence', 'exact_run_identity']
    WHEN 'completed' THEN ARRAY['reconciliation_completed_evidence', 'terminal_identity_proven']
    WHEN 'failed' THEN ARRAY['reconciliation_failed_evidence', 'terminal_identity_proven']
    WHEN 'cancelled' THEN ARRAY['reconciliation_cancelled_evidence', 'terminal_identity_proven']
    WHEN 'not_started' THEN ARRAY['reconciliation_no_start_effect_proven']
  END;
  now_at := clock_timestamp();
  PERFORM production.dispatch_fact(
    'attempt', p_attempt, 'uncertain', p_target_state, a.revision + 1, actor, facts,
    jsonb_build_object('evidence', p_evidence, 'run_identity', p_run_identity)
  );
  UPDATE production.attempt
    SET state = CASE WHEN p_target_state = 'not_started' THEN 'cancelled' ELSE p_target_state END,
        no_start_proven = (p_target_state = 'not_started'),
        run_identity = coalesce(run_identity, nullif(btrim(p_run_identity), '')),
        previous_known_state = 'uncertain',
        revision = revision + 1
    WHERE attempt_id = p_attempt;

  IF p_target_state IN ('completed', 'failed', 'cancelled', 'not_started') THEN
    UPDATE production.execution_claim SET state = 'released' WHERE attempt_id = p_attempt AND state <> 'released';
    IF pl.state = 'executing' THEN
      IF p_target_state = 'completed' THEN
        PERFORM production.dispatch_fact(
          'plate', pl.plate_id, 'executing', 'quality_review', pl.revision + 1, actor,
          ARRAY['attempt_completed_evidence', 'qa_inspection_pending'],
          jsonb_build_object('attempt_id', p_attempt, 'evidence', p_evidence)
        );
        UPDATE production.plate SET state = 'quality_review', revision = revision + 1 WHERE plate_id = pl.plate_id;
      ELSE
        PERFORM production.dispatch_fact(
          'plate', pl.plate_id, 'executing', 'rework_required', pl.revision + 1, actor,
          ARRAY['attempt_failed_cancelled_or_not_started_evidence', 'demand_still_open'],
          jsonb_build_object('attempt_id', p_attempt, 'evidence', p_evidence)
        );
        UPDATE production.plate SET state = 'rework_required', revision = revision + 1 WHERE plate_id = pl.plate_id;
      END IF;
    END IF;
    SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
    SELECT * INTO j FROM production.job WHERE job_id = pl.job_id;
    UPDATE production.operator_task
      SET state = 'invalidated',
          invalidated_at = now_at,
          invalidation_reason = 'terminal_attempt',
          revision = revision + 1
      WHERE printer_id = a.printer_id
        AND task_kind IN ('bed_clearance', 'material_load')
        AND invalidated_at IS NULL
        AND state IN ('open', 'claimed', 'escalated', 'completed');
    INSERT INTO production.operator_task(
      owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
      task_kind, state, printer_generation, idle_epoch, config_revision
    ) VALUES (
      a.owner_id, a.project_key, pr.pool_id, a.printer_id, a.plate_id, a.attempt_id, j.work_order_id,
      'bed_clearance', 'open', pg.generation, pg.idle_epoch, a.configuration_revision
    ) ON CONFLICT DO NOTHING;
    IF p_target_state = 'completed' THEN
      INSERT INTO production.operator_task(
        owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
        task_kind, state
      ) VALUES (
        a.owner_id, a.project_key, pr.pool_id, a.printer_id, a.plate_id, a.attempt_id, j.work_order_id,
        'qa_inspection', 'open'
      ) ON CONFLICT DO NOTHING;
    ELSIF NOT EXISTS (
      SELECT 1 FROM production.operator_task t
      WHERE t.attempt_id = a.attempt_id AND t.task_kind = 'rework_review' AND t.state IN ('open', 'claimed', 'escalated')
    ) THEN
      INSERT INTO production.operator_task(
        owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
        task_kind, state
      ) VALUES (
        a.owner_id, a.project_key, pr.pool_id, a.printer_id, a.plate_id, a.attempt_id, j.work_order_id,
        'rework_review', 'open'
      );
    END IF;
  ELSE
    UPDATE production.execution_claim SET state = 'active' WHERE attempt_id = p_attempt AND state = 'uncertain';
  END IF;

  IF p_command_id IS NOT NULL THEN
    cmd_facts := CASE p_command_outcome
      WHEN 'confirmed' THEN ARRAY['reconciliation_command_effect_proven', 'exact_operation_identity']
      ELSE ARRAY['reconciliation_command_no_effect_proven', 'exact_operation_identity']
    END;
    PERFORM production.dispatch_fact(
      'command', p_command_id, 'uncertain', p_command_outcome, ci.revision + 1, actor, cmd_facts,
      jsonb_build_object('evidence', p_evidence)
    );
    UPDATE production.command_intent SET state = p_command_outcome, revision = revision + 1 WHERE command_id = p_command_id;
    UPDATE production.command_outbox
      SET result_detail = jsonb_build_object('reconciled_by', actor, 'evidence', p_evidence)
      WHERE command_id = p_command_id;
    INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
      VALUES ('command.reconciled', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
        'manual_reconcile', p_command_id::text || '/reconciled',
        jsonb_build_object('command_id', p_command_id, 'attempt_id', p_attempt, 'outcome', p_command_outcome, 'actor_id', actor));
  END IF;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('attempt.state_changed', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_reconcile', p_attempt::text || '/' || (a.revision + 1)::text,
      jsonb_build_object('attempt_id', p_attempt, 'state', p_target_state, 'actor_id', actor, 'evidence', p_evidence));

  RETURN jsonb_build_object('outcome', 'ok', 'attempt_id', p_attempt, 'state', p_target_state, 'revision', a.revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_attempt(uuid, bigint, text, text, text, uuid, text) FROM PUBLIC;

-- ---------------------------------------------------------------------------
-- 6. Stage 5 api.* functions
-- ---------------------------------------------------------------------------

CREATE FUNCTION api.production_exclusion_qualify(
  p_printer text,
  p_qualification_id uuid,
  p_mode text,
  p_resident_queue_verified boolean,
  p_startup_macro_verified boolean,
  p_delayed_action_verified boolean,
  p_alternate_paths jsonb,
  p_residual_limits text,
  p_evidence_digest text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  pr production.printer_profile%ROWTYPE;
  pq production.profile_qualification%ROWTYPE;
  actor text;
  excl_id uuid;
  now_at timestamptz := clock_timestamp();
BEGIN
  IF p_printer IS NULL OR p_qualification_id IS NULL
    OR p_mode NOT IN ('conditional_device_guard', 'external_exclusion', 'unqualified')
    OR p_alternate_paths IS NULL OR jsonb_typeof(p_alternate_paths) <> 'object'
    OR p_residual_limits IS NULL OR length(btrim(p_residual_limits)) NOT BETWEEN 1 AND 2000
    OR p_evidence_digest IS NULL OR p_evidence_digest !~ '^[0-9a-f]{64}$' THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  IF ctx.production_automation_actor('qualify', NULL, NULL, NULL, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}';
  END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_printer FOR SHARE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  actor := ctx.production_automation_actor('qualify', pr.owner_id, pr.project_id, pr.pool_id, pr.printer_id);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  SELECT * INTO pq FROM production.profile_qualification
    WHERE qualification_id = p_qualification_id AND printer_id = p_printer;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;

  UPDATE production.external_exclusion_qualification
    SET invalidated_at = now_at,
        invalidation_reason = 'superseded'
    WHERE printer_id = p_printer AND invalidated_at IS NULL;

  INSERT INTO production.external_exclusion_qualification(
    printer_id, qualification_id, mode, resident_queue_verified, startup_macro_verified,
    delayed_action_verified, alternate_paths_inventory, residual_limits, evidence_digest, reviewer_id, reviewed_at
  ) VALUES (
    p_printer, p_qualification_id, p_mode, coalesce(p_resident_queue_verified, false),
    coalesce(p_startup_macro_verified, false), coalesce(p_delayed_action_verified, false),
    p_alternate_paths, p_residual_limits, p_evidence_digest, actor, now_at
  ) RETURNING exclusion_id INTO excl_id;

  RETURN jsonb_build_object('outcome', 'ok', 'exclusion_id', excl_id, 'printer_id', p_printer, 'mode', p_mode);
END $$;
REVOKE ALL ON FUNCTION api.production_exclusion_qualify(text, uuid, text, boolean, boolean, boolean, jsonb, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_automation_arm(
  p_scope_kind text,
  p_scope_id text,
  p_actions text[],
  p_window_start timestamptz,
  p_window_end timestamptz,
  p_policy_rev bigint,
  p_qualification_id uuid,
  p_exclusion_id uuid,
  p_job_class text DEFAULT 'standard'
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pr production.printer_profile%ROWTYPE;
  pq production.profile_qualification%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  existing_latch production.automation_latch%ROWTYPE;
  v_owner text;
  v_project text := '';
  v_pool text;
  v_printer text;
  new_gen bigint;
  v_grant_id uuid;
  now_at timestamptz := clock_timestamp();
BEGIN
  IF p_scope_kind NOT IN ('site', 'pool', 'printer')
    OR p_scope_id IS NULL OR length(btrim(p_scope_id)) NOT BETWEEN 1 AND 160
    OR p_actions IS NULL OR NOT (p_actions <@ ARRAY['stage', 'start']) OR cardinality(p_actions) < 1
    OR p_window_start IS NULL OR p_window_end IS NULL OR p_window_end <= p_window_start
    OR p_policy_rev IS NULL OR p_policy_rev <= 0
    OR p_job_class IS NULL OR length(btrim(p_job_class)) NOT BETWEEN 1 AND 64 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  actor := ctx.production_automation_actor('arm', NULL, NULL, NULL, NULL);
  IF actor IS NULL THEN
    RETURN '{"outcome":"denied"}';
  END IF;

  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold AND admission_open FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;

  IF p_scope_kind = 'printer' THEN
    SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_scope_id FOR SHARE;
    IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
    v_owner := pr.owner_id;
    v_project := coalesce(pr.project_id, '');
    v_pool := pr.pool_id;
    v_printer := pr.printer_id;
  ELSIF p_scope_kind = 'pool' THEN
    SELECT p.owner_id, coalesce(p.project_id, ''), p.pool_id
      INTO v_owner, v_project, v_pool
      FROM production.printer_profile p WHERE p.pool_id = p_scope_id LIMIT 1;
    IF NOT FOUND THEN
      v_owner := actor;
      v_pool := p_scope_id;
    END IF;
  ELSE
    v_owner := p_scope_id;
  END IF;

  actor := ctx.production_automation_actor('arm', v_owner, v_project, v_pool, v_printer);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;

  IF p_qualification_id IS NOT NULL THEN
    SELECT * INTO pq FROM production.profile_qualification WHERE qualification_id = p_qualification_id;
    IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
    IF v_printer IS NOT NULL AND pq.printer_id IS DISTINCT FROM v_printer THEN RETURN '{"outcome":"conflict"}'; END IF;
  ELSIF v_printer IS NOT NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  IF 'start' = ANY(p_actions) THEN
    IF p_exclusion_id IS NULL THEN RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}'; END IF;
    SELECT * INTO eq FROM production.external_exclusion_qualification WHERE exclusion_id = p_exclusion_id;
    IF NOT FOUND OR eq.invalidated_at IS NOT NULL
      OR eq.mode NOT IN ('conditional_device_guard', 'external_exclusion')
      OR (eq.mode = 'external_exclusion'
          AND NOT (eq.resident_queue_verified AND eq.startup_macro_verified AND eq.delayed_action_verified)) THEN
      RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
    END IF;
    IF v_printer IS NOT NULL AND eq.printer_id IS DISTINCT FROM v_printer THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
  END IF;

  SELECT * INTO existing_latch FROM production.automation_latch
    WHERE scope_kind = p_scope_kind AND scope_id = p_scope_id FOR UPDATE;
  IF FOUND THEN
    new_gen := existing_latch.latch_generation + 1;
    IF existing_latch.active_grant_id IS NOT NULL THEN
      UPDATE production.automation_grant
        SET revoked_at = now_at, revoked_by = actor, revoke_reason = 'superseded_by_rearm'
        WHERE grant_id = existing_latch.active_grant_id AND revoked_at IS NULL;
    END IF;
  ELSE
    new_gen := 1;
  END IF;

  INSERT INTO production.automation_grant(
    owner_id, project_key, scope_kind, scope_id, pool_id, printer_id,
    allowed_actions, job_class, armed_by, arm_generation, policy_revision,
    qualification_id, exclusion_qualification_id, window_start, window_end, armed_at
  ) VALUES (
    v_owner, v_project, p_scope_kind, p_scope_id, v_pool, v_printer,
    p_actions, p_job_class, actor, new_gen, p_policy_rev,
    p_qualification_id, p_exclusion_id, p_window_start, p_window_end, now_at
  ) RETURNING grant_id INTO v_grant_id;

  INSERT INTO production.automation_latch(
    scope_kind, scope_id, owner_id, project_key, pool_id, armed, latch_generation, active_grant_id
  ) VALUES (
    p_scope_kind, p_scope_id, v_owner, v_project, v_pool, true, new_gen, v_grant_id
  )
  ON CONFLICT (scope_kind, scope_id) DO UPDATE SET
    owner_id = EXCLUDED.owner_id,
    project_key = EXCLUDED.project_key,
    pool_id = EXCLUDED.pool_id,
    armed = true,
    latch_generation = new_gen,
    active_grant_id = v_grant_id,
    disarmed_at = NULL,
    disarmed_by = NULL,
    disarm_reason = NULL;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('automation.armed', v_owner, nullif(v_project, ''), v_pool, v_printer, now_at,
      'automation_latch', v_grant_id::text || '/armed',
      jsonb_build_object('grant_id', v_grant_id, 'scope_kind', p_scope_kind, 'scope_id', p_scope_id,
        'latch_generation', new_gen, 'actions', p_actions, 'armed_by', actor,
        'window_start', p_window_start, 'window_end', p_window_end));

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'grant_id', v_grant_id,
    'scope_kind', p_scope_kind,
    'scope_id', p_scope_id,
    'armed', true,
    'latch_generation', new_gen
  );
END $$;
REVOKE ALL ON FUNCTION api.production_automation_arm(text, text, text[], timestamptz, timestamptz, bigint, uuid, uuid, text) FROM PUBLIC;

CREATE FUNCTION api.production_automation_disarm(
  p_scope_kind text, p_scope_id text, p_reason text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  al production.automation_latch%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  cmd record;
  v_owner text;
  v_project text := '';
  v_pool text;
  v_printer text;
  new_gen bigint;
  cancelled_ids uuid[] := '{}'::uuid[];
  admitted_cmds jsonb := '[]'::jsonb;
  now_at timestamptz := clock_timestamp();
  res jsonb;
BEGIN
  IF p_scope_kind NOT IN ('site', 'pool', 'printer')
    OR p_scope_id IS NULL OR length(btrim(p_scope_id)) NOT BETWEEN 1 AND 160
    OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  IF ctx.production_automation_actor('disarm', NULL, NULL, NULL, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}';
  END IF;

  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;

  IF p_scope_kind <> 'site' THEN
    PERFORM ctx.production_set_operator_scope(true);
  END IF;
  BEGIN
    SELECT * INTO al FROM production.automation_latch
      WHERE scope_kind = p_scope_kind AND scope_id = p_scope_id FOR UPDATE;
    IF FOUND THEN
      v_owner := al.owner_id;
      v_project := al.project_key;
      v_pool := al.pool_id;
      IF p_scope_kind = 'printer' THEN v_printer := p_scope_id; END IF;
    ELSIF p_scope_kind = 'printer' THEN
      SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_scope_id;
      IF NOT FOUND THEN res := '{"outcome":"not_found"}'; END IF;
      v_owner := pr.owner_id;
      v_project := coalesce(pr.project_id, '');
      v_pool := pr.pool_id;
      v_printer := pr.printer_id;
    ELSIF p_scope_kind = 'pool' THEN
      SELECT p.owner_id, coalesce(p.project_id, ''), p.pool_id
        INTO v_owner, v_project, v_pool
        FROM production.printer_profile p WHERE p.pool_id = p_scope_id LIMIT 1;
      IF NOT FOUND THEN res := '{"outcome":"not_found"}'; END IF;
    ELSE
      v_owner := p_scope_id;
    END IF;

    IF res IS NULL AND p_scope_kind = 'site' AND NOT coalesce(ctx.production_visible(v_owner), false) THEN
      res := '{"outcome":"denied"}';
    END IF;

    IF res IS NULL THEN
      actor := ctx.production_automation_actor('disarm', v_owner, v_project, v_pool, v_printer);
      IF actor IS NULL THEN res := '{"outcome":"denied"}'; END IF;
    END IF;

    IF res IS NULL THEN
      IF al.scope_kind IS NOT NULL THEN
        new_gen := al.latch_generation + 1;
        IF al.active_grant_id IS NOT NULL THEN
          UPDATE production.automation_grant
            SET revoked_at = now_at, revoked_by = actor, revoke_reason = p_reason
            WHERE grant_id = al.active_grant_id AND revoked_at IS NULL;
        END IF;
        UPDATE production.automation_latch
          SET armed = false,
              active_grant_id = NULL,
              latch_generation = new_gen,
              disarmed_at = now_at,
              disarmed_by = actor,
              disarm_reason = p_reason
          WHERE scope_kind = p_scope_kind AND scope_id = p_scope_id;
      ELSE
        new_gen := 1;
        INSERT INTO production.automation_latch(
          scope_kind, scope_id, owner_id, project_key, pool_id,
          armed, latch_generation, active_grant_id, disarmed_at, disarmed_by, disarm_reason
        ) VALUES (
          p_scope_kind, p_scope_id, v_owner, v_project, v_pool,
          false, new_gen, NULL, now_at, actor, p_reason
        );
      END IF;

      -- Cancel unadmitted automated commands in scope; leave send_admitted/acknowledged/uncertain intact.
      FOR cmd IN
        SELECT ci.*, co.send_admitted_at, co.acknowledged_at, a.printer_id AS cmd_printer_id, pr0.pool_id AS cmd_pool_id
        FROM production.command_intent ci
        JOIN production.command_outbox co ON co.command_id = ci.command_id
        JOIN production.attempt a ON a.attempt_id = ci.attempt_id
        JOIN production.printer_profile pr0 ON pr0.printer_id = a.printer_id
        WHERE ci.origin = 'automation'
          AND ci.state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
          AND ((p_scope_kind = 'site' AND ci.owner_id = p_scope_id)
            OR (p_scope_kind = 'pool' AND pr0.pool_id = p_scope_id)
            OR (p_scope_kind = 'printer' AND a.printer_id = p_scope_id))
        ORDER BY ci.command_id
        FOR UPDATE OF ci
      LOOP
        IF cmd.state IN ('pending', 'claimed') AND cmd.send_admitted_at IS NULL AND cmd.acknowledged_at IS NULL THEN
          PERFORM production.dispatch_fact(
            'command', cmd.command_id, cmd.state, 'cancelled', cmd.revision + 1, actor,
            ARRAY['intent_withdrawal_authorized', 'no_prior_send_admission'],
            jsonb_build_object('reason', p_reason, 'disarmed_by', actor, 'scope_kind', p_scope_kind, 'scope_id', p_scope_id)
          );
          UPDATE production.command_intent SET state = 'cancelled', revision = revision + 1 WHERE command_id = cmd.command_id;
          UPDATE production.command_outbox
            SET lease_owner = NULL, lease_until = NULL, result_detail = jsonb_build_object('reason', 'automation_disarmed')
            WHERE command_id = cmd.command_id;
          cancelled_ids := array_append(cancelled_ids, cmd.command_id);
        ELSE
          admitted_cmds := admitted_cmds || jsonb_build_array(jsonb_build_object(
            'command_id', cmd.command_id,
            'attempt_id', cmd.attempt_id,
            'printer_id', cmd.cmd_printer_id,
            'action', cmd.action,
            'state', cmd.state,
            'send_admitted_at', cmd.send_admitted_at,
            'acknowledged_at', cmd.acknowledged_at
          ));
        END IF;
      END LOOP;

      INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
        VALUES ('automation.disarmed', v_owner, nullif(v_project, ''), v_pool, v_printer, now_at,
          'automation_latch', p_scope_kind || ':' || p_scope_id || ':' || new_gen::text || '/disarmed',
          jsonb_build_object('scope_kind', p_scope_kind, 'scope_id', p_scope_id, 'latch_generation', new_gen,
            'disarmed_by', actor, 'reason', p_reason, 'cancelled_commands', cancelled_ids, 'admitted_commands', admitted_cmds));

      res := jsonb_build_object(
        'outcome', 'ok',
        'scope_kind', p_scope_kind,
        'scope_id', p_scope_id,
        'armed', false,
        'latch_generation', new_gen,
        'cancelled_commands', cancelled_ids,
        'admitted_commands', admitted_cmds
      );
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM ctx.production_set_operator_scope(false);
    RAISE;
  END;
  PERFORM ctx.production_set_operator_scope(false);
  RETURN res;
END $$;
REVOKE ALL ON FUNCTION api.production_automation_disarm(text, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_enqueue_automated_command(
  p_attempt uuid,
  p_action text,
  p_attempt_revision bigint,
  p_operation uuid,
  p_epoch uuid,
  p_readiness uuid,
  p_circuit uuid,
  p_circuit_revision bigint,
  p_config_revision bigint,
  p_grant_id uuid,
  p_latch_generation bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  existing_cmd production.command_intent%ROWTYPE;
  ag production.automation_grant%ROWTYPE;
  al production.automation_latch%ROWTYPE;
  eq production.external_exclusion_qualification%ROWTYPE;
  cmd_id uuid;
  evt_id uuid;
  now_at timestamptz;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_automation' THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_action NOT IN ('stage', 'start') THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF p_attempt IS NULL OR p_attempt_revision IS NULL OR p_operation IS NULL OR p_epoch IS NULL
    OR p_grant_id IS NULL OR p_latch_generation IS NULL THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  PERFORM 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch AND admission_open
    FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"held","reason_code":"recovery_hold"}'; END IF;

  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;

  SELECT * INTO existing_cmd FROM production.command_intent WHERE operation_key = p_operation;
  IF FOUND THEN
    IF existing_cmd.attempt_id = p_attempt AND existing_cmd.action = p_action THEN
      RETURN jsonb_build_object('outcome', 'existing', 'command_id', existing_cmd.command_id,
        'state', existing_cmd.state, 'revision', existing_cmd.revision);
    END IF;
    RETURN '{"outcome":"conflict"}';
  END IF;

  PERFORM 1 FROM production.automation_latch
    WHERE (scope_kind = 'site' AND scope_id = a.owner_id)
       OR (scope_kind = 'pool' AND pr.pool_id IS NOT NULL AND scope_id = pr.pool_id)
       OR (scope_kind = 'printer' AND scope_id = a.printer_id)
    ORDER BY scope_kind, scope_id
    FOR SHARE;

  PERFORM production.lock_manual_guards(
    CASE WHEN p_circuit IS NOT NULL THEN ARRAY[p_circuit] ELSE '{}'::uuid[] END,
    ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, NULL
  );

  now_at := clock_timestamp();
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  IF a.revision IS DISTINCT FROM p_attempt_revision THEN RETURN '{"outcome":"conflict"}'; END IF;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;

  SELECT * INTO ag FROM production.automation_grant WHERE grant_id = p_grant_id;
  IF NOT FOUND OR ag.revoked_at IS NOT NULL
    OR now_at < ag.window_start OR now_at > ag.window_end
    OR NOT (p_action = ANY(ag.allowed_actions)) THEN
    RETURN '{"outcome":"held","reason_code":"automation_disarmed"}';
  END IF;

  IF NOT (
    (ag.scope_kind = 'site' AND ag.scope_id = a.owner_id)
    OR (ag.scope_kind = 'pool' AND pr.pool_id IS NOT NULL AND ag.scope_id = pr.pool_id)
    OR (ag.scope_kind = 'printer' AND ag.scope_id = a.printer_id)
  ) THEN
    RETURN '{"outcome":"denied"}';
  END IF;

  SELECT * INTO al FROM production.automation_latch
    WHERE scope_kind = ag.scope_kind AND scope_id = ag.scope_id;
  IF NOT FOUND OR NOT al.armed
    OR al.active_grant_id IS DISTINCT FROM ag.grant_id
    OR al.latch_generation IS DISTINCT FROM p_latch_generation THEN
    RETURN '{"outcome":"held","reason_code":"automation_disarmed"}';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM identity.app_user u
    JOIN policy.function f ON f.canonical_key = 'production.automation.arm'
    JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u.role_id
    WHERE u.id = ag.armed_by AND u.active AND g.level >= 2
  ) THEN
    RETURN '{"outcome":"held","reason_code":"automation_disarmed"}';
  END IF;

  SELECT * INTO claim FROM production.execution_claim
    WHERE attempt_id = p_attempt AND state = 'active' AND lease_until > now_at;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF EXISTS (
    SELECT 1 FROM production.command_intent
    WHERE attempt_id = p_attempt AND state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
  ) THEN RETURN '{"outcome":"conflict"}'; END IF;

  IF production.artifact_blob_held(a.artifact_id) THEN
    RETURN '{"outcome":"held","reason_code":"missing_blob"}';
  END IF;
  IF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}';
  END IF;
  IF coalesce(pg.maintenance_locked, false) THEN
    RETURN '{"outcome":"held","reason_code":"maintenance_locked"}';
  END IF;
  IF pr.configuration_floor > a.configuration_revision OR a.configuration_digest IS DISTINCT FROM pr.config_digest
    OR (p_config_revision IS NOT NULL AND a.configuration_revision IS DISTINCT FROM p_config_revision) THEN
    RETURN '{"outcome":"held","reason_code":"configuration_drift"}';
  END IF;

  IF p_action = 'stage' THEN
    IF a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned' THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
  ELSE
    IF ag.scope_kind = 'printer' THEN
      IF ag.exclusion_qualification_id IS NULL THEN
        RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
      END IF;
      SELECT * INTO eq FROM production.external_exclusion_qualification
        WHERE exclusion_id = ag.exclusion_qualification_id;
      IF NOT FOUND OR eq.printer_id IS DISTINCT FROM a.printer_id
        OR eq.invalidated_at IS NOT NULL
        OR eq.mode NOT IN ('conditional_device_guard', 'external_exclusion')
        OR (eq.mode = 'external_exclusion'
            AND NOT (eq.resident_queue_verified AND eq.startup_macro_verified AND eq.delayed_action_verified)) THEN
        RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
      END IF;
    ELSE
      SELECT * INTO eq FROM production.external_exclusion_qualification
        WHERE printer_id = a.printer_id
          AND invalidated_at IS NULL
          AND mode IN ('conditional_device_guard', 'external_exclusion')
          AND (mode <> 'external_exclusion'
               OR (resident_queue_verified AND startup_macro_verified AND delayed_action_verified))
        ORDER BY reviewed_at DESC, exclusion_id DESC
        LIMIT 1;
      IF NOT FOUND THEN
        RETURN '{"outcome":"held","reason_code":"external_exclusion_unqualified"}';
      END IF;
    END IF;
    IF a.state <> 'staged' OR pl.state <> 'assigned' OR p_readiness IS NULL THEN
      RETURN '{"outcome":"conflict"}';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.readiness r
      WHERE r.readiness_id = p_readiness AND r.plate_id = a.plate_id AND r.printer_id = a.printer_id
        AND r.invalidated_at IS NULL AND r.consumed_at IS NULL AND r.expires_at > now_at AND r.checklist IS NOT NULL
    ) THEN RETURN '{"outcome":"conflict"}'; END IF;
    IF pg.printer_id IS NULL OR NOT EXISTS (
      SELECT 1 FROM production.operator_task t
      WHERE t.printer_id = a.printer_id
        AND t.task_kind = 'bed_clearance'
        AND t.state = 'completed'
        AND t.invalidated_at IS NULL
        AND t.printer_generation = pg.generation
        AND t.idle_epoch = pg.idle_epoch
        AND t.config_revision = a.configuration_revision
    ) THEN RETURN '{"outcome":"held","reason_code":"bed_clearance_required"}'; END IF;
    IF p_circuit IS NOT NULL AND NOT production.static_circuit(a.printer_id, p_circuit, p_circuit_revision) THEN
      RETURN '{"outcome":"held","reason_code":"circuit_invalid"}';
    END IF;
  END IF;

  cmd_id := gen_random_uuid();
  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.queued', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'manual_dispatch', cmd_id::text,
      jsonb_build_object('command_id', cmd_id, 'attempt_id', p_attempt, 'action', p_action,
        'actor_id', ag.armed_by, 'origin', 'automation', 'grant_id', p_grant_id, 'latch_generation', p_latch_generation));

  INSERT INTO production.command_intent(
    command_id, attempt_id, owner_id, project_key, actor_id, claim_id, claim_generation,
    operation_key, action, state, event_id, created_at,
    grant_id, latch_generation, origin, delegated_by
  ) VALUES (
    cmd_id, p_attempt, a.owner_id, a.project_key, ag.armed_by, claim.claim_id, claim.generation,
    p_operation, p_action, 'pending', evt_id, now_at,
    p_grant_id, p_latch_generation, 'automation', ag.armed_by
  );

  INSERT INTO production.command_outbox(
    command_id, delivery_epoch, lease_generation, readiness_id, observation_id, confirm_intervention,
    expected_circuit_id, expected_circuit_revision, expected_configuration_revision
  ) VALUES (
    cmd_id, p_epoch, 0, p_readiness, NULL, false,
    p_circuit, p_circuit_revision, p_config_revision
  );

  RETURN jsonb_build_object('outcome', 'ok', 'command_id', cmd_id, 'state', 'pending', 'revision', 1);
END $$;
REVOKE ALL ON FUNCTION api.production_enqueue_automated_command(uuid, text, bigint, uuid, uuid, uuid, uuid, bigint, bigint, uuid, bigint) FROM PUBLIC;

CREATE FUNCTION api.production_work_order_create(
  p_title text,
  p_customer_ref text,
  p_priority integer,
  p_aging_cap_bonus integer,
  p_due_at timestamptz,
  p_requested_quantity integer,
  p_routing_policy text,
  p_project text DEFAULT ''
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  wo_id uuid;
  v_project text := coalesce(p_project, '');
BEGIN
  actor := ctx.production_job_actor('production.jobs.manage', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF NOT ctx.production_scope_match(actor, nullif(v_project, ''), NULL) THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_title IS NULL OR length(btrim(p_title)) NOT BETWEEN 1 AND 200
    OR (p_customer_ref IS NOT NULL AND length(btrim(p_customer_ref)) > 160)
    OR p_priority IS NULL OR p_priority NOT BETWEEN 0 AND 100
    OR p_aging_cap_bonus IS NULL OR p_aging_cap_bonus NOT BETWEEN 0 AND 100
    OR p_requested_quantity IS NULL OR p_requested_quantity <= 0
    OR p_routing_policy NOT IN ('manual', 'recommend', 'auto_assign', 'auto_start_eligible') THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  INSERT INTO production.work_order(
    owner_id, project_key, title, customer_ref, priority, aging_cap_bonus,
    due_at, requested_quantity, routing_policy
  ) VALUES (
    actor, v_project, btrim(p_title), nullif(btrim(p_customer_ref), ''), p_priority, p_aging_cap_bonus,
    p_due_at, p_requested_quantity, p_routing_policy
  ) RETURNING work_order_id INTO wo_id;

  RETURN jsonb_build_object('outcome', 'ok', 'work_order_id', wo_id, 'revision', 1, 'state', 'open');
END $$;
REVOKE ALL ON FUNCTION api.production_work_order_create(text, text, integer, integer, timestamptz, integer, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_work_order_update(
  p_work_order uuid,
  p_revision bigint,
  p_title text,
  p_priority integer,
  p_due_at timestamptz,
  p_requested_quantity integer,
  p_routing_policy text,
  p_state text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  wo production.work_order%ROWTYPE;
  actor text;
BEGIN
  IF ctx.production_job_actor('production.jobs.manage', NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_work_order IS NULL OR p_revision IS NULL THEN RETURN '{"outcome":"invalid"}'; END IF;
  SELECT * INTO wo FROM production.work_order WHERE work_order_id = p_work_order FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  actor := ctx.production_job_actor('production.jobs.manage', wo.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(wo.owner_id, nullif(wo.project_key, ''), NULL) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  IF wo.revision IS DISTINCT FROM p_revision THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF (p_title IS NOT NULL AND length(btrim(p_title)) NOT BETWEEN 1 AND 200)
    OR (p_priority IS NOT NULL AND p_priority NOT BETWEEN 0 AND 100)
    OR (p_requested_quantity IS NOT NULL AND p_requested_quantity <= 0)
    OR (p_routing_policy IS NOT NULL AND p_routing_policy NOT IN ('manual', 'recommend', 'auto_assign', 'auto_start_eligible'))
    OR (p_state IS NOT NULL AND p_state NOT IN ('open', 'held', 'fulfilled', 'cancelled')) THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  UPDATE production.work_order
    SET title = coalesce(nullif(btrim(p_title), ''), title),
        priority = coalesce(p_priority, priority),
        due_at = coalesce(p_due_at, due_at),
        requested_quantity = coalesce(p_requested_quantity, requested_quantity),
        routing_policy = coalesce(p_routing_policy, routing_policy),
        state = coalesce(p_state, state),
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE work_order_id = p_work_order;

  RETURN jsonb_build_object('outcome', 'ok', 'work_order_id', p_work_order, 'revision', wo.revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_work_order_update(uuid, bigint, text, integer, timestamptz, integer, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_plate_rework(
  p_plate uuid, p_revision bigint, p_reason text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  actor text;
  valid boolean;
  target text;
  facts text[];
  evidence jsonb;
BEGIN
  IF ctx.production_job_actor('production.jobs.manage', NULL) IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_plate IS NULL OR p_revision IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 1000 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
  SELECT * INTO pl FROM production.plate WHERE plate_id = p_plate FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  actor := ctx.production_job_actor('production.jobs.manage', pl.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(pl.owner_id, nullif(pl.project_key, ''), NULL) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  SELECT * INTO j FROM production.job WHERE job_id = pl.job_id FOR UPDATE;
  IF pl.revision IS DISTINCT FROM p_revision OR pl.state <> 'rework_required'
    OR j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    RETURN '{"outcome":"conflict"}';
  END IF;
  IF EXISTS (
    SELECT 1 FROM production.attempt a
    WHERE a.plate_id = p_plate AND a.state NOT IN ('completed', 'failed', 'cancelled')
  ) OR NOT EXISTS (
    SELECT 1 FROM production.attempt a
    WHERE a.plate_id = p_plate AND a.state IN ('completed', 'failed', 'cancelled')
  ) OR NOT production.job_effects_settled(j.job_id) THEN
    RETURN '{"outcome":"conflict"}';
  END IF;

  evidence := jsonb_build_object('plate_id', p_plate, 'reason', p_reason, 'action', 'rework');
  INSERT INTO production.job_review(job_id, action, actor, reason, digest, revision, evidence, expires_at)
    VALUES (j.job_id, 'validate', actor, p_reason, j.request_digest, j.revision + 1, evidence, NULL);
  PERFORM production.move_plate(
    p_plate, 'validating', actor,
    ARRAY['rework_authorized', 'prior_attempt_terminal', 'commitments_resolved', 'no_recovery_hold'],
    evidence
  );
  valid := production.job_preflight(j.job_id);
  target := CASE WHEN valid THEN 'awaiting_approval' ELSE 'held' END;
  facts := CASE WHEN valid THEN ARRAY['preflight_valid', 'approval_required'] ELSE ARRAY['preflight_blocker_recorded'] END;
  PERFORM production.move_plate(p_plate, target, actor, facts, evidence);
  UPDATE production.job SET revision = revision + 1 WHERE job_id = j.job_id;

  RETURN jsonb_build_object('outcome', 'ok', 'plate_id', p_plate, 'state', target, 'revision', pl.revision + 2);
END $$;
REVOKE ALL ON FUNCTION api.production_plate_rework(uuid, bigint, text) FROM PUBLIC;

CREATE FUNCTION api.production_inspect_attempt_v2(
  p_attempt uuid,
  p_revision bigint,
  p_accepted integer,
  p_rejected integer,
  p_uninspected integer,
  p_reason text,
  p_correction uuid,
  p_material_lot text,
  p_qualification_id uuid,
  p_defect_codes text[],
  p_checklist jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  a production.attempt%ROWTYPE;
  p production.plate%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  actor text;
  inspection uuid;
  target text;
  v_uninspected integer := coalesce(p_uninspected, 0);
BEGIN
  IF ctx.production_job_actor('production.quality.record', NULL) IS NULL THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome', 'not_found'); END IF;
  actor := ctx.production_job_actor('production.quality.record', a.owner_id);
  IF actor IS NULL THEN RETURN jsonb_build_object('outcome', 'not_found'); END IF;
  SELECT * INTO p FROM production.plate WHERE plate_id = a.plate_id FOR UPDATE;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id;
  IF NOT ctx.production_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id) THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;
  IF a.state <> 'completed' OR p_revision IS DISTINCT FROM p.revision
    OR (p_correction IS NULL AND p.state <> 'quality_review')
    OR (p_correction IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.run_inspection prev
      WHERE prev.inspection_id = p_correction AND prev.plate_id = p.plate_id AND prev.attempt_id = p_attempt
        AND NOT EXISTS (SELECT 1 FROM production.run_inspection newer WHERE newer.correction_of = prev.inspection_id)
    )) THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;
  IF p_accepted IS NULL OR p_rejected IS NULL OR p_accepted < 0 OR p_rejected < 0 OR v_uninspected < 0
    OR (p_accepted + p_rejected <= 0)
    OR p_accepted::bigint + p_rejected + v_uninspected > p.expected_quantity
    OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 1000 THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;

  INSERT INTO production.run_inspection(
    attempt_id, plate_id, revision, actor, accepted, rejected, uninspected,
    reason, correction_of, material_lot, qualification_id, defect_codes, checklist
  ) VALUES (
    p_attempt, p.plate_id, p.revision + 1, actor, p_accepted, p_rejected, v_uninspected,
    p_reason, p_correction, p_material_lot, p_qualification_id, coalesce(p_defect_codes, '{}'), p_checklist
  ) RETURNING inspection_id INTO inspection;

  target := CASE WHEN p_accepted = p.expected_quantity THEN 'accepted' ELSE 'rework_required' END;
  IF p_correction IS NULL THEN
    PERFORM production.move_plate(
      p.plate_id, target, actor,
      ARRAY['qa_record_committed',
        CASE WHEN target = 'accepted' THEN 'accepted_quantity_satisfies_plate' ELSE 'rejected_or_missing_quantity_requires_rework' END],
      to_jsonb(inspection)
    );
  ELSE
    UPDATE production.plate SET revision = revision + 1 WHERE plate_id = p.plate_id;
    target := p.state;
  END IF;
  UPDATE production.job SET revision = revision + 1 WHERE job_id = p.job_id;

  IF p_accepted < p.expected_quantity AND NOT EXISTS (
    SELECT 1 FROM production.operator_task t
    WHERE t.plate_id = p.plate_id AND t.task_kind = 'rework_review' AND t.state IN ('open', 'claimed', 'escalated')
  ) THEN
    INSERT INTO production.operator_task(
      owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, task_kind, state, evidence
    ) VALUES (
      a.owner_id, a.project_key, pr.pool_id, a.printer_id, p.plate_id, p_attempt, 'rework_review', 'open',
      jsonb_build_object('inspection_id', inspection, 'accepted', p_accepted, 'rejected', p_rejected, 'uninspected', v_uninspected)
    );
  END IF;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('quality.recorded', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, clock_timestamp(),
      'manual_inspection', inspection::text,
      jsonb_build_object('attempt_id', p_attempt, 'plate_id', p.plate_id, 'accepted', p_accepted,
        'rejected', p_rejected, 'uninspected', v_uninspected, 'material_lot', p_material_lot,
        'qualification_id', p_qualification_id, 'defect_codes', coalesce(p_defect_codes, '{}')));

  RETURN jsonb_build_object('outcome', 'ok', 'inspection_id', inspection, 'state', target,
    'revision', p.revision + 1, 'correction_of', p_correction);
END $$;
REVOKE ALL ON FUNCTION api.production_inspect_attempt_v2(uuid, bigint, integer, integer, integer, text, uuid, text, uuid, text[], jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_operator_task_create(
  p_task_kind text,
  p_printer text,
  p_plate uuid,
  p_attempt uuid,
  p_work_order uuid,
  p_escalate_after timestamptz,
  p_evidence jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  v_owner text;
  v_project text := '';
  v_pool text;
  v_config_revision bigint;
  v_task_id uuid;
  res jsonb;
BEGIN
  actor := ctx.production_readiness_actor('production.fleet.ready', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_task_kind NOT IN ('bed_clearance', 'material_load', 'qa_inspection', 'rework_review', 'shift_handoff') THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM ctx.production_set_operator_scope(true);
  BEGIN
    IF p_printer IS NOT NULL THEN
      SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_printer;
      IF NOT FOUND THEN res := '{"outcome":"not_found"}'; END IF;
      IF res IS NULL THEN
        SELECT * INTO pg FROM production.printer_guard WHERE printer_id = p_printer;
        SELECT q.configuration_revision INTO v_config_revision
          FROM production.profile_qualification q
          WHERE q.printer_id = pr.printer_id
            AND q.profile_revision = pr.revision
            AND q.registration_generation = pr.registry_generation
            AND q.configuration_digest = pr.config_digest
            AND q.configuration_revision >= pr.configuration_floor
          ORDER BY q.configuration_revision DESC, q.reviewed_at DESC
          LIMIT 1;
        v_owner := pr.owner_id;
        v_project := coalesce(pr.project_id, '');
        v_pool := pr.pool_id;
      END IF;
    ELSE
      v_owner := actor;
    END IF;
    IF res IS NULL AND NOT ctx.production_operator_scope_match(v_owner, nullif(v_project, ''), v_pool) THEN
      res := '{"outcome":"denied"}';
    END IF;

    IF res IS NULL THEN
      INSERT INTO production.operator_task(
        owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
        task_kind, state, printer_generation, idle_epoch, config_revision, evidence, escalate_after
      ) VALUES (
        v_owner, v_project, v_pool, p_printer, p_plate, p_attempt, p_work_order,
        p_task_kind, 'open', pg.generation, pg.idle_epoch, v_config_revision, p_evidence, p_escalate_after
      ) RETURNING task_id INTO v_task_id;

      res := jsonb_build_object('outcome', 'ok', 'task_id', v_task_id, 'state', 'open', 'revision', 1);
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM ctx.production_set_operator_scope(false);
    RAISE;
  END;
  PERFORM ctx.production_set_operator_scope(false);
  RETURN res;
END $$;
REVOKE ALL ON FUNCTION api.production_operator_task_create(text, text, uuid, uuid, uuid, timestamptz, jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_operator_task_complete(
  p_task uuid, p_revision bigint, p_evidence jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  t production.operator_task%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  actor text;
  v_config_revision bigint;
  now_at timestamptz := clock_timestamp();
  res jsonb;
BEGIN
  actor := ctx.production_readiness_actor('production.fleet.ready', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_task IS NULL OR p_revision IS NULL THEN RETURN '{"outcome":"invalid"}'; END IF;
  PERFORM ctx.production_set_operator_scope(true);
  BEGIN
    SELECT * INTO t FROM production.operator_task WHERE task_id = p_task FOR UPDATE;
    IF NOT FOUND THEN res := '{"outcome":"not_found"}'; END IF;
    IF res IS NULL AND NOT ctx.production_operator_scope_match(t.owner_id, nullif(t.project_key, ''), t.pool_id) THEN
      res := '{"outcome":"not_found"}';
    END IF;
    IF res IS NULL AND (t.revision IS DISTINCT FROM p_revision OR t.state NOT IN ('open', 'claimed', 'escalated')) THEN
      res := '{"outcome":"conflict"}';
    END IF;

    IF res IS NULL THEN
      IF t.printer_id IS NOT NULL THEN
        SELECT * INTO pr FROM production.printer_profile WHERE printer_id = t.printer_id;
        SELECT * INTO pg FROM production.printer_guard WHERE printer_id = t.printer_id;
        IF coalesce(pg.maintenance_locked, false) THEN
          res := '{"outcome":"held","reason_code":"maintenance_locked"}';
        END IF;
        IF res IS NULL THEN
          SELECT q.configuration_revision INTO v_config_revision
            FROM production.profile_qualification q
            WHERE q.printer_id = pr.printer_id
              AND q.profile_revision = pr.revision
              AND q.registration_generation = pr.registry_generation
              AND q.configuration_digest = pr.config_digest
              AND q.configuration_revision >= pr.configuration_floor
            ORDER BY q.configuration_revision DESC, q.reviewed_at DESC
            LIMIT 1;
          IF t.task_kind = 'bed_clearance' AND (pg.printer_id IS NULL OR v_config_revision IS NULL) THEN
            res := '{"outcome":"conflict"}';
          END IF;
        END IF;
      ELSIF t.task_kind = 'bed_clearance' THEN
        res := '{"outcome":"conflict"}';
      END IF;
    END IF;

    IF res IS NULL THEN
      UPDATE production.operator_task
        SET state = 'completed',
            completed_by = actor,
            completed_at = now_at,
            evidence = coalesce(p_evidence, evidence),
            printer_generation = coalesce(pg.generation, printer_generation),
            idle_epoch = coalesce(pg.idle_epoch, idle_epoch),
            config_revision = coalesce(v_config_revision, config_revision),
            revision = revision + 1
        WHERE task_id = p_task;

      res := jsonb_build_object(
        'outcome', 'ok',
        'task_id', p_task,
        'state', 'completed',
        'revision', t.revision + 1,
        'printer_generation', coalesce(pg.generation, t.printer_generation),
        'idle_epoch', coalesce(pg.idle_epoch, t.idle_epoch),
        'config_revision', coalesce(v_config_revision, t.config_revision)
      );
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM ctx.production_set_operator_scope(false);
    RAISE;
  END;
  PERFORM ctx.production_set_operator_scope(false);
  RETURN res;
END $$;
REVOKE ALL ON FUNCTION api.production_operator_task_complete(uuid, bigint, jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_operator_task_escalate(
  p_task uuid, p_revision bigint, p_reason text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  t production.operator_task%ROWTYPE;
  actor text;
  now_at timestamptz := clock_timestamp();
BEGIN
  actor := ctx.production_readiness_actor('production.fleet.ready', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_task IS NULL OR p_revision IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  SELECT * INTO t FROM production.operator_task WHERE task_id = p_task FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF NOT ctx.production_operator_scope_match(t.owner_id, nullif(t.project_key, ''), t.pool_id) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  IF t.revision IS DISTINCT FROM p_revision OR t.state NOT IN ('open', 'claimed') THEN
    RETURN '{"outcome":"conflict"}';
  END IF;

  UPDATE production.operator_task
    SET state = 'escalated',
        escalated_at = now_at,
        evidence = coalesce(evidence, '{}'::jsonb) || jsonb_build_object('escalation_reason', p_reason, 'escalated_by', actor),
        revision = revision + 1
    WHERE task_id = p_task;

  RETURN jsonb_build_object('outcome', 'ok', 'task_id', p_task, 'state', 'escalated', 'revision', t.revision + 1);
END $$;
REVOKE ALL ON FUNCTION api.production_operator_task_escalate(uuid, bigint, text) FROM PUBLIC;

CREATE FUNCTION api.production_shift_handoff_create(
  p_pool text, p_notes text, p_project text DEFAULT ''
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  v_project text := coalesce(p_project, '');
  v_snapshot jsonb;
  v_handoff_id uuid;
BEGIN
  actor := ctx.production_readiness_actor('production.fleet.ready', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF NOT ctx.production_operator_scope_match(actor, nullif(v_project, ''), p_pool) THEN
    RETURN '{"outcome":"denied"}';
  END IF;
  IF p_notes IS NOT NULL AND length(p_notes) > 2000 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  PERFORM ctx.production_set_operator_scope(true);
  BEGIN
    v_snapshot := jsonb_build_object(
      'held_plates', coalesce((
        SELECT count(*)::integer FROM production.plate pl
        WHERE pl.state = 'held'
          AND ctx.production_operator_scope_match(pl.owner_id, nullif(pl.project_key, ''), p_pool)
          AND (v_project = '' OR pl.project_key = v_project)
      ), 0),
      'uncertain_attempts', coalesce((
        SELECT count(*)::integer FROM production.attempt a
        JOIN production.printer_profile pr ON pr.printer_id = a.printer_id
        WHERE a.state = 'uncertain'
          AND ctx.production_operator_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id)
          AND (v_project = '' OR a.project_key = v_project)
          AND (p_pool IS NULL OR pr.pool_id = p_pool)
      ), 0),
      'maintenance_locked_printers', coalesce((
        SELECT count(*)::integer FROM production.printer_guard pg
        JOIN production.printer_profile pr ON pr.printer_id = pg.printer_id
        WHERE pg.maintenance_locked
          AND ctx.production_operator_scope_match(pr.owner_id, nullif(pr.project_id, ''), pr.pool_id)
          AND (v_project = '' OR coalesce(pr.project_id, '') = v_project)
          AND (p_pool IS NULL OR pr.pool_id = p_pool)
      ), 0),
      'open_operator_tasks', coalesce((
        SELECT count(*)::integer FROM production.operator_task t
        WHERE t.state IN ('open', 'claimed', 'escalated')
          AND ctx.production_operator_scope_match(t.owner_id, nullif(t.project_key, ''), t.pool_id)
          AND (v_project = '' OR t.project_key = v_project)
          AND (p_pool IS NULL OR t.pool_id = p_pool)
      ), 0),
      'due_work_orders', coalesce((
        SELECT count(*)::integer FROM production.work_order wo
        WHERE wo.state = 'open' AND wo.due_at IS NOT NULL
          AND wo.due_at <= clock_timestamp() + interval '12 hours'
          AND ctx.production_operator_scope_match(wo.owner_id, nullif(wo.project_key, ''), p_pool)
          AND (v_project = '' OR wo.project_key = v_project)
      ), 0)
    );

    INSERT INTO production.shift_handoff(
      owner_id, project_key, pool_id, outgoing_actor, snapshot, notes
    ) VALUES (
      actor, v_project, p_pool, actor, v_snapshot, coalesce(p_notes, '')
    ) RETURNING handoff_id INTO v_handoff_id;
  EXCEPTION WHEN OTHERS THEN
    PERFORM ctx.production_set_operator_scope(false);
    RAISE;
  END;
  PERFORM ctx.production_set_operator_scope(false);

  RETURN jsonb_build_object('outcome', 'ok', 'handoff_id', v_handoff_id, 'snapshot', v_snapshot);
END $$;
REVOKE ALL ON FUNCTION api.production_shift_handoff_create(text, text, text) FROM PUBLIC;

CREATE FUNCTION api.production_shift_handoff_ack(p_handoff uuid)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  h production.shift_handoff%ROWTYPE;
  actor text;
  now_at timestamptz := clock_timestamp();
BEGIN
  actor := ctx.production_readiness_actor('production.fleet.ready', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_handoff IS NULL THEN RETURN '{"outcome":"invalid"}'; END IF;
  SELECT * INTO h FROM production.shift_handoff WHERE handoff_id = p_handoff FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"not_found"}'; END IF;
  IF NOT ctx.production_operator_scope_match(h.owner_id, nullif(h.project_key, ''), h.pool_id) THEN
    RETURN '{"outcome":"not_found"}';
  END IF;
  IF h.acknowledged_at IS NOT NULL THEN RETURN '{"outcome":"conflict"}'; END IF;

  UPDATE production.shift_handoff
    SET incoming_actor = actor, acknowledged_at = now_at
    WHERE handoff_id = p_handoff;

  RETURN jsonb_build_object('outcome', 'ok', 'handoff_id', p_handoff, 'incoming_actor', actor, 'acknowledged_at', now_at);
END $$;
REVOKE ALL ON FUNCTION api.production_shift_handoff_ack(uuid) FROM PUBLIC;

CREATE FUNCTION api.production_record_schedule_recompute_audit(
  p_actor text, p_scope text, p_reason text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  evt_id uuid;
  now_at timestamptz := clock_timestamp();
BEGIN
  IF NOT coalesce(ctx.task() = 'production_automation', false) THEN
    RETURN '{"outcome":"denied"}';
  END IF;
  IF p_actor IS NULL OR length(btrim(p_actor)) NOT BETWEEN 1 AND 160
    OR p_scope IS NULL OR length(btrim(p_scope)) NOT BETWEEN 1 AND 160
    OR p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}';
  END IF;

  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(
    event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload
  ) VALUES (
    evt_id, 'policy.changed', btrim(p_actor), NULL, NULL, NULL, now_at,
    'schedule_recompute', evt_id::text,
    jsonb_build_object('actor_id', btrim(p_actor), 'scope', btrim(p_scope), 'reason', btrim(p_reason))
  );

  RETURN jsonb_build_object('outcome', 'ok', 'event_id', evt_id);
END $$;
REVOKE ALL ON FUNCTION api.production_record_schedule_recompute_audit(text, text, text) FROM PUBLIC;
