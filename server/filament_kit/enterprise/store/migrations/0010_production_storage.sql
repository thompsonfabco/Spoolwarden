-- kind: expand
-- Print management starts fenced. Only owner migrations provision production objects.
-- Keep the released two-part grant keys stable for older readers and backups.
-- Only the owner provisions canonical production actions; no runtime catalogue grant.
ALTER TABLE policy.function ADD COLUMN canonical_key text UNIQUE
  CHECK (canonical_key IS NULL OR (
    section='production' AND canonical_key ~ '^production\.[a-z]+(_[a-z]+)*\.[a-z]+(_[a-z]+)*$'
    AND name='production.' || split_part(canonical_key,'.',2) || '__' || split_part(canonical_key,'.',3)
  ));

CREATE SCHEMA production AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA production FROM PUBLIC;

CREATE TABLE production.control (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  event_epoch uuid NOT NULL DEFAULT gen_random_uuid(),
  last_sequence bigint NOT NULL DEFAULT 0 CHECK (last_sequence >= 0),
  recovery_hold boolean NOT NULL DEFAULT false,
  admission_open boolean NOT NULL DEFAULT false
);
INSERT INTO production.control DEFAULT VALUES;

CREATE TABLE production.printer_profile (
  printer_id text PRIMARY KEY CHECK (length(printer_id) BETWEEN 1 AND 160),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_id text,
  pool_id text,
  registry_generation bigint NOT NULL CHECK (registry_generation >= 0),
  revision bigint NOT NULL CHECK (revision > 0),
  config_digest text CHECK (config_digest ~ '^[0-9a-f]{64}$'),
  UNIQUE (printer_id,owner_id)
);

CREATE TABLE production.endpoint_binding (
  endpoint_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  printer_id text NOT NULL,
  owner_id text NOT NULL,
  revision bigint NOT NULL CHECK (revision > 0),
  enabled boolean NOT NULL DEFAULT false,
  FOREIGN KEY (printer_id,owner_id) REFERENCES production.printer_profile(printer_id,owner_id)
);

CREATE TABLE production.work_guard (
  work_id uuid PRIMARY KEY,
  printer_id text NOT NULL REFERENCES production.printer_profile(printer_id),
  state text NOT NULL CHECK (state IN ('active','uncertain'))
);

-- Source receipts and ordered subscribers use distinct identities. The control row
-- serializes sequence assignment through commit, including concurrent writers.
CREATE TABLE production.private_event (
  event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_epoch uuid NOT NULL,
  stream_sequence bigint NOT NULL CHECK (stream_sequence > 0),
  kind text NOT NULL CHECK (kind IN ('job.admitted','job.held','job.cancelled','plate.state_changed','attempt.state_changed','command.queued','command.admitted','command.sent','command.acknowledged','command.uncertain','command.reconciled','reservation.changed','usage.linked','usage.disputed','quality.recorded','assignment.decided','policy.changed','automation.armed','automation.disarmed','admission.reconciliation_required','maintenance.changed','energy.revised','report.corrected')),
  owner_id text NOT NULL CHECK (length(owner_id) BETWEEN 1 AND 160),
  project_id text,
  pool_id text,
  printer_id text,
  occurred_at timestamptz NOT NULL,
  received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  source text NOT NULL CHECK (length(source) BETWEEN 1 AND 64),
  source_key text NOT NULL CHECK (length(source_key) BETWEEN 1 AND 256),
  payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object' AND octet_length(payload::text) <= 65536),
  UNIQUE (event_epoch,stream_sequence),
  UNIQUE (owner_id,source,source_key)
);
CREATE INDEX private_event_owner_cursor ON production.private_event(owner_id,event_epoch,stream_sequence);

CREATE TABLE production.private_outbox (
  event_id uuid PRIMARY KEY REFERENCES production.private_event(event_id),
  created_at timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz
);

CREATE FUNCTION production.sequence_event() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  UPDATE production.control SET last_sequence=last_sequence+1 WHERE singleton
    RETURNING event_epoch,last_sequence INTO STRICT NEW.event_epoch,NEW.stream_sequence;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.sequence_event() FROM PUBLIC;
CREATE TRIGGER production_event_sequence BEFORE INSERT ON production.private_event
  FOR EACH ROW EXECUTE FUNCTION production.sequence_event();

CREATE FUNCTION production.queue_event() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  INSERT INTO production.private_outbox(event_id) VALUES (NEW.event_id);
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.queue_event() FROM PUBLIC;
CREATE TRIGGER production_event_outbox AFTER INSERT ON production.private_event
  FOR EACH ROW EXECUTE FUNCTION production.queue_event();

-- The public projection has no free-form subject or payload. Its UUID is separate
-- from private domain IDs and the numeric event ID allocated by the shared journal.
CREATE TABLE production.health_projection (
  projection_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  state text NOT NULL CHECK (state IN ('available','degraded','unavailable')),
  reason text NOT NULL CHECK (reason IN ('ready','draining','storage_unavailable','recovery_required')),
  created_at timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz
);

INSERT INTO audit.kind(name,security,writer)
VALUES ('extension.print_management.service_status', false, 'any');

