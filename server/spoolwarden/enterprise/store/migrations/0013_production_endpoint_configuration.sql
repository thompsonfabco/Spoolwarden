-- kind: expand
-- The earlier physical binding remains the reviewed association for physical endpoints.
CREATE TABLE production.gateway_endpoint (
  endpoint_id uuid PRIMARY KEY,
  owner_id text NOT NULL,
  slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$'
    AND slug !~ '^xn--' AND slug NOT IN ('localhost','local','admin','api','hub','gateway','printer','printers',
      'www','mail','ftp','mqtt','wpad','autodiscover','spoolman','spoolwarden')),
  display_name text NOT NULL CHECK (length(btrim(display_name)) BETWEEN 1 AND 80 AND display_name !~ '[[:cntrl:]]'),
  kind text NOT NULL CHECK (kind IN ('physical','pool')),
  physical_binding_id uuid REFERENCES production.endpoint_binding(endpoint_id),
  pool_id text CHECK (length(pool_id) BETWEEN 1 AND 160),
  binding_digest text CHECK (binding_digest ~ '^[0-9a-f]{64}$'),
  revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
  enabled boolean NOT NULL DEFAULT false,
  CHECK ((kind='physical' AND physical_binding_id IS NOT NULL AND physical_binding_id=endpoint_id AND pool_id IS NULL)
      OR (kind='pool' AND physical_binding_id IS NULL AND pool_id IS NOT NULL))
);
-- Upgrades preserve stable IDs; legacy entries require a new review before any exposure.
UPDATE production.endpoint_binding SET enabled=false WHERE enabled;
INSERT INTO production.gateway_endpoint(endpoint_id,owner_id,slug,display_name,kind,physical_binding_id,revision)
SELECT endpoint_id,owner_id,'ep-'||endpoint_id::text,'Endpoint '||endpoint_id::text,'physical',endpoint_id,revision
FROM production.endpoint_binding;

-- Per-target generations survive loss of the last pool member and rollback with the profile change.
CREATE TABLE production.endpoint_target_revision (
  kind text NOT NULL CHECK (kind IN ('physical','pool')),
  target_id text NOT NULL,
  generation bigint NOT NULL CHECK (generation>0),
  PRIMARY KEY(kind,target_id)
);
CREATE FUNCTION production.invalidate_endpoint_reviews() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
  old_printer text; old_pool text; new_printer text; new_pool text;
BEGIN
  IF TG_OP='UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN RETURN NULL; END IF;
  IF TG_OP<>'INSERT' THEN old_printer := OLD.printer_id; old_pool := OLD.pool_id; END IF;
  IF TG_OP<>'DELETE' THEN new_printer := NEW.printer_id; new_pool := NEW.pool_id; END IF;
  INSERT INTO production.endpoint_target_revision AS versions(kind,target_id,generation)
    SELECT DISTINCT k,t,1 FROM (VALUES ('physical',old_printer),('physical',new_printer),
      ('pool',old_pool),('pool',new_pool)) targets(k,t) WHERE t IS NOT NULL ORDER BY k,t
    ON CONFLICT(kind,target_id) DO UPDATE SET generation=versions.generation+1;
  WITH invalidated AS (
    UPDATE production.gateway_endpoint e SET enabled=false,binding_digest=NULL,revision=e.revision+1
      WHERE (e.binding_digest IS NOT NULL OR e.enabled)
        AND (e.pool_id IN (old_pool,new_pool) OR EXISTS (SELECT 1 FROM production.endpoint_binding b
          WHERE b.endpoint_id=e.physical_binding_id AND b.printer_id IN (old_printer,new_printer)))
      RETURNING e.physical_binding_id,e.revision
  )
  UPDATE production.endpoint_binding b SET enabled=false,revision=i.revision FROM invalidated i
    WHERE b.endpoint_id=i.physical_binding_id;
  RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION production.invalidate_endpoint_reviews() FROM PUBLIC;
