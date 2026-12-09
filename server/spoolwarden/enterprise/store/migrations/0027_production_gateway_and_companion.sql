-- kind: expand
-- Stage 3: Gateway client bindings, protocol qualification, endpoint profile mapping,
-- virtual file aliases, short-lived media tickets, drift invalidation triggers, and
-- companion/gateway ctx.* + api.* functions.

INSERT INTO ops.task(name) VALUES ('production_gateway') ON CONFLICT DO NOTHING;
INSERT INTO ops.task_grant(process, task) VALUES ('service_r', 'production_gateway') ON CONFLICT DO NOTHING;

ALTER TABLE production.gateway_endpoint
  ADD COLUMN allowed_host text CHECK (allowed_host IS NULL OR allowed_host ~ '^[a-z0-9.-]{1,253}$'),
  ADD COLUMN native_enabled boolean NOT NULL DEFAULT false;

CREATE TABLE production.gateway_client_binding (
  service_account_id text PRIMARY KEY REFERENCES identity.service_account(id) ON DELETE CASCADE,
  owner_id text NOT NULL CHECK (owner_id ~ '^usr_[0-9a-z]{1,32}$'),
  client_kind text NOT NULL CHECK (client_kind IN ('companion_submit', 'native_slicer', 'gateway_status')),
  allowed_endpoints uuid[] NOT NULL DEFAULT '{}',
  allowed_projects text[] NOT NULL DEFAULT '{}',
  allowed_profiles text[] NOT NULL DEFAULT '{}',
  allowed_operations text[] NOT NULL CHECK (allowed_operations <@ ARRAY['status', 'submit', 'control', 'camera', 'read_own']::text[]),
  require_mtls boolean NOT NULL DEFAULT false,
  max_requests_per_min integer NOT NULL DEFAULT 60 CHECK (max_requests_per_min BETWEEN 1 AND 600),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
  enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  revoked_at timestamptz
);

CREATE TABLE production.gateway_protocol_profile (
  profile_id text NOT NULL CHECK (profile_id IN (
    'orca-host', 'orca-web', 'orca-moonraker', 'orca-sw-agent',
    'prusa-octo', 'prusa-link', 'cura-octo', 'bambu-export', 'bambu-native', 'other-host'
  )),
  profile_revision bigint NOT NULL CHECK (profile_revision > 0),
  slicer_build text NOT NULL CHECK (length(btrim(slicer_build)) BETWEEN 1 AND 160),
  slicer_sha256 text CHECK (slicer_sha256 ~ '^[0-9a-f]{64}$'),
  source_commit text,
  plugin_version text,
  plugin_sha256 text CHECK (plugin_sha256 IS NULL OR plugin_sha256 ~ '^[0-9a-f]{64}$'),
  os_platform text,
  printer_family text,
  printer_model text,
  firmware_version text,
  printer_authorization_mode text,
  gateway_version text NOT NULL CHECK (length(btrim(gateway_version)) BETWEEN 1 AND 80),
  auth_mode text NOT NULL CHECK (length(btrim(auth_mode)) BETWEEN 1 AND 80),
  tls_mode text NOT NULL CHECK (tls_mode IN ('strict_ca', 'strict_mtls', 'unverified_rejected')),
  acl_revision text,
  preserves_admission_context boolean NOT NULL DEFAULT false,
  status text NOT NULL DEFAULT 'not_tested' CHECK (status IN (
    'not_tested', 'pass', 'fail', 'blocked', 'unsupported', 'not_applicable', 'invalidated'
  )),
  evidence_level text NOT NULL DEFAULT 'D' CHECK (evidence_level IN ('D', 'S', 'F', 'H', 'R')),
  feature_results jsonb NOT NULL CHECK (
    jsonb_typeof(feature_results) = 'object'
    AND feature_results ?& ARRAY[
      'native_status', 'upload', 'start', 'pause_resume_cancel', 'material_sync',
      'camera', 'admission_context_retry', 'restore_replay_refusal',
      'executable_policy', 'strict_tls_http_wss'
    ]
  ),
  evidence_refs jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(evidence_refs) = 'array'),
  reviewer text,
  approved_at timestamptz,
  invalidated_reason text,
  invalidated_at timestamptz,
  PRIMARY KEY (profile_id, profile_revision),
  CHECK (
    NOT (status = 'pass' AND evidence_level = 'R')
    OR (
      tls_mode IN ('strict_ca', 'strict_mtls')
      AND slicer_sha256 IS NOT NULL
      AND acl_revision IS NOT NULL
      AND reviewer IS NOT NULL
      AND approved_at IS NOT NULL
      AND (profile_id <> 'bambu-native' OR jsonb_array_length(evidence_refs) > 0)
    )
  )
);

CREATE TABLE production.gateway_endpoint_profile (
  endpoint_id uuid NOT NULL REFERENCES production.gateway_endpoint(endpoint_id),
  profile_id text NOT NULL,
  profile_revision bigint NOT NULL,
  allow_upload boolean NOT NULL DEFAULT false,
  allow_status boolean NOT NULL DEFAULT false,
  allow_control boolean NOT NULL DEFAULT false,
  allow_camera boolean NOT NULL DEFAULT false,
  allow_typed_gcode_start boolean NOT NULL DEFAULT false,
  FOREIGN KEY (profile_id, profile_revision) REFERENCES production.gateway_protocol_profile(profile_id, profile_revision),
  PRIMARY KEY (endpoint_id, profile_id)
);

CREATE TABLE production.gateway_virtual_file (
  alias text PRIMARY KEY CHECK (alias ~ '^sw-[0-9a-f]{32}\.(gcode|bgcode|3mf)$'),
  endpoint_id uuid NOT NULL REFERENCES production.gateway_endpoint(endpoint_id),
  owner_id text NOT NULL CHECK (owner_id ~ '^usr_[0-9a-z]{1,32}$'),
  project_key text NOT NULL DEFAULT '',
  artifact_id uuid NOT NULL,
  reference_id uuid NOT NULL,
  attempt_id uuid REFERENCES production.attempt(attempt_id),
  job_id uuid REFERENCES production.job(job_id),
  quarantine_only boolean NOT NULL DEFAULT true,
  origin_epoch uuid NOT NULL,
  submission_key uuid,
  context_id uuid REFERENCES production.admission_context(context_id),
  display_name text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120 AND display_name !~ '[/\\\x00-\x1f]'),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL
);
CREATE INDEX gateway_virtual_file_endpoint_ix ON production.gateway_virtual_file(endpoint_id, owner_id, expires_at);

CREATE TABLE production.gateway_media_ticket (
  ticket_hash bytea PRIMARY KEY CHECK (octet_length(ticket_hash) = 32),
  endpoint_id uuid NOT NULL REFERENCES production.gateway_endpoint(endpoint_id),
  endpoint_revision bigint NOT NULL,
  principal_kind text NOT NULL CHECK (principal_kind IN ('user', 'service_account')),
  principal_id text NOT NULL,
  owner_id text NOT NULL CHECK (owner_id ~ '^usr_[0-9a-z]{1,32}$'),
  issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  expires_at timestamptz NOT NULL CHECK (expires_at <= issued_at + interval '15 minutes'),
  revoked_at timestamptz
);
CREATE INDEX gateway_media_ticket_endpoint_ix ON production.gateway_media_ticket(endpoint_id, revoked_at, expires_at);

-- Drift invalidation triggers: version/firmware/plugin/profile changes invalidate
-- qualification and disable native_enabled while bumping gateway_endpoint.revision.
CREATE FUNCTION production.invalidate_protocol_profile_drift() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN
    RETURN NEW;
  END IF;
  IF (
    NEW.firmware_version IS DISTINCT FROM OLD.firmware_version
    OR NEW.slicer_build IS DISTINCT FROM OLD.slicer_build
    OR NEW.slicer_sha256 IS DISTINCT FROM OLD.slicer_sha256
    OR NEW.plugin_version IS DISTINCT FROM OLD.plugin_version
    OR NEW.plugin_sha256 IS DISTINCT FROM OLD.plugin_sha256
    OR NEW.gateway_version IS DISTINCT FROM OLD.gateway_version
    OR NEW.acl_revision IS DISTINCT FROM OLD.acl_revision
  ) THEN
    IF OLD.status = 'pass' AND NEW.status = 'pass' THEN
      NEW.status := 'invalidated';
      NEW.invalidated_reason := coalesce(nullif(NEW.invalidated_reason, ''), 'version_drift');
      NEW.invalidated_at := coalesce(NEW.invalidated_at, clock_timestamp());
    END IF;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.invalidate_protocol_profile_drift() FROM PUBLIC;

CREATE TRIGGER invalidate_protocol_profile_drift_before
  BEFORE UPDATE ON production.gateway_protocol_profile
  FOR EACH ROW EXECUTE FUNCTION production.invalidate_protocol_profile_drift();

CREATE FUNCTION production.disable_native_on_profile_invalidation() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.status <> 'pass' AND (TG_OP = 'DELETE' OR OLD.status = 'pass' OR NEW.status = 'invalidated') THEN
    UPDATE production.gateway_endpoint e
       SET native_enabled = false,
           revision = e.revision + 1
      WHERE e.native_enabled
        AND EXISTS (
          SELECT 1 FROM production.gateway_endpoint_profile ep
           WHERE ep.endpoint_id = e.endpoint_id
             AND ep.profile_id = coalesce(NEW.profile_id, OLD.profile_id)
             AND ep.profile_revision = coalesce(NEW.profile_revision, OLD.profile_revision)
        );
  END IF;
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION production.disable_native_on_profile_invalidation() FROM PUBLIC;

CREATE TRIGGER disable_native_on_profile_invalidation_after
  AFTER UPDATE ON production.gateway_protocol_profile
  FOR EACH ROW EXECUTE FUNCTION production.disable_native_on_profile_invalidation();

CREATE FUNCTION production.invalidate_native_on_printer_drift() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  old_printer text;
  old_pool text;
  new_printer text;
  new_pool text;