CREATE FUNCTION production.check_projection() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.security OR NEW.subject_type <> 'hub' OR NEW.subject_id <> '' OR NEW.subject_name <> ''
     OR NEW.actor_type <> 'hub' OR NEW.actor_id <> '' OR NEW.actor_name <> ''
     OR NEW.actor_user_id IS NOT NULL OR NEW.condition_key IS NOT NULL OR NEW.condition_state IS NOT NULL
     OR NEW.undo_of IS NOT NULL OR NEW.severity <> 'info'
     OR cardinality(NEW.value_names) <> 3
     OR NOT (NEW.value_names @> ARRAY['state','reason','projection_id'])
     OR NOT EXISTS (SELECT 1 FROM production.health_projection h
         WHERE h.projection_id::text=NEW.value_values[array_position(NEW.value_names,'projection_id')]
           AND h.state=NEW.value_values[array_position(NEW.value_names,'state')]
           AND h.reason=NEW.value_values[array_position(NEW.value_names,'reason')]) THEN
    RAISE EXCEPTION 'invalid print management health projection' USING ERRCODE='42501';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_projection() FROM PUBLIC;
CREATE TRIGGER production_shared_health BEFORE INSERT ON audit.event
  FOR EACH ROW WHEN (NEW.kind='extension.print_management.service_status')
  EXECUTE FUNCTION production.check_projection();

-- Existing role changes already terminate sessions on a normal rise. An explicit
-- production grant can also rise while an older section-level grant is present.
CREATE FUNCTION policy.production_grant_ends_sessions() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  DELETE FROM auth.session s USING identity.app_user u
  WHERE s.user_id=u.id AND u.role_id=NEW.role_id;
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION policy.production_grant_ends_sessions() FROM PUBLIC;
CREATE TRIGGER production_grant_insert AFTER INSERT ON policy.role_grant
  FOR EACH ROW WHEN (NEW.scope='function' AND NEW.name LIKE 'production.%' AND NEW.level>0)
  EXECUTE FUNCTION policy.production_grant_ends_sessions();

-- The read handle needs only this aggregate verdict and cannot inspect work guards.
GRANT USAGE ON SCHEMA production TO sw_ctx;
GRANT SELECT ON production.control, production.work_guard TO sw_ctx;
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET ROLE sw_ctx;
CREATE OR REPLACE FUNCTION ctx._has_p(p text[], p_fn text, p_level smallint) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN split_part(p_fn,'.',1)='production' THEN coalesce((
    SELECT g.level >= p_level FROM policy.function f
    JOIN policy.role_grant g ON g.name=f.name AND g.scope='function' AND g.role_id=p[4]
    WHERE f.canonical_key=p_fn
  ),false) ELSE coalesce(
    (SELECT g.level >= p_level
       FROM policy.role_grant g
      WHERE g.role_id = p[4]
        AND g.scope = 'function'
        AND g.name = p_fn),
    (SELECT g.level >= p_level
       FROM policy.role_grant g
      WHERE g.role_id = p[4]
        AND g.scope = 'section'
        AND g.name = split_part(p_fn, '.', 1)),
    false
  ) END
$$;

CREATE OR REPLACE FUNCTION ctx.has(p_fn text, p_level smallint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  WITH c AS (SELECT ctx._get() AS p)
  SELECT coalesce(
    c.p IS NOT NULL
    AND c.p[9] <> '1'
    AND EXISTS (SELECT 1 FROM policy.function f WHERE coalesce(f.canonical_key,f.name) = p_fn)
    AND ctx._has_p(c.p, p_fn, p_level)
    AND (p_level < 2
         OR NOT (split_part(p_fn, '.', 1) IN ('enterprise', 'system') OR p_fn IN ('devices', 'devices.paired'))
         OR ctx._floor_ok_p(c.p, 'admin_function', false)),
    false)
  FROM c
$$;

CREATE OR REPLACE FUNCTION ctx.role_is_subset(p_sub text, p_sup text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT
    p_sub IS NOT NULL
    AND p_sup IS NOT NULL
    AND EXISTS (SELECT 1 FROM policy.role WHERE id = p_sub)
    AND EXISTS (SELECT 1 FROM policy.role WHERE id = p_sup)
    AND NOT EXISTS (
      SELECT 1
        FROM policy.function f
        LEFT JOIN policy.role_grant sub_fn
          ON sub_fn.role_id = p_sub AND sub_fn.scope = 'function' AND sub_fn.name = f.name
        LEFT JOIN policy.role_grant sub_sec
          ON f.canonical_key IS NULL AND sub_sec.role_id = p_sub AND sub_sec.scope = 'section' AND sub_sec.name = f.section
        LEFT JOIN policy.role_grant sup_fn
          ON sup_fn.role_id = p_sup AND sup_fn.scope = 'function' AND sup_fn.name = f.name
        LEFT JOIN policy.role_grant sup_sec
          ON f.canonical_key IS NULL AND sup_sec.role_id = p_sup AND sup_sec.scope = 'section' AND sup_sec.name = f.section
       WHERE coalesce(sub_fn.level, sub_sec.level, 0::smallint)
           > coalesce(sup_fn.level, sup_sec.level, 0::smallint)
    )
$$;

CREATE FUNCTION ctx.production_drain_clear() RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT EXISTS (SELECT 1 FROM production.control WHERE singleton AND NOT admission_open AND NOT recovery_hold)
     AND NOT EXISTS (SELECT 1 FROM production.work_guard)
$$;
CREATE FUNCTION ctx.production_event_epoch() RETURNS uuid LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT event_epoch FROM production.control
  WHERE singleton AND ctx.has('production.events.view',1::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_drain_clear(), ctx.production_event_epoch() FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