CREATE TRIGGER invalidate_endpoint_reviews AFTER INSERT OR UPDATE OR DELETE ON production.printer_profile
  FOR EACH ROW EXECUTE FUNCTION production.invalidate_endpoint_reviews();

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_endpoint_admin_actor() RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  WITH latest AS (SELECT xmlparse(document document) AS doc FROM policy.document ORDER BY version DESC LIMIT 1),
  requirements AS (
    SELECT coalesce(overrides.aal,1) AS aal,
           least(coalesce(nullif(((xpath('/enterprise-policy/sessions/@root_op_max_age_s',
             doc))[1]::text)::int,0),900), overrides.age_s, nullif(((xpath('/enterprise-policy/step_up/@admin_max_age_s',
             doc))[1]::text)::int,0)) AS age_s
      FROM latest LEFT JOIN LATERAL (
        SELECT rule.aal,nullif(rule.max_age,0) AS age_s
          FROM XMLTABLE('/enterprise-policy/step_up/function[@name="production.gateway.manage"]'
            PASSING doc COLUMNS aal integer PATH '@aal', max_age integer PATH '@max_age_s', level text PATH '@level') rule
         WHERE rule.level IS NULL OR rule.level='RW'
         ORDER BY rule.level NULLS LAST LIMIT 1
      ) overrides ON true
  )
  SELECT ctx.user_id() FROM requirements JOIN auth.session s ON s.id=(ctx._get())[6]
    WHERE ctx.kind()='user' AND ctx.has('production.gateway.manage',2::smallint)
      AND ctx._floor_ok_p(ctx._get(),'admin_function',false) AND s.aal>=requirements.aal
      AND s.auth_time BETWEEN statement_timestamp()-make_interval(secs=>requirements.age_s) AND statement_timestamp()