BEGIN
  IF TG_OP = 'UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN
    RETURN NULL;
  END IF;
  IF TG_OP <> 'INSERT' THEN
    old_printer := OLD.printer_id;
    old_pool := OLD.pool_id;
  END IF;
  IF TG_OP <> 'DELETE' THEN
    new_printer := NEW.printer_id;
    new_pool := NEW.pool_id;
  END IF;

  UPDATE production.gateway_endpoint e
     SET native_enabled = false,
         revision = e.revision + 1
   WHERE e.native_enabled
     AND (
       e.pool_id IN (old_pool, new_pool)
       OR EXISTS (
         SELECT 1 FROM production.endpoint_binding b
          WHERE b.endpoint_id = e.physical_binding_id
            AND b.printer_id IN (old_printer, new_printer)
       )
     );
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION production.invalidate_native_on_printer_drift() FROM PUBLIC;

CREATE TRIGGER invalidate_native_on_printer_drift_after
  AFTER UPDATE OR DELETE ON production.printer_profile
  FOR EACH ROW EXECUTE FUNCTION production.invalidate_native_on_printer_drift();

GRANT SELECT ON
  production.printer_profile,
  production.gateway_client_binding,
  production.gateway_protocol_profile,
  production.gateway_endpoint_profile,
  production.gateway_virtual_file,
  production.gateway_media_ticket,
  production.gateway_endpoint,
  production.endpoint_binding,
  production.job,
  production.plate,
  production.admission_context,
  production.idempotency_receipt,
  production.receipt_tombstone,
  production.submission_archive,
  production.submission_question,
  production.submission_review,
  production.scope_deployment,
  production.scope_project_map,
  production.scope_pool_map,
  production.scope_membership,
  auth.session_revocation,
  identity.service_account,
  identity.service_account_disable,
  identity.app_user,
  policy.function,
  policy.role_grant
TO sw_ctx;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE OR REPLACE FUNCTION ctx.production_scope_mode() RETURNS integer
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  active boolean;
  k text;
BEGIN
  SELECT enabled INTO active FROM production.scope_deployment WHERE singleton;
  IF NOT FOUND THEN RETURN 0; END IF;
  k := ctx.kind();
  IF k IN ('user', 'service_account') THEN RETURN CASE WHEN active THEN 1 ELSE 2 END; END IF;
  IF k = 'task' OR pg_catalog.pg_has_role(session_user, 'sw_owner', 'MEMBER') THEN RETURN 0; END IF;
  RETURN 2;
END $$;

