-- kind: expand
-- The owner installs catalogue definitions and explicit overrides before the new
-- authorization surfaces can open. The stored key never appears in the public API.
ALTER TABLE policy.role_grant DISABLE TRIGGER role_grant_builtin_immutable;
WITH defaults(canonical,operator_level,viewer_level) AS (VALUES
  ('production.fleet.view',1,1),
  ('production.fleet.configure',0,0),
  ('production.circuits.manage',0,0),
  ('production.fleet.ready',2,0),
  ('production.jobs.view',1,1),
  ('production.jobs.submit',2,0),
  ('production.jobs.approve',0,0),
  ('production.jobs.manage',2,0),
  ('production.submissions.reconcile',0,0),
  ('production.artifacts.download',1,0),
  ('production.assignment.manage',2,0),
  ('production.rules.view',1,0),
  ('production.rules.publish',0,0),
  ('production.execution.stage',2,0),
  ('production.execution.start',0,0),
  ('production.execution.pause_cancel',2,0),
  ('production.execution.reconcile',0,0),
  ('production.automation.arm',0,0),
  ('production.automation.disarm',2,0),
  ('production.reservations.view',1,0),
  ('production.reservations.resolve',0,0),
  ('production.analytics.view',1,1),
  ('production.analytics.export',0,0),
  ('production.meters.manage',0,0),
  ('production.maintenance.manage',0,0),
  ('production.quality.record',2,0),
  ('production.settings.manage',0,0),
  ('production.rules.simulate',2,0),
  ('production.jobs.manage_all',0,0),
  ('production.events.view',1,1),
  ('production.meters.view',1,1),
  ('production.gateway.status',1,1),
  ('production.gateway.submit',2,0),
  ('production.gateway.control',0,0),
  ('production.gateway.camera',0,0),
  ('production.gateway.manage',0,0)
), functions AS (
  INSERT INTO policy.function(name,section,canonical_key)
  SELECT 'production.' || split_part(canonical,'.',2) || '__' || split_part(canonical,'.',3),
         'production',canonical FROM defaults RETURNING name,canonical_key
)
INSERT INTO policy.role_grant(role_id,scope,name,level)
  SELECT r.id,'function',f.name,CASE WHEN r.builtin AND NOT r.device THEN
    CASE r.id WHEN 'administrator' THEN 2 WHEN 'operator' THEN d.operator_level WHEN 'viewer' THEN d.viewer_level ELSE 0 END
    ELSE 0 END
  FROM policy.role r CROSS JOIN functions f JOIN defaults d ON d.canonical=f.canonical_key
  ON CONFLICT (role_id,scope,name) DO UPDATE SET level=EXCLUDED.level;
ALTER TABLE policy.role_grant ENABLE TRIGGER role_grant_builtin_immutable;

CREATE TABLE production.artifact (
  artifact_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (owner_id ~ '^usr_[0-9a-z]{1,32}$'),
  byte_length bigint NOT NULL CHECK (byte_length>=0),
  digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (artifact_id,owner_id)
);
CREATE TABLE production.job (
  job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id text NOT NULL CHECK (owner_id ~ '^usr_[0-9a-z]{1,32}$'),
  artifact_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (artifact_id,owner_id) REFERENCES production.artifact(artifact_id,owner_id)
);
CREATE INDEX production_owner_jobs ON production.job(owner_id,created_at,job_id);

CREATE TABLE production.artifact_access (
  access_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  actor_id text NOT NULL,
  artifact_id uuid NOT NULL REFERENCES production.artifact(artifact_id),
  opened_at timestamptz NOT NULL DEFAULT now()
);

-- Resource identity is derived only from the sealed principal. Project or pool
-- labels do not imply membership. Initial cross-owner visibility is explicit.
GRANT SELECT ON production.artifact TO sw_ctx;
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET ROLE sw_ctx;
CREATE OR REPLACE FUNCTION ctx._has_p(p text[], p_fn text, p_level smallint) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN split_part(p_fn,'.',1)='production' THEN coalesce((
    SELECT g.level >= p_level FROM policy.function f
    JOIN policy.role_grant g ON g.name=f.name AND g.scope='function' AND g.role_id=p[4]
    WHERE f.canonical_key=p_fn AND p[2]='user'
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

CREATE FUNCTION ctx.production_manage_all() RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.kind()='user' AND ctx.has('production.jobs.manage_all',2::smallint)
    AND ctx._floor_ok_p(ctx._get(),'manager',false)
$$;
REVOKE ALL ON FUNCTION ctx.production_manage_all() FROM PUBLIC;
CREATE FUNCTION ctx.production_visible(resource_owner text) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT coalesce(ctx.kind()='user' AND ctx.user_id() IS NOT NULL AND
    (ctx.user_id()=resource_owner OR ctx.production_manage_all()),false)
$$;
CREATE FUNCTION ctx.production_download_actor(resource_owner text) RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.user_id() WHERE ctx.production_visible(resource_owner)
    AND ctx.has('production.artifacts.download',1::smallint)
$$;
CREATE FUNCTION ctx.production_may_download(p_id uuid) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS (SELECT 1 FROM production.artifact a WHERE a.artifact_id=p_id
    AND ctx.production_download_actor(a.owner_id) IS NOT NULL)
$$;
CREATE FUNCTION ctx.production_page_tag(p_position bigint) RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT encode(ctx._mac(convert_to(jsonb_build_array('production-events-v1',ctx.user_id(),epoch,
    ctx.production_manage_all(),p_position)::text,'UTF8')),'hex')
    FROM (SELECT ctx.production_event_epoch() AS epoch) active
    WHERE epoch IS NOT NULL AND ctx.kind()='user' AND p_position>=0
$$;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- Only an authorized download can obtain the protected storage reference. A
-- successful call and its private receipt commit together, before opening bytes.
CREATE FUNCTION api.production_open_artifact(p_id uuid) RETURNS TABLE(digest text,byte_length bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE a production.artifact%ROWTYPE; actor text;
BEGIN
  SELECT * INTO a FROM production.artifact t WHERE t.artifact_id=p_id
    AND ctx.production_download_actor(t.owner_id) IS NOT NULL;
  IF NOT FOUND THEN RETURN; END IF;
  actor := ctx.production_download_actor(a.owner_id);
  INSERT INTO production.artifact_access(actor_id,artifact_id) VALUES (actor,p_id);
  RETURN QUERY SELECT a.digest,a.byte_length;
END $$;
REVOKE ALL ON FUNCTION api.production_open_artifact(uuid) FROM PUBLIC;