$$;
REVOKE ALL ON FUNCTION ctx.production_endpoint_admin_actor() FROM PUBLIC;
CREATE FUNCTION ctx._production_endpoint_digest(p_kind text,p_target text,p_owner text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN count(*)>0 AND bool_and(owner_id=p_owner AND config_digest IS NOT NULL)
    THEN encode(ctx._mac(convert_to(jsonb_build_array('gateway-endpoint-binding-v1',p_kind,p_target,
       (SELECT event_epoch FROM production.control WHERE singleton),
       coalesce((SELECT generation FROM production.endpoint_target_revision
         WHERE kind=p_kind AND target_id=p_target),0),
       jsonb_agg(jsonb_build_array(printer_id,registry_generation,revision,config_digest) ORDER BY printer_id)
       )::text,'UTF8')),'hex') END
  FROM production.printer_profile WHERE (p_kind='physical' AND printer_id=p_target)
    OR (p_kind='pool' AND pool_id=p_target)
$$;
REVOKE ALL ON FUNCTION ctx._production_endpoint_digest(text,text,text) FROM PUBLIC;
CREATE FUNCTION ctx.production_endpoint_review(p_kind text,p_target text) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx._production_endpoint_digest(p_kind,p_target,ctx.user_id()) WHERE ctx.production_endpoint_admin_actor() IS NOT NULL
$$;
REVOKE ALL ON FUNCTION ctx.production_endpoint_review(text,text) FROM PUBLIC;
CREATE FUNCTION ctx.production_endpoint_state(p_id uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN e.binding_digest IS NULL OR e.binding_digest IS DISTINCT FROM
    ctx._production_endpoint_digest(e.kind,coalesce(b.printer_id,e.pool_id),e.owner_id) THEN 'unreviewed'
    WHEN e.enabled AND (e.kind='pool' OR b.enabled) THEN 'enabled' ELSE 'disabled' END
  FROM production.gateway_endpoint e LEFT JOIN production.endpoint_binding b
    ON b.endpoint_id=e.physical_binding_id AND b.owner_id=e.owner_id AND b.revision=e.revision
  WHERE e.endpoint_id=p_id AND e.owner_id=ctx.user_id() AND ctx.kind()='user'
    AND ctx.has('production.gateway.status',1::smallint) AND ctx.has('production.fleet.view',1::smallint)
    AND ctx.has('printers.manage',1::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_endpoint_state(uuid) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- Each write requires the digest returned by a fresh review of this owner's current profile(s).
CREATE FUNCTION api.production_configure_endpoint(p_id uuid,p_revision bigint,p_slug text,p_display text,
  p_kind text,p_target text,p_digest text) RETURNS TABLE(outcome text,id uuid,binding_revision bigint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
  actor text := ctx.production_endpoint_admin_actor();
  prior production.gateway_endpoint%ROWTYPE;
  new_id uuid := coalesce(p_id,gen_random_uuid());
  new_revision bigint := 1;
BEGIN
  IF actor IS NULL THEN RETURN QUERY SELECT 'denied',NULL::uuid,NULL::bigint; RETURN; END IF;
  -- Serialize this uncommon registration/review with profile edits, including new pool members.
  LOCK TABLE production.printer_profile IN SHARE MODE;
  IF p_id IS NOT NULL THEN
    SELECT * INTO prior FROM production.gateway_endpoint e WHERE e.endpoint_id=p_id AND e.owner_id=actor FOR UPDATE;
    IF NOT FOUND THEN RETURN QUERY SELECT 'missing',NULL::uuid,NULL::bigint; RETURN; END IF;
    IF p_revision IS DISTINCT FROM prior.revision THEN RETURN QUERY SELECT 'review',NULL::uuid,NULL::bigint; RETURN; END IF;
    new_revision := prior.revision+1;
  END IF;
  IF p_id IS NOT NULL AND p_slug IS NULL AND p_display IS NULL AND p_kind IS NULL AND p_target IS NULL AND p_digest IS NULL THEN
    UPDATE production.gateway_endpoint SET enabled=false,revision=new_revision WHERE endpoint_id=p_id;
    UPDATE production.endpoint_binding SET enabled=false,revision=new_revision WHERE endpoint_id=p_id;
    RETURN QUERY SELECT 'ok',p_id,new_revision; RETURN;
  END IF;
  IF p_id IS NOT NULL THEN
    p_slug := coalesce(p_slug,prior.slug);
    p_display := coalesce(p_display,prior.display_name);
    IF p_kind IS NULL AND p_target IS NULL THEN
      p_kind := prior.kind;
      p_target := coalesce(prior.pool_id,(SELECT b.printer_id FROM production.endpoint_binding b
        WHERE b.endpoint_id=prior.physical_binding_id AND b.owner_id=actor));
      p_digest := coalesce(p_digest,prior.binding_digest);
    END IF;
  END IF;
  IF p_slug IS NULL OR p_display IS NULL OR p_kind IS NULL OR p_kind NOT IN ('physical','pool')
     OR p_target IS NULL OR length(p_target) NOT BETWEEN 1 AND 160 OR p_digest IS NULL
     OR p_digest IS DISTINCT FROM ctx.production_endpoint_review(p_kind,p_target) THEN
    RETURN QUERY SELECT 'review',NULL::uuid,NULL::bigint; RETURN;
  END IF;
  IF p_kind='physical' THEN
    INSERT INTO production.endpoint_binding(endpoint_id,printer_id,owner_id,revision,enabled)
      VALUES(new_id,p_target,actor,new_revision,false) ON CONFLICT(endpoint_id) DO UPDATE
      SET printer_id=excluded.printer_id,revision=excluded.revision,enabled=false;
  END IF;
  INSERT INTO production.gateway_endpoint(endpoint_id,owner_id,slug,display_name,kind,physical_binding_id,
    pool_id,binding_digest,revision,enabled) VALUES(new_id,actor,p_slug,p_display,p_kind,
    CASE WHEN p_kind='physical' THEN new_id END, CASE WHEN p_kind='pool' THEN p_target END,p_digest,new_revision,false)
    ON CONFLICT(endpoint_id) DO UPDATE SET slug=excluded.slug,display_name=excluded.display_name,kind=excluded.kind,
    physical_binding_id=excluded.physical_binding_id,pool_id=excluded.pool_id,binding_digest=excluded.binding_digest,
    revision=excluded.revision,enabled=false;
  IF p_kind='pool' THEN DELETE FROM production.endpoint_binding WHERE endpoint_id=new_id; END IF;
  RETURN QUERY SELECT 'ok',new_id,new_revision;
EXCEPTION WHEN unique_violation OR check_violation OR foreign_key_violation THEN
  RETURN QUERY SELECT 'invalid',NULL::uuid,NULL::bigint;
END $$;
REVOKE ALL ON FUNCTION api.production_configure_endpoint(uuid,bigint,text,text,text,text,text) FROM PUBLIC;