CREATE OR REPLACE FUNCTION ctx.production_scope_match(
  p_owner text,
  p_project text,
  p_pool text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  mode integer := ctx.production_scope_mode();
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
  IF NOT coalesce(ctx.production_visible(p_owner), false) THEN RETURN false; END IF;
  RETURN EXISTS (
    SELECT 1
      FROM production.scope_project_map m
      JOIN production.scope_membership person USING (department_key, site_key, project_scope)
     WHERE m.owner_id = p_owner
       AND m.project_key = coalesce(p_project, '')
       AND person.user_id = ctx.user_id()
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
END $$;

CREATE FUNCTION ctx.production_gateway_scope_match(
  p_owner text,
  p_project text,
  p_pool text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  mode integer := ctx.production_scope_mode();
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
  RETURN ctx.production_scope_match(p_owner, p_project, p_pool);
END $$;

CREATE FUNCTION ctx.production_gateway_scope_destination(
  p_owner text,
  p_project text,
  p_target text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  mode integer := ctx.production_scope_mode();
BEGIN
  IF mode <> 1 THEN RETURN mode = 0; END IF;
  RETURN ctx.production_gateway_scope_match(p_owner, p_project, NULL)
    AND (
      p_target IS NULL
      OR p_target = 'hub'
      OR EXISTS (
        SELECT 1
          FROM production.printer_profile p
         WHERE p.owner_id = p_owner
           AND p.printer_id = p_target
           AND coalesce(p.project_id, '') = coalesce(p_project, '')
           AND ctx.production_gateway_scope_match(p_owner, p_project, p.pool_id)
      )
      OR (
        ctx.production_gateway_scope_match(p_owner, p_project, p_target)
        AND coalesce((
          SELECT bool_and(
            p.owner_id = p_owner
            AND (p_project IS NULL OR coalesce(p.project_id, '') = p_project)
            AND ctx.production_gateway_scope_match(p.owner_id, p.project_id, p.pool_id)
          )
          FROM production.printer_profile p
          WHERE p.pool_id = p_target
        ), false)
      )
    );
END $$;

CREATE FUNCTION ctx.production_gateway_scope_endpoint(
  p_owner text,
  p_kind text,
  p_printer text,
  p_pool text
) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  mode integer := ctx.production_scope_mode();
BEGIN
  IF mode <> 1 THEN RETURN mode = 0; END IF;
  IF p_kind = 'physical' THEN
    RETURN p_printer IS NOT NULL AND EXISTS (
      SELECT 1
        FROM production.printer_profile p
       WHERE p.printer_id = p_printer
         AND p.owner_id = p_owner
         AND ctx.production_gateway_scope_match(p.owner_id, p.project_id, p.pool_id)
    );
  END IF;
  IF p_kind <> 'pool' OR p_pool IS NULL THEN RETURN false; END IF;
  RETURN coalesce((
    SELECT bool_and(
      p.owner_id = p_owner
      AND ctx.production_gateway_scope_match(p.owner_id, p.project_id, p.pool_id)
    )
    FROM production.printer_profile p
    WHERE p.pool_id = p_pool
  ), false)
  AND coalesce((
    SELECT bool_and(ctx.production_gateway_scope_match(p_owner, pm.project_key, p_pool))
    FROM production.scope_pool_map pm
    WHERE pm.owner_id = p_owner
      AND pm.pool_id = p_pool
  ), false);
END $$;

CREATE FUNCTION ctx.production_effective_actor(
  p_action text,
  p_min_level smallint,
  p_endpoint uuid,
  p_project text,
  p_profile text,
  p_op text
) RETURNS TABLE(actor_id text, principal_kind text, principal_id text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx.user_id(), 'user'::text, ctx.user_id()
   WHERE ctx.kind() = 'user'
     AND ctx.user_id() IS NOT NULL
     AND ctx.has(p_action, coalesce(p_min_level, 1::smallint))
  UNION ALL
  SELECT b.owner_id, 'service_account'::text, s.id
    FROM identity.service_account s
    JOIN production.gateway_client_binding b ON b.service_account_id = s.id
   WHERE ctx.kind() = 'service_account'
     AND s.id = nullif((ctx._get())[6], '')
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
     AND EXISTS (
       SELECT 1
         FROM policy.function f
         JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = s.role_id
        WHERE f.canonical_key = p_action
          AND g.level >= coalesce(p_min_level, 1::smallint)
     )
     AND p_op IS NOT NULL
     AND p_op = ANY(b.allowed_operations)
     AND (
       (p_endpoint IS NULL AND b.client_kind <> 'native_slicer')
       OR (p_endpoint IS NOT NULL AND b.client_kind = 'companion_submit' AND cardinality(b.allowed_endpoints) = 0)
       OR (p_endpoint IS NOT NULL AND p_endpoint = ANY(b.allowed_endpoints))
     )
     AND (p_project IS NULL OR cardinality(b.allowed_projects) = 0 OR p_project = ANY(b.allowed_projects))
     AND (p_profile IS NULL OR cardinality(b.allowed_profiles) = 0 OR p_profile = ANY(b.allowed_profiles))
$$;

CREATE OR REPLACE FUNCTION ctx.production_submit_actor() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT actor_id
    FROM ctx.production_effective_actor('production.jobs.submit', 2::smallint, NULL, NULL, NULL, 'submit')
   LIMIT 1
$$;

CREATE FUNCTION ctx.production_gateway_qualification_list() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN (ctx.kind() = 'user' AND ctx.has('production.gateway.manage', 1::smallint))
      OR ((ctx.kind() IS NULL OR ctx.kind() = 'task') AND pg_catalog.pg_has_role(session_user, 'sw_helper_r', 'MEMBER'))
      OR (ctx.kind() = 'task' AND ctx.task() = 'production_gateway' AND pg_catalog.pg_has_role(session_user, 'sw_service_r', 'MEMBER')) THEN
      coalesce((
        SELECT jsonb_agg(
          jsonb_build_object(
            'profile_id', p.profile_id,
            'profile_revision', p.profile_revision,
            'slicer_build', p.slicer_build,
            'slicer_sha256', p.slicer_sha256,
            'source_commit', p.source_commit,
            'plugin_version', p.plugin_version,
            'plugin_sha256', p.plugin_sha256,
            'os_platform', p.os_platform,
            'printer_family', p.printer_family,
            'printer_model', p.printer_model,
            'firmware_version', p.firmware_version,
            'printer_authorization_mode', p.printer_authorization_mode,
            'gateway_version', p.gateway_version,
            'auth_mode', p.auth_mode,
            'tls_mode', p.tls_mode,
            'acl_revision', p.acl_revision,
            'preserves_admission_context', p.preserves_admission_context,
            'status', p.status,
            'evidence_level', p.evidence_level,
            'feature_results', p.feature_results,
            'evidence_refs', p.evidence_refs,
            'reviewer', p.reviewer,
            'approved_at', p.approved_at,
            'invalidated_reason', p.invalidated_reason,
            'invalidated_at', p.invalidated_at
          )
          ORDER BY p.profile_id, p.profile_revision DESC
        )
        FROM production.gateway_protocol_profile p
      ), '[]'::jsonb)
    ELSE NULL
  END
$$;

CREATE FUNCTION ctx.production_list_virtual_files(p_endpoint uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  WITH actor AS (
    SELECT actor_id
      FROM ctx.production_effective_actor('production.jobs.view', 1::smallint, p_endpoint, NULL, NULL, 'read_own')
     LIMIT 1
  )
  SELECT CASE
    WHEN p_endpoint IS NULL OR NOT EXISTS (SELECT 1 FROM actor) THEN NULL
    ELSE coalesce((
      SELECT jsonb_agg(
        jsonb_build_object(
          'alias', vf.alias,
          'endpoint_id', vf.endpoint_id,
          'owner_id', vf.owner_id,
          'project_key', vf.project_key,
          'artifact_id', vf.artifact_id,
          'reference_id', vf.reference_id,
          'attempt_id', vf.attempt_id,
          'job_id', vf.job_id,
          'quarantine_only', vf.quarantine_only,
          'origin_epoch', vf.origin_epoch,
          'submission_key', vf.submission_key,
          'context_id', vf.context_id,
          'display_name', vf.display_name,
          'created_at', vf.created_at,
          'expires_at', vf.expires_at
        )
        ORDER BY vf.created_at DESC, vf.alias
      )
      FROM production.gateway_virtual_file vf
      CROSS JOIN actor a
      WHERE vf.endpoint_id = p_endpoint
        AND vf.expires_at > clock_timestamp()
        AND (vf.owner_id = a.actor_id OR ctx.production_manage_all())
    ), '[]'::jsonb)
  END
$$;

CREATE FUNCTION ctx.production_verify_media_ticket(p_hash bytea, p_endpoint uuid)
RETURNS TABLE(valid boolean, owner_id text, principal_kind text, principal_id text, endpoint_revision bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT true, t.owner_id, t.principal_kind, t.principal_id, t.endpoint_revision
    FROM production.gateway_media_ticket t
    JOIN production.gateway_endpoint e ON e.endpoint_id = t.endpoint_id
   WHERE p_hash IS NOT NULL
     AND octet_length(p_hash) = 32
     AND p_endpoint IS NOT NULL
     AND t.ticket_hash = p_hash
     AND t.endpoint_id = p_endpoint
     AND t.revoked_at IS NULL
     AND t.expires_at > clock_timestamp()
     AND t.endpoint_revision = e.revision
     AND e.enabled
     AND t.owner_id = e.owner_id
     AND (
       (
         t.principal_kind = 'user'
         AND EXISTS (
           SELECT 1
             FROM identity.app_user u
            WHERE u.id = t.principal_id
              AND u.active
              AND t.owner_id = u.id
              AND NOT EXISTS (
                SELECT 1
                  FROM auth.session_revocation v
                 WHERE v.subject IN (u.id, '*')
                   AND v.at >= t.issued_at
              )
              AND EXISTS (
                SELECT 1
                  FROM policy.function f
                  JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = u.role_id
                 WHERE f.canonical_key = 'production.gateway.camera'
                   AND g.level >= 1
              )
              AND EXISTS (
                SELECT 1
                  FROM policy.role_grant g
                 WHERE g.role_id = u.role_id
                   AND g.level >= 1
                   AND (
                     (g.scope = 'function' AND g.name = 'printers.camera')
                     OR (g.scope = 'section' AND g.name = 'printers')
                   )
              )
         )
       )
       OR (
         t.principal_kind = 'service_account'
         AND EXISTS (
           SELECT 1
             FROM identity.service_account s
             JOIN identity.app_user u ON u.id = s.owner_id AND u.active
             JOIN production.gateway_client_binding b ON b.service_account_id = s.id
            WHERE s.id = t.principal_id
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
              AND t.owner_id = s.owner_id
              AND 'camera' = ANY(b.allowed_operations)
              AND t.endpoint_id = ANY(b.allowed_endpoints)
              AND EXISTS (
                SELECT 1
                  FROM policy.function f
                  JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = s.role_id
                 WHERE f.canonical_key = 'production.gateway.camera'
                   AND g.level >= 1
              )
              AND EXISTS (
                SELECT 1
                  FROM policy.role_grant g
                 WHERE g.role_id = s.role_id
                   AND g.level >= 1
                   AND (
                     (g.scope = 'function' AND g.name = 'printers.camera')
                     OR (g.scope = 'section' AND g.name = 'printers')
                   )
              )
         )
       )
     )
$$;

CREATE FUNCTION ctx.production_gateway_client_binding_list() RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN (ctx.kind() = 'user' AND ctx.has('production.gateway.manage', 1::smallint))
      OR ((ctx.kind() IS NULL OR ctx.kind() = 'task') AND pg_catalog.pg_has_role(session_user, 'sw_helper_r', 'MEMBER'))
      OR (ctx.kind() = 'task' AND ctx.task() = 'production_gateway' AND pg_catalog.pg_has_role(session_user, 'sw_service_r', 'MEMBER')) THEN
      coalesce((
        SELECT jsonb_agg(
          jsonb_build_object(
            'service_account_id', b.service_account_id,
            'owner_id', b.owner_id,
            'client_kind', b.client_kind,
            'allowed_endpoints', b.allowed_endpoints,
            'allowed_projects', b.allowed_projects,
            'allowed_profiles', b.allowed_profiles,
            'allowed_operations', b.allowed_operations,
            'require_mtls', b.require_mtls,
            'max_requests_per_min', b.max_requests_per_min,
            'revision', b.revision,
            'enabled', b.enabled,
            'created_at', b.created_at,
            'revoked_at', b.revoked_at
          )
          ORDER BY b.created_at DESC, b.service_account_id
        )
        FROM production.gateway_client_binding b
        WHERE ((ctx.kind() IS NULL OR ctx.kind() = 'task') AND pg_catalog.pg_has_role(session_user, 'sw_helper_r', 'MEMBER'))
           OR (ctx.kind() = 'task' AND ctx.task() = 'production_gateway' AND pg_catalog.pg_has_role(session_user, 'sw_service_r', 'MEMBER'))
           OR b.owner_id = ctx.user_id()
           OR ctx.production_manage_all()
      ), '[]'::jsonb)
    ELSE NULL
  END
$$;

CREATE FUNCTION ctx.production_gateway_native_endpoint_context(
  p_endpoint_id uuid,
  p_profile_id text
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN (ctx.kind() = 'user' AND ctx.has('production.gateway.manage', 1::smallint))
      OR ((ctx.kind() IS NULL OR ctx.kind() = 'task') AND pg_catalog.pg_has_role(session_user, 'sw_helper_r', 'MEMBER'))
      OR (ctx.kind() = 'task' AND ctx.task() = 'production_gateway' AND pg_catalog.pg_has_role(session_user, 'sw_service_r', 'MEMBER')) THEN
      (
        SELECT jsonb_build_object(
          'endpoint_id', e.endpoint_id,
          'owner_id', e.owner_id,
          'enabled', e.enabled,
          'native_enabled', e.native_enabled,
          'allowed_host', e.allowed_host,
          'endpoint_profile', CASE
            WHEN ep.profile_id IS NOT NULL THEN jsonb_build_object(
              'profile_id', ep.profile_id,
              'profile_revision', ep.profile_revision,
              'allow_upload', ep.allow_upload,
              'allow_status', ep.allow_status,
              'allow_control', ep.allow_control,
              'allow_camera', ep.allow_camera,
              'allow_typed_gcode_start', ep.allow_typed_gcode_start
            )
            ELSE NULL
          END
        )
        FROM production.gateway_endpoint e
        LEFT JOIN production.endpoint_binding b ON b.endpoint_id = e.physical_binding_id
        LEFT JOIN production.gateway_endpoint_profile ep
          ON ep.endpoint_id = e.endpoint_id AND ep.profile_id = p_profile_id
        WHERE e.endpoint_id = p_endpoint_id
          AND (
            ctx.kind() IS DISTINCT FROM 'user'
            OR (
              (e.owner_id = ctx.user_id() OR ctx.production_manage_all())
              AND ctx.production_gateway_scope_endpoint(e.owner_id, e.kind, b.printer_id, e.pool_id)
            )
          )
        LIMIT 1
      )
    ELSE NULL
  END
$$;

CREATE FUNCTION ctx.production_gateway_endpoint_target(p_endpoint_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT jsonb_build_object(
    'endpoint_id', e.endpoint_id,
    'owner_id', e.owner_id,
    'kind', e.kind,
    'enabled', e.enabled,
    'target', CASE WHEN e.kind = 'physical' THEN b.printer_id ELSE e.pool_id END,
    'printer_id', b.printer_id,
    'pool_id', e.pool_id,
    'revision', e.revision
  )
  FROM production.gateway_endpoint e
  LEFT JOIN production.endpoint_binding b ON b.endpoint_id = e.physical_binding_id
  WHERE e.endpoint_id = p_endpoint_id
    AND (
      (
        ctx.kind() = 'user'
        AND (e.owner_id = ctx.user_id() OR ctx.production_manage_all())
        AND ctx.production_gateway_scope_endpoint(e.owner_id, e.kind, b.printer_id, e.pool_id)
      )
      OR (
        ctx.kind() = 'service_account'
        AND EXISTS (
          SELECT 1
            FROM identity.service_account s
            JOIN production.gateway_client_binding b_sa ON b_sa.service_account_id = s.id
           WHERE s.id = nullif((ctx._get())[6], '')
             AND s.active
             AND s.expires_at IS NOT NULL
             AND s.expires_at > clock_timestamp()
             AND NOT EXISTS (
               SELECT 1 FROM identity.service_account_disable d
                WHERE d.service_account_id = s.id
             )
             AND b_sa.enabled
             AND b_sa.revoked_at IS NULL
             AND s.owner_id = b_sa.owner_id
             AND (ctx._get())[9] <> '1'
             AND b_sa.owner_id = e.owner_id
             AND (b_sa.allowed_endpoints IS NULL OR p_endpoint_id = ANY(b_sa.allowed_endpoints))
             AND ctx.production_gateway_scope_endpoint(e.owner_id, e.kind, b.printer_id, e.pool_id)
        )
      )
    )
  LIMIT 1
$$;

CREATE FUNCTION ctx.production_camera_actor(p_endpoint_id uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx.user_id()
   WHERE ctx.kind() = 'user'
     AND ctx.user_id() IS NOT NULL
     AND (
       ctx.has('printers.camera', 1::smallint)
       OR EXISTS (
         SELECT 1
           FROM policy.role_grant g
           JOIN identity.app_user u ON u.role_id = g.role_id
          WHERE u.id = ctx.user_id()
            AND g.scope = 'section'
            AND g.name = 'printers'
            AND g.level >= 1
       )
     )
  UNION ALL
  SELECT b.owner_id
    FROM identity.service_account s
    JOIN production.gateway_client_binding b ON b.service_account_id = s.id
   WHERE ctx.kind() = 'service_account'
     AND s.id = nullif((ctx._get())[6], '')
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
     AND 'camera' = ANY(b.allowed_operations)
     AND (b.allowed_endpoints IS NULL OR p_endpoint_id = ANY(b.allowed_endpoints))
     AND EXISTS (
       SELECT 1
         FROM policy.role_grant g
        WHERE g.role_id = s.role_id
          AND g.level >= 1
          AND (
            (g.scope = 'function' AND g.name = 'printers.camera')
            OR (g.scope = 'section' AND g.name = 'printers')
          )
     )
  LIMIT 1
$$;

CREATE FUNCTION ctx.production_companion_job_get(p_job_id uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  WITH actor AS (
    SELECT actor_id, principal_kind, principal_id
      FROM ctx.production_effective_actor('production.jobs.view', 1::smallint, NULL, NULL, NULL, 'read_own')
     LIMIT 1
  )
  SELECT jsonb_build_object(
    'id', j.job_id,
    'job_id', j.job_id,
    'artifact_id', j.artifact_id,
    'owner_id', j.owner_id,
    'project_key', j.project_key,
    'destination', j.destination,
    'revision', j.revision,
    'recovery_held', j.recovery_held,
    'recovery_disposition', j.recovery_disposition,
    'created_at', j.created_at,
    'plates', coalesce((
      SELECT jsonb_agg(
        jsonb_build_object(
          'plate_id', p.plate_id,
          'ordinal', p.ordinal,
          'state', p.state,
          'revision', p.revision,
          'expected_quantity', p.expected_quantity
        )
        ORDER BY p.ordinal
      )
      FROM production.plate p
      WHERE p.job_id = j.job_id
    ), '[]'::jsonb),
    'counts', coalesce((
      SELECT jsonb_object_agg(state, cnt)
      FROM (
        SELECT p.state, count(*)::int AS cnt
          FROM production.plate p
         WHERE p.job_id = j.job_id
         GROUP BY p.state
      ) s
    ), '{}'::jsonb)
  )
  FROM production.job j
  CROSS JOIN actor a
  LEFT JOIN production.gateway_client_binding b
    ON a.principal_kind = 'service_account' AND b.service_account_id = a.principal_id
  WHERE p_job_id IS NOT NULL
    AND j.job_id = p_job_id
    AND j.owner_id = a.actor_id
    AND (a.principal_kind <> 'service_account' OR cardinality(b.allowed_projects) = 0 OR j.project_key = ANY(b.allowed_projects))
    AND ctx.production_gateway_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
  LIMIT 1
$$;

CREATE FUNCTION ctx.production_companion_reconciliation(
  p_project text,
  p_limit integer
) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  WITH actor AS (
    SELECT actor_id, principal_kind, principal_id
      FROM ctx.production_effective_actor('production.jobs.view', 1::smallint, NULL, p_project, NULL, 'read_own')
     LIMIT 1
  ),
  bound AS (
    SELECT a.actor_id, a.principal_kind, b.allowed_projects
      FROM actor a
      LEFT JOIN production.gateway_client_binding b
        ON a.principal_kind = 'service_account' AND b.service_account_id = a.principal_id
  ),
  rows_out AS (
    SELECT item
      FROM (
        SELECT c.issued_at AS sort_at, c.context_id AS sort_id,
          jsonb_build_object(
            'reconciliation_id', coalesce(x.receipt_id, ar.receipt_id, c.context_id),
            'idempotency_key', c.submission_key,
            'job_id', coalesce(x.job_id, ar.job_id),
            'project_key', c.project_key,
            'recovery_state', coalesce(t.recovery_state, ar.recovery_state, x.original_outcome, 'submission_reconciliation_required'),
            'latest_resolution', (
              SELECT r.resolution
                FROM production.submission_review r
               WHERE r.context_id = c.context_id
               ORDER BY r.recorded_at DESC, r.review_id DESC
               LIMIT 1
            )
          ) AS item
          FROM production.admission_context c
          CROSS JOIN bound bd
          LEFT JOIN production.idempotency_receipt x ON x.context_id = c.context_id
          LEFT JOIN production.receipt_tombstone t ON t.receipt_id = x.receipt_id
          LEFT JOIN production.submission_archive ar ON ar.context_id = c.context_id
         WHERE c.owner_id = bd.actor_id
           AND (p_project IS NULL OR c.project_key = p_project)
           AND (bd.principal_kind <> 'service_account' OR cardinality(bd.allowed_projects) = 0 OR c.project_key = ANY(bd.allowed_projects))
           AND ctx.production_gateway_scope_match(c.owner_id, nullif(c.project_key, ''), NULL)
        UNION ALL
        SELECT NULL::timestamptz AS sort_at, q.question_id AS sort_id,
          jsonb_build_object(
            'reconciliation_id', q.question_id,
            'idempotency_key', q.submission_key,
            'job_id', NULL,
            'project_key', q.project_key,
            'recovery_state', 'submission_reconciliation_required',
            'latest_resolution', (
              SELECT r.resolution
                FROM production.submission_review r
               WHERE r.question_id = q.question_id
               ORDER BY r.recorded_at DESC, r.review_id DESC
               LIMIT 1
            )
          ) AS item
          FROM production.submission_question q
          CROSS JOIN bound bd
         WHERE q.owner_id = bd.actor_id
           AND (p_project IS NULL OR q.project_key = p_project)
           AND (bd.principal_kind <> 'service_account' OR cardinality(bd.allowed_projects) = 0 OR q.project_key = ANY(bd.allowed_projects))
           AND ctx.production_gateway_scope_match(q.owner_id, nullif(q.project_key, ''), NULL)
      ) combined
     ORDER BY sort_at DESC NULLS LAST, sort_id
     LIMIT least(greatest(coalesce(p_limit, 100), 1), 500)
  )
  SELECT CASE
    WHEN NOT EXISTS (SELECT 1 FROM actor) THEN jsonb_build_object('outcome', 'denied')
    ELSE jsonb_build_object('outcome', 'ok', 'items', coalesce((SELECT jsonb_agg(item) FROM rows_out), '[]'::jsonb))
  END
$$;

REVOKE ALL ON FUNCTION
  ctx.production_gateway_scope_match(text, text, text),
  ctx.production_gateway_scope_destination(text, text, text),
  ctx.production_gateway_scope_endpoint(text, text, text, text),
  ctx.production_effective_actor(text, smallint, uuid, text, text, text),
  ctx.production_gateway_qualification_list(),
  ctx.production_list_virtual_files(uuid),
  ctx.production_verify_media_ticket(bytea, uuid),
  ctx.production_gateway_client_binding_list(),
  ctx.production_gateway_native_endpoint_context(uuid, text),
  ctx.production_gateway_endpoint_target(uuid),
  ctx.production_camera_actor(uuid),
  ctx.production_companion_job_get(uuid),
  ctx.production_companion_reconciliation(text, integer)
FROM PUBLIC;

GRANT EXECUTE ON FUNCTION ctx.production_gateway_scope_match(text, text, text) TO sw_owner;
GRANT EXECUTE ON FUNCTION ctx.production_gateway_scope_destination(text, text, text) TO sw_owner;
GRANT EXECUTE ON FUNCTION ctx.production_gateway_native_endpoint_context(uuid, text) TO sw_service_r, sw_helper_r;
GRANT EXECUTE ON FUNCTION ctx.production_gateway_endpoint_target(uuid) TO sw_owner, sw_service_r, sw_service_w, sw_web_r;
GRANT EXECUTE ON FUNCTION ctx.production_camera_actor(uuid) TO sw_service_r, sw_service_w, sw_web_r;
GRANT EXECUTE ON FUNCTION ctx.production_companion_job_get(uuid) TO sw_service_r, sw_service_w, sw_web_r;
GRANT EXECUTE ON FUNCTION ctx.production_companion_reconciliation(text, integer) TO sw_service_r, sw_service_w, sw_web_r;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- api.* functions (owned by sw_owner)

CREATE FUNCTION api.production_upsert_gateway_client_binding(
  p_service_account_id text,
  p_owner_id text,
  p_client_kind text,
  p_allowed_endpoints uuid[],
  p_allowed_projects text[],
  p_allowed_profiles text[],
  p_allowed_operations text[],
  p_require_mtls boolean,
  p_max_requests_per_min integer
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  is_helper boolean := (session_user = 'sw_helper_w');
  sa identity.service_account%ROWTYPE;
  new_rev bigint;
BEGIN
  IF admin_actor IS NULL AND NOT is_helper THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  IF p_service_account_id IS NULL OR p_owner_id IS NULL OR p_client_kind IS NULL OR p_allowed_operations IS NULL THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  SELECT * INTO sa FROM identity.service_account WHERE id = p_service_account_id;
  IF NOT FOUND OR sa.owner_id IS DISTINCT FROM p_owner_id THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;
  IF admin_actor IS NOT NULL AND admin_actor IS DISTINCT FROM p_owner_id AND NOT ctx.production_visible(p_owner_id) THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;

  INSERT INTO production.gateway_client_binding(
    service_account_id, owner_id, client_kind, allowed_endpoints, allowed_projects,
    allowed_profiles, allowed_operations, require_mtls, max_requests_per_min, revision, enabled, revoked_at
  ) VALUES (
    p_service_account_id, p_owner_id, p_client_kind,
    coalesce(p_allowed_endpoints, '{}'::uuid[]),
    coalesce(p_allowed_projects, '{}'::text[]),
    coalesce(p_allowed_profiles, '{}'::text[]),
    p_allowed_operations,
    coalesce(p_require_mtls, false),
    coalesce(p_max_requests_per_min, 60),
    1, true, NULL
  )
  ON CONFLICT (service_account_id) DO UPDATE SET
    owner_id = EXCLUDED.owner_id,
    client_kind = EXCLUDED.client_kind,
    allowed_endpoints = EXCLUDED.allowed_endpoints,
    allowed_projects = EXCLUDED.allowed_projects,
    allowed_profiles = EXCLUDED.allowed_profiles,
    allowed_operations = EXCLUDED.allowed_operations,
    require_mtls = EXCLUDED.require_mtls,
    max_requests_per_min = EXCLUDED.max_requests_per_min,
    revision = production.gateway_client_binding.revision + 1,
    enabled = true,
    revoked_at = NULL
  RETURNING revision INTO new_rev;

  RETURN jsonb_build_object('outcome', 'ok', 'service_account_id', p_service_account_id, 'revision', new_rev);
EXCEPTION WHEN check_violation OR foreign_key_violation THEN
  RETURN jsonb_build_object('outcome', 'invalid');
END $$;
REVOKE ALL ON FUNCTION api.production_upsert_gateway_client_binding(text, text, text, uuid[], text[], text[], text[], boolean, integer) FROM PUBLIC;

CREATE FUNCTION api.production_revoke_gateway_client_binding(p_service_account_id text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  is_helper boolean := (session_user = 'sw_helper_w');
  b production.gateway_client_binding%ROWTYPE;
  new_rev bigint;
BEGIN
  IF admin_actor IS NULL AND NOT is_helper THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  IF p_service_account_id IS NULL THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  SELECT * INTO b FROM production.gateway_client_binding WHERE service_account_id = p_service_account_id FOR UPDATE;
  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;
  IF admin_actor IS NOT NULL AND admin_actor IS DISTINCT FROM b.owner_id AND NOT ctx.production_visible(b.owner_id) THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;

  UPDATE production.gateway_client_binding
     SET enabled = false,
         revoked_at = coalesce(revoked_at, clock_timestamp()),
         revision = revision + 1
   WHERE service_account_id = p_service_account_id
   RETURNING revision INTO new_rev;

  RETURN jsonb_build_object('outcome', 'ok', 'service_account_id', p_service_account_id, 'revision', new_rev);
END $$;
REVOKE ALL ON FUNCTION api.production_revoke_gateway_client_binding(text) FROM PUBLIC;

CREATE FUNCTION api.production_record_slicer_qualification(
  p_profile_id text,
  p_profile_revision bigint,
  p_slicer_build text,
  p_slicer_sha256 text,
  p_source_commit text,
  p_plugin_version text,
  p_plugin_sha256 text,
  p_os_platform text,
  p_printer_family text,
  p_printer_model text,
  p_firmware_version text,
  p_printer_authorization_mode text,
  p_gateway_version text,
  p_auth_mode text,
  p_tls_mode text,
  p_acl_revision text,
  p_preserves_admission_context boolean,
  p_status text,
  p_evidence_level text,
  p_feature_results jsonb,
  p_evidence_refs jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  is_helper boolean := (session_user = 'sw_helper_w');
  reviewer_id text;
  now_at timestamptz := clock_timestamp();
BEGIN
  IF admin_actor IS NULL AND NOT is_helper THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  IF p_profile_id IS NULL OR p_profile_revision IS NULL OR p_slicer_build IS NULL
     OR p_gateway_version IS NULL OR p_auth_mode IS NULL OR p_tls_mode IS NULL OR p_feature_results IS NULL THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  reviewer_id := coalesce(admin_actor, 'cli_root');

  INSERT INTO production.gateway_protocol_profile(
    profile_id, profile_revision, slicer_build, slicer_sha256, source_commit,
    plugin_version, plugin_sha256, os_platform, printer_family, printer_model,
    firmware_version, printer_authorization_mode, gateway_version, auth_mode,
    tls_mode, acl_revision, preserves_admission_context, status, evidence_level,
    feature_results, evidence_refs, reviewer, approved_at, invalidated_reason, invalidated_at
  ) VALUES (
    p_profile_id, p_profile_revision, p_slicer_build, p_slicer_sha256, p_source_commit,
    p_plugin_version, p_plugin_sha256, p_os_platform, p_printer_family, p_printer_model,
    p_firmware_version, p_printer_authorization_mode, p_gateway_version, p_auth_mode,
    p_tls_mode, p_acl_revision, coalesce(p_preserves_admission_context, false),
    coalesce(p_status, 'not_tested'), coalesce(p_evidence_level, 'D'),
    p_feature_results, coalesce(p_evidence_refs, '[]'::jsonb),
    CASE WHEN coalesce(p_status, 'not_tested') = 'pass' THEN reviewer_id ELSE NULL END,
    CASE WHEN coalesce(p_status, 'not_tested') = 'pass' THEN now_at ELSE NULL END,
    NULL, NULL
  )
  ON CONFLICT (profile_id, profile_revision) DO UPDATE SET
    slicer_build = EXCLUDED.slicer_build,
    slicer_sha256 = EXCLUDED.slicer_sha256,
    source_commit = EXCLUDED.source_commit,
    plugin_version = EXCLUDED.plugin_version,
    plugin_sha256 = EXCLUDED.plugin_sha256,
    os_platform = EXCLUDED.os_platform,
    printer_family = EXCLUDED.printer_family,
    printer_model = EXCLUDED.printer_model,
    firmware_version = EXCLUDED.firmware_version,
    printer_authorization_mode = EXCLUDED.printer_authorization_mode,
    gateway_version = EXCLUDED.gateway_version,
    auth_mode = EXCLUDED.auth_mode,
    tls_mode = EXCLUDED.tls_mode,
    acl_revision = EXCLUDED.acl_revision,
    preserves_admission_context = EXCLUDED.preserves_admission_context,
    status = EXCLUDED.status,
    evidence_level = EXCLUDED.evidence_level,
    feature_results = EXCLUDED.feature_results,
    evidence_refs = EXCLUDED.evidence_refs,
    reviewer = EXCLUDED.reviewer,
    approved_at = EXCLUDED.approved_at,
    invalidated_reason = NULL,
    invalidated_at = NULL;

  RETURN jsonb_build_object('outcome', 'ok', 'profile_id', p_profile_id, 'profile_revision', p_profile_revision);
EXCEPTION WHEN check_violation THEN
  RETURN jsonb_build_object('outcome', 'invalid');
END $$;
REVOKE ALL ON FUNCTION api.production_record_slicer_qualification(
  text, bigint, text, text, text, text, text, text, text, text, text, text, text, text, text, text, boolean, text, text, jsonb, jsonb
) FROM PUBLIC;

CREATE FUNCTION api.production_invalidate_slicer_qualification(
  p_profile_id text,
  p_profile_revision bigint,
  p_reason text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  is_helper boolean := (session_user = 'sw_helper_w');
BEGIN
  IF admin_actor IS NULL AND NOT is_helper THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  IF p_profile_id IS NULL OR p_profile_revision IS NULL OR p_reason IS NULL OR length(btrim(p_reason)) = 0 THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;

  UPDATE production.gateway_protocol_profile
     SET status = 'invalidated',
         invalidated_reason = p_reason,
         invalidated_at = clock_timestamp()
   WHERE profile_id = p_profile_id
     AND profile_revision = p_profile_revision;

  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;

  RETURN jsonb_build_object('outcome', 'ok', 'profile_id', p_profile_id, 'profile_revision', p_profile_revision);
END $$;
REVOKE ALL ON FUNCTION api.production_invalidate_slicer_qualification(text, bigint, text) FROM PUBLIC;

CREATE FUNCTION api.production_bind_endpoint_profile(
  p_endpoint_id uuid,
  p_profile_id text,
  p_profile_revision bigint,
  p_allow_upload boolean,
  p_allow_status boolean,
  p_allow_control boolean,
  p_allow_camera boolean,
  p_allow_typed_gcode_start boolean
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  ep production.gateway_endpoint%ROWTYPE;
BEGIN
  IF admin_actor IS NULL THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  IF p_endpoint_id IS NULL OR p_profile_id IS NULL OR p_profile_revision IS NULL THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint_id AND owner_id = admin_actor FOR UPDATE;
  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM production.gateway_protocol_profile
     WHERE profile_id = p_profile_id AND profile_revision = p_profile_revision
  ) THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;

  INSERT INTO production.gateway_endpoint_profile(
    endpoint_id, profile_id, profile_revision, allow_upload, allow_status,
    allow_control, allow_camera, allow_typed_gcode_start
  ) VALUES (
    p_endpoint_id, p_profile_id, p_profile_revision,
    coalesce(p_allow_upload, false),
    coalesce(p_allow_status, false),
    coalesce(p_allow_control, false),
    coalesce(p_allow_camera, false),
    coalesce(p_allow_typed_gcode_start, false)
  )
  ON CONFLICT (endpoint_id, profile_id) DO UPDATE SET
    profile_revision = EXCLUDED.profile_revision,
    allow_upload = EXCLUDED.allow_upload,
    allow_status = EXCLUDED.allow_status,
    allow_control = EXCLUDED.allow_control,
    allow_camera = EXCLUDED.allow_camera,
    allow_typed_gcode_start = EXCLUDED.allow_typed_gcode_start;

  RETURN jsonb_build_object('outcome', 'ok', 'endpoint_id', p_endpoint_id, 'profile_id', p_profile_id, 'profile_revision', p_profile_revision);
EXCEPTION WHEN check_violation OR foreign_key_violation THEN
  RETURN jsonb_build_object('outcome', 'invalid');
END $$;
REVOKE ALL ON FUNCTION api.production_bind_endpoint_profile(uuid, text, bigint, boolean, boolean, boolean, boolean, boolean) FROM PUBLIC;

CREATE FUNCTION api.production_configure_endpoint_native(
  p_endpoint_id uuid,
  p_revision bigint,
  p_native_enabled boolean,
  p_allowed_host text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  ep production.gateway_endpoint%ROWTYPE;
  new_rev bigint;
BEGIN
  IF admin_actor IS NULL THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  IF p_endpoint_id IS NULL OR p_revision IS NULL OR p_native_enabled IS NULL THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint_id AND owner_id = admin_actor FOR UPDATE;
  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;
  IF ep.revision IS DISTINCT FROM p_revision THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;

  IF p_native_enabled THEN
    IF ep.binding_digest IS NULL OR NOT ep.enabled THEN
      RETURN jsonb_build_object('outcome', 'review');
    END IF;
    IF NOT EXISTS (
      SELECT 1
        FROM production.gateway_endpoint_profile epf
        JOIN production.gateway_protocol_profile gp
          ON gp.profile_id = epf.profile_id AND gp.profile_revision = epf.profile_revision
       WHERE epf.endpoint_id = p_endpoint_id
         AND gp.status = 'pass'
         AND gp.evidence_level = 'R'
    ) THEN
      RETURN jsonb_build_object('outcome', 'qualification_required');
    END IF;
  END IF;

  UPDATE production.gateway_endpoint
     SET native_enabled = p_native_enabled,
         allowed_host = coalesce(p_allowed_host, allowed_host),
         revision = revision + 1
   WHERE endpoint_id = p_endpoint_id
   RETURNING revision INTO new_rev;

  RETURN jsonb_build_object('outcome', 'ok', 'endpoint_id', p_endpoint_id, 'native_enabled', p_native_enabled, 'revision', new_rev);
EXCEPTION WHEN check_violation THEN
  RETURN jsonb_build_object('outcome', 'invalid');
END $$;
REVOKE ALL ON FUNCTION api.production_configure_endpoint_native(uuid, bigint, boolean, text) FROM PUBLIC;

CREATE FUNCTION api.production_register_virtual_file(
  p_alias text,
  p_endpoint_id uuid,
  p_project_key text,
  p_artifact_id uuid,
  p_reference_id uuid,
  p_attempt_id uuid,
  p_job_id uuid,
  p_quarantine_only boolean,
  p_origin_epoch uuid,
  p_submission_key uuid,
  p_context_id uuid,
  p_display_name text,
  p_expires_at timestamptz
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  eff record;
  ep production.gateway_endpoint%ROWTYPE;
BEGIN
  IF p_alias IS NULL OR p_endpoint_id IS NULL OR p_artifact_id IS NULL OR p_reference_id IS NULL
     OR p_origin_epoch IS NULL OR p_display_name IS NULL OR p_expires_at IS NULL THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;
  SELECT * INTO eff FROM ctx.production_effective_actor(
    'production.gateway.submit', 2::smallint, p_endpoint_id, coalesce(p_project_key, ''), NULL, 'submit'
  ) LIMIT 1;
  IF eff.actor_id IS NULL THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;
  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint_id AND owner_id = eff.actor_id;
  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;

  INSERT INTO production.gateway_virtual_file(
    alias, endpoint_id, owner_id, project_key, artifact_id, reference_id,
    attempt_id, job_id, quarantine_only, origin_epoch, submission_key,
    context_id, display_name, expires_at
  ) VALUES (
    p_alias, p_endpoint_id, eff.actor_id, coalesce(p_project_key, ''), p_artifact_id, p_reference_id,
    p_attempt_id, p_job_id, coalesce(p_quarantine_only, true), p_origin_epoch, p_submission_key,
    p_context_id, p_display_name, p_expires_at
  );

  RETURN jsonb_build_object('outcome', 'ok', 'alias', p_alias, 'endpoint_id', p_endpoint_id);
EXCEPTION WHEN unique_violation THEN
  RETURN jsonb_build_object('outcome', 'conflict');
WHEN check_violation OR foreign_key_violation THEN
  RETURN jsonb_build_object('outcome', 'invalid');
END $$;
REVOKE ALL ON FUNCTION api.production_register_virtual_file(
  text, uuid, text, uuid, uuid, uuid, uuid, boolean, uuid, uuid, uuid, text, timestamptz
) FROM PUBLIC;

CREATE FUNCTION api.production_issue_media_ticket(
  p_hash bytea,
  p_endpoint_id uuid,
  p_ttl_seconds integer
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  eff record;
  ep production.gateway_endpoint%ROWTYPE;
  has_cam boolean := false;
  now_at timestamptz := clock_timestamp();
  exp_at timestamptz;
BEGIN
  IF p_hash IS NULL OR octet_length(p_hash) <> 32 OR p_endpoint_id IS NULL
     OR p_ttl_seconds IS NULL OR p_ttl_seconds NOT BETWEEN 1 AND 900 THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;

  SELECT * INTO eff FROM ctx.production_effective_actor(
    'production.gateway.camera', 1::smallint, p_endpoint_id, NULL, NULL, 'camera'
  ) LIMIT 1;
  IF eff.actor_id IS NULL THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;

  IF eff.principal_kind = 'user' THEN
    has_cam := EXISTS (
      SELECT 1 FROM ctx.production_effective_actor(
        'printers.camera', 1::smallint, NULL, NULL, NULL, NULL
      )
    );
  ELSE
    SELECT EXISTS (
      SELECT 1
        FROM identity.service_account s
        JOIN policy.role_grant g ON g.role_id = s.role_id
       WHERE s.id = eff.principal_id
         AND g.level >= 1
         AND (
           (g.scope = 'function' AND g.name = 'printers.camera')
           OR (g.scope = 'section' AND g.name = 'printers')
         )
    ) INTO has_cam;
  END IF;
  IF NOT has_cam THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;

  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint_id AND owner_id = eff.actor_id;
  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;
  IF NOT ep.enabled THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;

  exp_at := now_at + make_interval(secs => p_ttl_seconds);
  INSERT INTO production.gateway_media_ticket(
    ticket_hash, endpoint_id, endpoint_revision, principal_kind, principal_id, owner_id, issued_at, expires_at
  ) VALUES (
    p_hash, p_endpoint_id, ep.revision, eff.principal_kind, eff.principal_id, eff.actor_id, now_at, exp_at
  );

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'endpoint_id', p_endpoint_id,
    'endpoint_revision', ep.revision,
    'expires_at', exp_at
  );
EXCEPTION WHEN unique_violation THEN
  RETURN jsonb_build_object('outcome', 'conflict');
WHEN check_violation THEN
  RETURN jsonb_build_object('outcome', 'invalid');
END $$;
REVOKE ALL ON FUNCTION api.production_issue_media_ticket(bytea, uuid, integer) FROM PUBLIC;

CREATE FUNCTION api.production_revoke_media_tickets(
  p_endpoint_id uuid,
  p_principal_id text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  admin_actor text := ctx.production_endpoint_admin_actor();
  eff record;
  owner_scope text;
  revoked_count integer := 0;
BEGIN
  IF admin_actor IS NOT NULL THEN
    owner_scope := admin_actor;
  ELSE
    SELECT * INTO eff FROM ctx.production_effective_actor(
      'production.gateway.camera', 1::smallint, p_endpoint_id, NULL, NULL, 'camera'
    ) LIMIT 1;
    IF eff.actor_id IS NULL THEN
      RETURN jsonb_build_object('outcome', 'denied');
    END IF;
    owner_scope := eff.actor_id;
  END IF;

  UPDATE production.gateway_media_ticket
     SET revoked_at = clock_timestamp()
   WHERE revoked_at IS NULL
     AND (owner_scope IS NULL OR owner_id = owner_scope OR ctx.production_visible(owner_id))
     AND (p_endpoint_id IS NULL OR endpoint_id = p_endpoint_id)
     AND (p_principal_id IS NULL OR principal_id = p_principal_id);

  GET DIAGNOSTICS revoked_count = ROW_COUNT;
  RETURN jsonb_build_object('outcome', 'ok', 'revoked_count', revoked_count);
END $$;
REVOKE ALL ON FUNCTION api.production_revoke_media_tickets(uuid, text) FROM PUBLIC;

CREATE FUNCTION api.production_companion_context(
  p_epoch uuid,
  p_project text,
  p_destination text,
  p_key uuid,
  p_payload jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  eff record;
  ctrl production.control%ROWTYPE;
  prior production.admission_context%ROWTYPE;
  digest text;
  target_gen bigint;
  ctx_id uuid;
  now_at timestamptz := clock_timestamp();
  proj text := coalesce(p_project, '');
BEGIN
  IF p_epoch IS NULL OR p_key IS NULL OR p_destination IS NULL THEN
    RETURN jsonb_build_object('outcome', 'submission_reconciliation_required');
  END IF;
  SELECT * INTO eff FROM ctx.production_effective_actor(
    'production.jobs.submit', 2::smallint, NULL, proj, NULL, 'submit'
  ) LIMIT 1;
  IF eff.actor_id IS NULL OR NOT ctx.production_gateway_scope_destination(eff.actor_id, proj, p_destination) THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;

  SELECT * INTO ctrl FROM production.control WHERE singleton FOR UPDATE;
  IF NOT ctrl.admission_open OR ctrl.recovery_hold OR ctrl.admission_epoch IS DISTINCT FROM p_epoch THEN
    RETURN jsonb_build_object('outcome', 'submission_reconciliation_required');
  END IF;

  digest := production.job_fingerprint(p_payload, proj, p_destination);
  SELECT CASE WHEN proj = '' AND p_destination = 'hub' THEN 0::bigint
    ELSE (
      SELECT CASE WHEN count(DISTINCT target.kind) = 1
        AND bool_and(coalesce(profile.owner_id = eff.actor_id AND coalesce(profile.project_id, '') = proj, false))
        THEN max(target.generation) END
      FROM production.endpoint_target_revision target
      JOIN production.printer_profile profile
        ON (target.kind = 'physical' AND target.target_id = profile.printer_id)
        OR (target.kind = 'pool' AND target.target_id = profile.pool_id)
      WHERE target.target_id = p_destination
    )
  END
  INTO target_gen;
  IF target_gen IS NULL THEN
    RETURN jsonb_build_object('outcome', 'submission_reconciliation_required');
  END IF;

  SELECT * INTO prior
    FROM production.admission_context
   WHERE owner_id = eff.actor_id
     AND project_key = proj
     AND operation = 'submit'
     AND submission_key = p_key
   ORDER BY issued_at
   LIMIT 1;
  IF FOUND THEN
    IF prior.request_digest <> digest THEN
      RETURN jsonb_build_object('outcome', 'conflict');
    END IF;
    IF prior.origin_epoch = p_epoch
       AND prior.expires_at > now_at
       AND prior.target_generation = target_gen THEN
      RETURN jsonb_build_object(
        'outcome', 'ok',
        'admission_context_id', prior.context_id,
        'admission_epoch', prior.origin_epoch,
        'idempotency_key', p_key
      );
    END IF;
    RETURN jsonb_build_object('outcome', 'submission_reconciliation_required', 'reconciliation_id', prior.context_id);
  END IF;

  ctx_id := gen_random_uuid();
  INSERT INTO production.admission_context(
    context_id, owner_id, project_key, operation, destination,
    target_generation, origin_epoch, submission_key, request_digest,
    normalization_version, issued_at, expires_at
  ) VALUES (
    ctx_id, eff.actor_id, proj, 'submit', p_destination,
    target_gen, p_epoch, p_key, digest,
    2, now_at, now_at + interval '30 days'
  );

  -- For service_account principals, note_scope_submission trigger skips insertion because
  -- ctx.production_submit_actor() requires ctx.kind()='user'; record scope resolution explicitly.
  INSERT INTO production.scope_context_resolution(context_id, owner_id, project_key, submission_key)
  VALUES (ctx_id, eff.actor_id, proj, p_key)
  ON CONFLICT (context_id) DO NOTHING;

  RETURN jsonb_build_object(
    'outcome', 'ok',
    'admission_context_id', ctx_id,
    'admission_epoch', p_epoch,
    'idempotency_key', p_key
  );
END $$;
REVOKE ALL ON FUNCTION api.production_companion_context(uuid, text, text, uuid, jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_companion_submit(
  p_context uuid,
  p_live uuid,
  p_claimed uuid,
  p_project text,
  p_destination text,
  p_key uuid,
  p_payload jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  eff record;
  ctrl production.control%ROWTYPE;
  finger text;
  archive production.submission_archive%ROWTYPE;
  existing_receipt production.idempotency_receipt%ROWTYPE;
  ctx_row production.admission_context%ROWTYPE;
  res_row production.scope_context_resolution%ROWTYPE;
  ref production.artifact_reference%ROWTYPE;
  j uuid;
  rid uuid;
  unit jsonb;
  n integer := 0;
  i integer;
  ident uuid;
  captured timestamptz;
  target text;
  aid uuid;
  target_gen bigint;
  proj text := coalesce(p_project, '');
BEGIN
  SELECT * INTO eff FROM ctx.production_effective_actor(
    'production.jobs.submit', 2::smallint, NULL, proj, NULL, 'submit'
  ) LIMIT 1;
  IF eff.actor_id IS NULL OR NOT ctx.production_gateway_scope_destination(eff.actor_id, proj, p_destination) THEN
    RETURN jsonb_build_object('outcome', 'denied');
  END IF;

  SELECT * INTO ctrl FROM production.control WHERE singleton FOR UPDATE;
  finger := production.job_fingerprint(p_payload, proj, p_destination);

  SELECT * INTO archive
    FROM production.submission_archive
   WHERE owner_id = eff.actor_id AND project_key = proj AND submission_key = p_key;
  IF FOUND THEN
    IF archive.request_digest <> finger THEN
      RETURN jsonb_build_object('outcome', 'conflict');
    END IF;
    RETURN jsonb_build_object(
      'outcome', 'existing',
      'receipt_id', archive.receipt_id,
      'job_id', archive.job_id,
      'recovery_state', archive.recovery_state
    );
  END IF;

  SELECT * INTO existing_receipt
    FROM production.idempotency_receipt
   WHERE owner_id = eff.actor_id AND project_key = proj AND operation = 'submit' AND submission_key = p_key;
  IF FOUND THEN
    IF existing_receipt.request_digest <> finger THEN
      RETURN jsonb_build_object('outcome', 'conflict');
    END IF;
    RETURN jsonb_build_object(
      'outcome', 'existing',
      'receipt_id', existing_receipt.receipt_id,
      'job_id', existing_receipt.job_id,
      'recovery_state', existing_receipt.original_outcome
    );
  END IF;

  SELECT * INTO ctx_row
    FROM production.admission_context
   WHERE context_id = p_context AND owner_id = eff.actor_id AND project_key = proj AND operation = 'submit';
  SELECT * INTO res_row
    FROM production.scope_context_resolution
   WHERE context_id = p_context AND owner_id = eff.actor_id AND project_key = proj AND submission_key = p_key;

  IF ctx_row.context_id IS NULL OR res_row.context_id IS NULL OR res_row.submitted_job IS NOT NULL
     OR ctx_row.submission_key IS DISTINCT FROM p_key
     OR ctx_row.destination IS DISTINCT FROM p_destination THEN
    RETURN jsonb_strip_nulls(jsonb_build_object(
      'outcome', 'submission_reconciliation_required',
      'reconciliation_id', coalesce(ctx_row.context_id, production.submission_question_id(eff.actor_id, proj, p_key))
    ));
  END IF;

  IF ctx_row.request_digest <> finger THEN
    RETURN jsonb_build_object('outcome', 'conflict');
  END IF;

  SELECT CASE WHEN proj = '' AND p_destination = 'hub' THEN 0::bigint
    ELSE (
      SELECT CASE WHEN count(DISTINCT target.kind) = 1
        AND bool_and(coalesce(profile.owner_id = eff.actor_id AND coalesce(profile.project_id, '') = proj, false))
        THEN max(target.generation) END
      FROM production.endpoint_target_revision target
      JOIN production.printer_profile profile
        ON (target.kind = 'physical' AND target.target_id = profile.printer_id)
        OR (target.kind = 'pool' AND target.target_id = profile.pool_id)
      WHERE target.target_id = p_destination
    )
  END
  INTO target_gen;

  IF p_live IS NULL OR p_claimed IS NULL OR p_live IS DISTINCT FROM p_claimed
     OR NOT ctrl.admission_open OR ctrl.recovery_hold OR ctrl.admission_epoch IS DISTINCT FROM p_live
     OR ctx_row.origin_epoch IS DISTINCT FROM p_live
     OR ctx_row.expires_at <= clock_timestamp()
     OR ctx_row.target_generation IS DISTINCT FROM target_gen THEN
    RETURN jsonb_strip_nulls(jsonb_build_object(
      'outcome', 'submission_reconciliation_required',
      'reconciliation_id', ctx_row.context_id
    ));
  END IF;

  IF p_payload->>'schema_version' IS DISTINCT FROM '2'
     OR jsonb_typeof(p_payload->'plates') IS DISTINCT FROM 'array'
     OR jsonb_array_length(p_payload->'plates') NOT BETWEEN 1 AND 100
     OR pg_column_size(p_payload) > 131072 THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;

  BEGIN
    aid := (p_payload->>'artifact_id')::uuid;
  EXCEPTION WHEN invalid_text_representation THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END;
  IF aid IS NULL THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  SELECT * INTO ref
    FROM production.artifact_reference
   WHERE artifact_id = aid AND owner_id = eff.actor_id AND project_key = proj AND parser_manifest IS NOT NULL
   ORDER BY reference_id
   LIMIT 1;
  IF NOT FOUND THEN
    RETURN jsonb_build_object('outcome', 'not_found');
  END IF;

  FOR unit IN SELECT value FROM jsonb_array_elements(p_payload->'plates') LOOP
    IF jsonb_typeof(unit->'copies') IS DISTINCT FROM 'number' OR (unit->>'copies') !~ '^[1-9][0-9]{0,2}$'
       OR jsonb_typeof(unit->'plate_index') IS DISTINCT FROM 'number' OR (unit->>'plate_index') !~ '^[1-9][0-9]{0,3}$'
       OR (unit ? 'expected_quantity' AND (unit->>'expected_quantity') !~ '^[1-9][0-9]{0,3}$') THEN
      RETURN jsonb_build_object('outcome', 'invalid');
    END IF;
    n := n + (unit->>'copies')::int;
  END LOOP;
  IF n > 100 THEN
    RETURN jsonb_build_object('outcome', 'invalid');
  END IF;

  captured := clock_timestamp();
  INSERT INTO production.job(artifact_id, owner_id, project_key, request_payload, request_digest, reference_id, destination)
  VALUES (aid, eff.actor_id, proj, p_payload, finger, ref.reference_id, p_destination)
  RETURNING job_id INTO j;

  INSERT INTO production.idempotency_receipt(
    owner_id, project_key, operation, submission_key, origin_epoch, context_id,
    request_digest, job_id, original_outcome, recorded_at, retain_until
  ) VALUES (
    eff.actor_id, proj, 'submit', p_key, p_live, p_context,
    finger, j, 'held', captured, captured + interval '13 months'
  )
  RETURNING receipt_id INTO rid;

  n := 0;
  target := CASE WHEN production.job_preflight(j) THEN 'awaiting_approval' ELSE 'held' END;
  FOR unit IN SELECT value FROM jsonb_array_elements(p_payload->'plates') LOOP
    FOR i IN 1..(unit->>'copies')::int LOOP
      INSERT INTO production.plate(job_id, artifact_id, owner_id, project_key, ordinal, source_index, expected_quantity)
      VALUES (j, aid, eff.actor_id, proj, n, (unit->>'plate_index')::int, coalesce((unit->>'expected_quantity')::int, 1))
      RETURNING plate_id INTO ident;
      n := n + 1;
      PERFORM production.move_plate(ident, 'validating', eff.actor_id, ARRAY['admission_valid', 'current_actor_authorized'], to_jsonb(p_context));
      PERFORM production.move_plate(ident, target, eff.actor_id,
        CASE WHEN target = 'held' THEN ARRAY['preflight_blocker_recorded']
             ELSE ARRAY['preflight_valid', 'approval_required'] END,
        to_jsonb(ref.reference_id));
    END LOOP;
  END LOOP;

  INSERT INTO production.private_event(kind, owner_id, project_id, occurred_at, source, source_key, payload)
  VALUES ('job.held', eff.actor_id, nullif(proj, ''), captured, 'job_admission', rid::text, jsonb_build_object('job_id', j, 'state', target));

  RETURN jsonb_build_object(
    'outcome', 'created',
    'job_id', j,
    'revision', 1,
    'receipt_id', rid,
    'approval_required', true,
    'counts', jsonb_build_object(target, n),
    'state', target,
    'recovery_state', 'held'
  );
END $$;
REVOKE ALL ON FUNCTION api.production_companion_submit(uuid, uuid, uuid, text, text, uuid, jsonb) FROM PUBLIC;

CREATE FUNCTION api.production_gateway_enqueue_command(
  p_endpoint_id uuid,
  p_attempt uuid,
  p_action text,
  p_attempt_revision bigint,
  p_operation uuid,
  p_epoch uuid,
  p_readiness uuid,
  p_circuit uuid,
  p_circuit_revision bigint,
  p_config_revision bigint
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  eff record;
  req_grant text;
  has_exec boolean := false;
  ep production.gateway_endpoint%ROWTYPE;
  a production.attempt%ROWTYPE;
  pl production.plate%ROWTYPE;
  j production.job%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  claim production.execution_claim%ROWTYPE;
  existing_cmd production.command_intent%ROWTYPE;
  cmd_id uuid;
  evt_id uuid;
  now_at timestamptz;
BEGIN
  IF p_action NOT IN ('stage', 'start', 'resume', 'pause', 'cancel') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF p_endpoint_id IS NULL OR p_attempt IS NULL OR p_attempt_revision IS NULL OR p_operation IS NULL OR p_epoch IS NULL THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  SELECT * INTO eff FROM ctx.production_effective_actor(
    'production.gateway.control', 2::smallint, p_endpoint_id, NULL, NULL, 'control'
  ) LIMIT 1;
  IF eff.actor_id IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  req_grant := CASE p_action
    WHEN 'stage' THEN 'production.execution.stage'
    WHEN 'start' THEN 'production.execution.start'
    WHEN 'resume' THEN 'production.execution.start'
    WHEN 'pause' THEN 'production.execution.pause_cancel'
    WHEN 'cancel' THEN 'production.execution.pause_cancel'
  END;
  IF eff.principal_kind = 'user' THEN
    has_exec := EXISTS (
      SELECT 1 FROM ctx.production_effective_actor(
        req_grant, 2::smallint, NULL, NULL, NULL, NULL
      )
    );
  ELSE
    SELECT EXISTS (
      SELECT 1
        FROM identity.service_account s
        JOIN policy.function f ON f.canonical_key = req_grant
        JOIN policy.role_grant g ON g.name = f.name AND g.scope = 'function' AND g.role_id = s.role_id
       WHERE s.id = eff.principal_id
         AND g.level >= 2
    ) INTO has_exec;
  END IF;
  IF NOT has_exec THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  PERFORM 1 FROM production.control
    WHERE singleton AND NOT recovery_hold AND admission_epoch = p_epoch
      AND (admission_open OR p_action IN ('pause', 'cancel'))
    FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}'::jsonb;
  END IF;

  SELECT * INTO a FROM production.attempt WHERE attempt_id = p_attempt FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT * INTO pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;

  SELECT * INTO ep FROM production.gateway_endpoint WHERE endpoint_id = p_endpoint_id;
  IF NOT FOUND OR (ep.owner_id IS DISTINCT FROM eff.actor_id AND NOT ctx.production_visible(ep.owner_id)) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF NOT ep.enabled THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF ep.owner_id IS DISTINCT FROM a.owner_id THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF ep.kind = 'physical' THEN
    IF NOT EXISTS (
      SELECT 1 FROM production.endpoint_binding eb
       WHERE eb.endpoint_id = ep.physical_binding_id
         AND eb.printer_id = a.printer_id
    ) THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  ELSIF ep.kind = 'pool' THEN
    IF pr.pool_id IS DISTINCT FROM ep.pool_id THEN
      RETURN '{"outcome":"denied"}'::jsonb;
    END IF;
  ELSE
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF NOT ctx.production_gateway_scope_match(a.owner_id, nullif(a.project_key, ''), pr.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF eff.principal_kind = 'service_account' AND NOT EXISTS (
    SELECT 1
      FROM production.gateway_client_binding b
     WHERE b.service_account_id = eff.principal_id
       AND b.enabled
       AND b.revoked_at IS NULL
       AND (cardinality(b.allowed_projects) = 0 OR a.project_key = ANY(b.allowed_projects))
  ) THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  SELECT * INTO existing_cmd FROM production.command_intent WHERE operation_key = p_operation;
  IF FOUND THEN
    IF existing_cmd.attempt_id = p_attempt AND existing_cmd.action = p_action THEN
      RETURN jsonb_build_object(
        'outcome', 'existing',
        'command_id', existing_cmd.command_id,
        'state', existing_cmd.state,
        'revision', existing_cmd.revision
      );
    END IF;
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  PERFORM production.lock_manual_guards(
    CASE WHEN p_circuit IS NOT NULL THEN ARRAY[p_circuit] ELSE '{}'::uuid[] END,
    ARRAY[a.printer_id], a.plate_id, p_attempt, '[]'::jsonb, NULL
  );
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = p_attempt;
  IF a.revision IS DISTINCT FROM p_attempt_revision THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  SELECT * INTO STRICT pl FROM production.plate WHERE plate_id = a.plate_id;
  SELECT * INTO STRICT j FROM production.job WHERE job_id = pl.job_id;
  SELECT * INTO pg FROM production.printer_guard WHERE printer_id = a.printer_id;
  now_at := clock_timestamp();

  SELECT * INTO claim FROM production.execution_claim
    WHERE attempt_id = p_attempt AND state = 'active' AND lease_until > now_at;
  IF NOT FOUND THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF EXISTS (
    SELECT 1 FROM production.command_intent
    WHERE attempt_id = p_attempt AND state IN ('pending', 'claimed', 'send_admitted', 'acknowledged', 'uncertain')
  ) THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;
  IF p_action IN ('stage', 'start', 'resume') AND production.artifact_blob_held(a.artifact_id) THEN
    RETURN '{"outcome":"held","reason_code":"missing_blob"}'::jsonb;
  END IF;
  IF j.recovery_held OR j.recovery_disposition = 'already_fulfilled' THEN
    RETURN '{"outcome":"held","reason_code":"recovery_hold"}'::jsonb;
  END IF;

  IF p_action = 'stage' THEN
    IF a.state <> 'not_started' OR a.no_start_proven OR pl.state <> 'assigned' OR coalesce(pg.maintenance_locked, false) THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'start' THEN
    IF a.state <> 'staged' OR pl.state <> 'assigned' OR coalesce(pg.maintenance_locked, false) OR p_readiness IS NULL THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM production.readiness r
      WHERE r.readiness_id = p_readiness AND r.plate_id = a.plate_id AND r.printer_id = a.printer_id
        AND r.invalidated_at IS NULL AND r.consumed_at IS NULL AND r.expires_at > now_at AND r.checklist IS NOT NULL
    ) THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'pause' THEN
    IF pl.state <> 'executing' OR a.state <> 'running' THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'cancel' THEN
    IF pl.state <> 'executing' OR a.state NOT IN ('running', 'paused') THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  ELSIF p_action = 'resume' THEN
    IF pl.state <> 'executing' OR a.state <> 'paused' OR coalesce(pg.maintenance_locked, false) THEN
      RETURN '{"outcome":"conflict"}'::jsonb;
    END IF;
  END IF;

  cmd_id := gen_random_uuid();
  evt_id := gen_random_uuid();
  INSERT INTO production.private_event(event_id, kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES (evt_id, 'command.queued', a.owner_id, nullif(a.project_key, ''), pr.pool_id, a.printer_id, now_at,
      'gateway_dispatch', cmd_id::text,
      jsonb_build_object('command_id', cmd_id, 'attempt_id', p_attempt, 'action', p_action, 'actor_id', eff.actor_id, 'endpoint_id', p_endpoint_id));
  INSERT INTO production.command_intent(
    command_id, attempt_id, owner_id, project_key, actor_id, claim_id, claim_generation,
    operation_key, action, state, event_id, created_at
  ) VALUES (
    cmd_id, p_attempt, a.owner_id, a.project_key, eff.actor_id, claim.claim_id, claim.generation,
    p_operation, p_action, 'pending', evt_id, now_at
  );
  INSERT INTO production.command_outbox(
    command_id, delivery_epoch, lease_generation, readiness_id, observation_id, confirm_intervention,
    expected_circuit_id, expected_circuit_revision, expected_configuration_revision
  ) VALUES (
    cmd_id, p_epoch, 0, p_readiness, NULL, (p_action = 'resume'),
    p_circuit, p_circuit_revision, p_config_revision
  );
  RETURN jsonb_build_object('outcome', 'ok', 'command_id', cmd_id, 'state', 'pending', 'revision', 1);
END $$;
REVOKE ALL ON FUNCTION api.production_gateway_enqueue_command(uuid, uuid, text, bigint, uuid, uuid, uuid, uuid, bigint, bigint) FROM PUBLIC;
