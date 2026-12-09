-- kind: expand
-- Only explicit policy provisioning can create a deployment or its mappings. No existing roles imply membership.
CREATE TABLE production.scope_deployment (
  singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), enabled boolean NOT NULL,
  revision bigint NOT NULL DEFAULT 1 CHECK(revision>0)
);
CREATE TABLE production.scope_domain (
  department_key text NOT NULL CHECK(length(department_key) BETWEEN 1 AND 160),
  site_key text NOT NULL CHECK(length(site_key) BETWEEN 1 AND 160),
  project_scope text NOT NULL CHECK(length(project_scope) BETWEEN 1 AND 160),
  PRIMARY KEY(department_key,site_key,project_scope)
);
CREATE TABLE production.scope_project_map (
  owner_id text NOT NULL REFERENCES identity.app_user(id) ON DELETE CASCADE,
  project_key text NOT NULL CHECK(length(project_key)<=160),department_key text NOT NULL,site_key text NOT NULL,project_scope text NOT NULL,
  PRIMARY KEY(owner_id,project_key),
  FOREIGN KEY(department_key,site_key,project_scope) REFERENCES production.scope_domain
);
CREATE TABLE production.scope_pool_map (
  owner_id text NOT NULL,project_key text NOT NULL,pool_id text NOT NULL CHECK(length(pool_id) BETWEEN 1 AND 160),
  pool_scope text NOT NULL CHECK(length(pool_scope) BETWEEN 1 AND 160),PRIMARY KEY(owner_id,project_key,pool_id),
  FOREIGN KEY(owner_id,project_key) REFERENCES production.scope_project_map ON DELETE CASCADE
);
CREATE TABLE production.scope_membership (
  user_id text NOT NULL REFERENCES identity.app_user(id) ON DELETE CASCADE,department_key text NOT NULL,site_key text NOT NULL,
  project_scope text NOT NULL,pool_scope text NOT NULL DEFAULT '' CHECK(length(pool_scope)<=160),
  PRIMARY KEY(user_id,department_key,site_key,project_scope,pool_scope),
  FOREIGN KEY(department_key,site_key,project_scope) REFERENCES production.scope_domain
);
CREATE FUNCTION production.advance_scope_revision() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN UPDATE production.scope_deployment SET revision=revision+1 WHERE singleton; RETURN NULL; END $$;
REVOKE ALL ON FUNCTION production.advance_scope_revision() FROM PUBLIC;
CREATE TRIGGER scope_domain_revision AFTER INSERT OR UPDATE OR DELETE ON production.scope_domain
  FOR EACH STATEMENT EXECUTE FUNCTION production.advance_scope_revision();
CREATE TRIGGER scope_project_revision AFTER INSERT OR UPDATE OR DELETE ON production.scope_project_map
  FOR EACH STATEMENT EXECUTE FUNCTION production.advance_scope_revision();
CREATE TRIGGER scope_pool_revision AFTER INSERT OR UPDATE OR DELETE ON production.scope_pool_map
  FOR EACH STATEMENT EXECUTE FUNCTION production.advance_scope_revision();
CREATE TRIGGER scope_member_revision AFTER INSERT OR UPDATE OR DELETE ON production.scope_membership
  FOR EACH STATEMENT EXECUTE FUNCTION production.advance_scope_revision();
ALTER TABLE production.private_event ADD COLUMN scope_pool_key text GENERATED ALWAYS AS (coalesce(pool_id,'')) STORED;
CREATE INDEX private_event_scope_cursor
  ON production.private_event(owner_id,scope_project_key,scope_pool_key,event_epoch,stream_sequence);

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
-- 0 preserves the original policies or sealed maintenance context. 1 requires current explicit memberships.
-- 2 denies all scoped access. Dropping a grant never implicitly grants a role or promotes a peer to owner.
CREATE FUNCTION ctx.production_scope_mode() RETURNS integer LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
DECLARE active boolean; k text;
BEGIN
  SELECT enabled INTO active FROM production.scope_deployment WHERE singleton;
  IF NOT FOUND THEN RETURN 0; END IF;
  k:=ctx.kind();
  IF k='user' THEN RETURN CASE WHEN active THEN 1 ELSE 2 END; END IF;
  IF k='task' OR pg_has_role(session_user,'sw_owner','MEMBER') THEN RETURN 0; END IF;
  RETURN 2;
END $$;

CREATE FUNCTION ctx.production_scope_match(p_owner text,p_project text,p_pool text) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode();
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  IF NOT coalesce(ctx.production_visible(p_owner),false) THEN RETURN false; END IF;
  RETURN EXISTS(SELECT 1 FROM production.scope_project_map m JOIN production.scope_membership person
    USING(department_key,site_key,project_scope) WHERE m.owner_id=p_owner AND m.project_key=coalesce(p_project,'')
    AND person.user_id=ctx.user_id() AND person.pool_scope='' AND (p_pool IS NULL OR EXISTS
      (SELECT 1 FROM production.scope_pool_map pm JOIN production.scope_membership member
        ON member.pool_scope=pm.pool_scope AND member.department_key=m.department_key AND member.site_key=m.site_key
        AND member.project_scope=m.project_scope AND member.user_id=person.user_id
        WHERE pm.owner_id=m.owner_id AND pm.project_key=m.project_key AND pm.pool_id=p_pool)));
END $$;

CREATE FUNCTION ctx.production_scope_printer(p_owner text,p_printer text) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode();
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  RETURN EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.printer_id=p_printer AND (p_owner IS NULL OR p.owner_id=p_owner)
    AND ctx.production_scope_match(p.owner_id,p.project_id,p.pool_id));
END $$;

CREATE FUNCTION ctx.production_scope_destination(p_owner text,p_project text,p_target text) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode();
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  RETURN ctx.production_scope_match(p_owner,p_project,NULL) AND (p_target IS NULL OR p_target='hub'
    OR EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.owner_id=p_owner AND p.printer_id=p_target
      AND coalesce(p.project_id,'')=coalesce(p_project,'') AND ctx.production_scope_match(p_owner,p_project,p.pool_id))
    OR (ctx.production_scope_match(p_owner,p_project,p_target) AND api.production_pool_complete(p_owner,p_project,p_target)));
END $$;

CREATE FUNCTION ctx.production_scope_related(p_kind text,p_id uuid) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode();
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  -- The corresponding table policies apply inside this definer too. Parent direction is acyclic.
  CASE p_kind
  WHEN 'job' THEN RETURN EXISTS(SELECT 1 FROM production.job WHERE job_id=p_id);
  WHEN 'plate' THEN RETURN EXISTS(SELECT 1 FROM production.plate WHERE plate_id=p_id);
  WHEN 'attempt' THEN RETURN EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id=p_id);
  WHEN 'command' THEN RETURN EXISTS(SELECT 1 FROM production.command_intent WHERE command_id=p_id);
  WHEN 'artifact' THEN RETURN EXISTS(SELECT 1 FROM production.artifact WHERE artifact_id=p_id);
  WHEN 'receipt' THEN RETURN EXISTS(SELECT 1 FROM production.idempotency_receipt WHERE receipt_id=p_id);
  WHEN 'context' THEN RETURN EXISTS(SELECT 1 FROM production.admission_context WHERE context_id=p_id);
  WHEN 'question' THEN RETURN EXISTS(SELECT 1 FROM production.submission_question WHERE question_id=p_id);
  WHEN 'binding' THEN RETURN EXISTS(SELECT 1 FROM production.endpoint_binding WHERE endpoint_id=p_id);
  ELSE RETURN false;
  END CASE;
END $$;

CREATE FUNCTION ctx.production_scope_endpoint(p_owner text,p_kind text,p_binding uuid,p_pool text) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode();
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  IF p_kind='physical' THEN RETURN ctx.production_scope_related('binding',p_binding); END IF;
  IF p_kind<>'pool' OR p_pool IS NULL THEN RETURN false; END IF;
  -- A pool endpoint has no project key. Every explicit project mapping for that pool must match.
  RETURN api.production_pool_complete(p_owner,NULL,p_pool) AND (SELECT coalesce(bool_and(ctx.production_scope_match(p_owner,project_key,p_pool)),false)
    FROM production.scope_pool_map WHERE owner_id=p_owner AND pool_id=p_pool);
END $$;

CREATE FUNCTION ctx.production_scope_event(p_owner text,p_project text,p_pool text,p_printer text,p_source text,p_payload jsonb)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode(); subject uuid;
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  IF NOT ctx.production_scope_match(p_owner,p_project,p_pool)
    OR (p_printer IS NOT NULL AND NOT ctx.production_scope_printer(p_owner,p_printer)) THEN RETURN false; END IF;
  -- Historic producers did not all copy a printer or pool into the event. Resolve the typed durable subject
  -- under the same restrictions as its detail route; an absent, malformed or removed subject conveys no access.
  IF p_source='configuration_drift' AND p_payload->>'reason'='station_configuration_drift' THEN
    -- The signed station collector has no attempt between jobs. Match its exact evidence shape and enrollment scope.
    RETURN coalesce(p_payload ?& ARRAY['reason','event_epoch','enrollment','registration_generation','profile_revision',
                  'approved_configuration_digest','observed_configuration_digest']
      AND (p_payload - ARRAY['reason','event_epoch','enrollment','registration_generation','profile_revision',
                  'approved_configuration_digest','observed_configuration_digest'])='{}'::jsonb
      AND p_payload->>'event_epoch'=ctx.production_event_epoch()::text
      AND jsonb_typeof(p_payload->'enrollment')='number' AND p_payload->>'enrollment' ~ '^[0-9]+$'
      AND jsonb_typeof(p_payload->'registration_generation')='number' AND p_payload->>'registration_generation' ~ '^[0-9]+$'
      AND jsonb_typeof(p_payload->'profile_revision')='number' AND p_payload->>'profile_revision' ~ '^[1-9][0-9]*$'
      AND jsonb_typeof(p_payload->'approved_configuration_digest')='string'
      AND p_payload->>'approved_configuration_digest' ~ '^[0-9a-f]{64}$'
      AND jsonb_typeof(p_payload->'observed_configuration_digest')='string'
      AND p_payload->>'observed_configuration_digest' ~ '^[0-9a-f]{64}$'
      AND p_payload->>'approved_configuration_digest'<>p_payload->>'observed_configuration_digest'
      AND EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.printer_id=p_printer AND p.owner_id=p_owner
        AND coalesce(p.project_id,'')=coalesce(p_project,'') AND p.pool_id IS NOT DISTINCT FROM p_pool),false);
  END IF;
  CASE p_source
  WHEN 'job_admission' THEN
    subject:=(p_payload->>'job_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.job WHERE job_id=subject AND owner_id=p_owner AND project_key=coalesce(p_project,''));
  WHEN 'job_plate' THEN
    subject:=(p_payload->>'plate_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.plate WHERE plate_id=subject AND owner_id=p_owner AND project_key=coalesce(p_project,''));
  WHEN 'manual_inspection','manual_prepare','run_observation','work_withdrawal','configuration_drift','managed_usage' THEN
    subject:=(p_payload->>'attempt_id')::uuid;
    RETURN EXISTS(SELECT 1 FROM production.attempt WHERE attempt_id=subject AND owner_id=p_owner AND project_key=coalesce(p_project,''));
  ELSE RETURN p_printer IS NOT NULL OR p_pool IS NOT NULL;
  END CASE;
EXCEPTION WHEN invalid_text_representation THEN RETURN false;
END $$;
REVOKE ALL ON FUNCTION ctx.production_scope_event(text,text,text,text,text,jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION ctx.production_page_tag(p_position bigint) RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT encode(ctx._mac(convert_to(jsonb_build_array('production-events-v2',ctx.user_id(),epoch,
    ctx.production_manage_all(),(SELECT jsonb_build_array(enabled,revision) FROM production.scope_deployment WHERE singleton),
    p_position)::text,'UTF8')),'hex') FROM (SELECT ctx.production_event_epoch() AS epoch) active
    WHERE epoch IS NOT NULL AND ctx.kind()='user' AND p_position>=0
$$;
REVOKE ALL ON FUNCTION ctx.production_scope_mode(),ctx.production_scope_match(text,text,text),
  ctx.production_scope_printer(text,text),ctx.production_scope_destination(text,text,text),
  ctx.production_scope_related(text,uuid),ctx.production_scope_endpoint(text,text,uuid,text) FROM PUBLIC;
-- Only the view owner can seal or open a private scan position. A fresh random nonce
-- masks the fixed-width position even at rest. Independent MAC domains authenticate the whole cursor.
CREATE FUNCTION ctx.production_event_cursor(p_scope text,p_nonce text,p_value bigint,p_open boolean)
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN p_open THEN
    (p_value # ('x'||left(encode(ctx._mac(convert_to('pm-window-pad/'||p_scope||'/'||p_nonce,'UTF8')),'hex'),16))::bit(64)::bigint)::text
    ELSE encode(ctx._mac(convert_to('pm-window-tag/'||p_scope||'/'||p_nonce||'/'||p_value::text,'UTF8')),'hex') END
$$;
REVOKE ALL ON FUNCTION ctx.production_event_cursor(text,text,bigint,boolean) FROM PUBLIC;
CREATE FUNCTION ctx.production_event_tip() RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT last_sequence FROM production.control WHERE singleton AND event_epoch=ctx.production_event_epoch()
$$;
REVOKE ALL ON FUNCTION ctx.production_event_tip() FROM PUBLIC;
CREATE FUNCTION ctx.production_scope_event_slices()
RETURNS TABLE(owner_id text,project_key text,pool_key text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT DISTINCT m.owner_id,m.project_key,''::text
  FROM production.scope_project_map m
  JOIN production.scope_membership person USING(department_key,site_key,project_scope)
  WHERE ctx.production_scope_mode()=1
    AND person.user_id=ctx.user_id() AND person.pool_scope=''
    AND (ctx.production_visible(NULL) OR m.owner_id=ctx.user_id())
  UNION ALL
  SELECT DISTINCT pm.owner_id,pm.project_key,pm.pool_id
  FROM production.scope_pool_map pm
  JOIN production.scope_project_map m ON m.owner_id=pm.owner_id AND m.project_key=pm.project_key
  JOIN production.scope_membership person
    ON person.department_key=m.department_key AND person.site_key=m.site_key
   AND person.project_scope=m.project_scope AND person.user_id=ctx.user_id() AND person.pool_scope=''
  JOIN production.scope_membership member
    ON member.department_key=m.department_key AND member.site_key=m.site_key
   AND member.project_scope=m.project_scope AND member.user_id=person.user_id AND member.pool_scope=pm.pool_scope
  WHERE ctx.production_scope_mode()=1
    AND (ctx.production_visible(NULL) OR pm.owner_id=ctx.user_id())
$$;
REVOKE ALL ON FUNCTION ctx.production_scope_event_slices() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_scope_event_slices() TO sw_views;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
-- Fixed non-login definer aggregates across the complete physical pool and capacity inventory.
-- Only the yes/no outcome is callable by other restricted definers.
GRANT USAGE ON SCHEMA production TO sw_api;
GRANT CREATE ON SCHEMA api TO sw_api;
SET LOCAL ROLE sw_api;
CREATE FUNCTION api.production_pool_complete(p_owner text,p_project text,p_pool text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT coalesce(bool_and(p.owner_id=p_owner AND (p_project IS NULL OR coalesce(p.project_id,'')=p_project)
      AND ctx.production_scope_match(p.owner_id,p.project_id,p.pool_id)),false)
  FROM production.printer_profile p WHERE p.pool_id=p_pool
$$;
CREATE FUNCTION api.production_job_complete(p_job uuid,p_owner text,p_project text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE ctx.production_scope_mode() WHEN 0 THEN true WHEN 1 THEN NOT EXISTS(
    SELECT 1 FROM production.plate pl JOIN production.attempt a ON a.plate_id=pl.plate_id
    LEFT JOIN production.printer_profile pr ON pr.printer_id=a.printer_id
    WHERE pl.job_id=p_job AND (pr.printer_id IS NULL OR pr.owner_id<>p_owner
      OR coalesce(pr.project_id,'')<>p_project OR NOT ctx.production_scope_match(pr.owner_id,pr.project_id,pr.pool_id)))
    ELSE false END
$$;
REVOKE ALL ON FUNCTION api.production_job_complete(uuid,text,text) FROM PUBLIC;
CREATE FUNCTION api.production_upload_capacity(p_actor text,p_project text,p_size bigint,p_free bigint) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  WITH target AS (SELECT department_key,site_key,project_scope FROM production.scope_project_map
      WHERE owner_id=p_actor AND project_key=p_project),
  inputs AS (
    SELECT owner_id,project_key,byte_length,true AS reserved FROM production.upload_session
      WHERE state IN ('open','verified') AND expires_at>clock_timestamp()
    UNION ALL SELECT owner_id,project_key,byte_length,false FROM production.artifact
  ), totals AS (
    SELECT count(*) FILTER(WHERE reserved AND i.owner_id=p_actor) AS parallel,
      coalesce(sum(byte_length) FILTER(WHERE i.owner_id=p_actor),0) AS own,
      coalesce(sum(byte_length) FILTER(WHERE CASE WHEN ctx.production_scope_mode()=0 THEN i.project_key=p_project
        ELSE EXISTS(SELECT 1 FROM target t JOIN production.scope_project_map m USING(department_key,site_key,project_scope)
          WHERE m.owner_id=i.owner_id AND m.project_key=i.project_key) END),0) AS project,
      coalesce(sum(byte_length) FILTER(WHERE reserved),0) AS reserved FROM inputs i)
  SELECT parallel<4 AND own+p_size<=4294967296
    AND (p_project='' OR project+p_size<=17179869184) AND p_free IS NOT NULL AND p_free-reserved-p_size>=67108864
  FROM totals
$$;
REVOKE ALL ON FUNCTION api.production_pool_complete(text,text,text),api.production_upload_capacity(text,text,bigint,bigint) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA api FROM sw_api;

CREATE OR REPLACE FUNCTION api.production_upload_create(p_size bigint,p_digest text,p_filename text,p_project text,p_free bigint)
RETURNS TABLE(result text,id uuid) LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text:=ctx.production_submit_actor();
BEGIN
  IF actor IS NULL OR p_project IS NULL OR NOT ctx.production_scope_match(actor,p_project,NULL)
    OR (p_project<>'' AND NOT EXISTS(SELECT 1 FROM production.printer_profile WHERE owner_id=actor AND project_id=p_project))
    OR NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND NOT recovery_hold) THEN RETURN; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:artifact-reservations',0));
  IF NOT api.production_upload_capacity(actor,p_project,p_size,p_free) THEN
    RETURN QUERY SELECT 'quota',NULL::uuid; RETURN;
  END IF;
  RETURN QUERY INSERT INTO production.upload_session(owner_id,project_key,filename,digest,byte_length)
    VALUES(actor,p_project,p_filename,p_digest,p_size) RETURNING 'open'::text,upload_id;
END $$;



CREATE OR REPLACE FUNCTION api.production_submit_job(p_context uuid,p_live uuid,p_claimed uuid,p_project text,p_destination text,
  p_key uuid,p_payload jsonb) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text:=ctx.production_submit_actor(); finger text; status record; ref production.artifact_reference%ROWTYPE;
  j uuid; rid uuid; unit jsonb; n integer:=0; i integer; ident uuid; captured timestamptz; target text; aid uuid; archive production.submission_archive%ROWTYPE;
BEGIN
  IF actor IS NULL OR NOT ctx.production_scope_destination(actor,p_project,p_destination) THEN
    RETURN jsonb_build_object('outcome','denied');
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  finger:=production.job_fingerprint(p_payload,p_project,p_destination);
  SELECT * INTO archive FROM production.submission_archive WHERE owner_id=actor AND project_key=p_project AND submission_key=p_key;
  IF FOUND THEN
    IF archive.request_digest<>finger THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
    RETURN jsonb_build_object('outcome','existing','receipt_id',archive.receipt_id,'job_id',archive.job_id,
      'recovery_state',archive.recovery_state);
  END IF;
  SELECT * INTO status FROM ctx.production_submission_status(p_context,
    CASE WHEN p_live=p_claimed THEN p_live END,p_project,p_destination,p_key,finger);
  IF status.outcome='existing' THEN RETURN jsonb_build_object('outcome','existing','receipt_id',status.receipt,
    'job_id',status.job,'recovery_state',status.recovery_state); END IF;
  IF status.outcome='conflict' THEN RETURN jsonb_build_object('outcome','conflict'); END IF;
  IF status.outcome IS DISTINCT FROM 'eligible' OR NOT EXISTS(SELECT 1 FROM production.admission_context
    WHERE context_id=p_context AND expires_at>clock_timestamp()) THEN
    RETURN jsonb_strip_nulls(jsonb_build_object('outcome','submission_reconciliation_required','reconciliation_id',
      coalesce((SELECT context_id FROM production.admission_context WHERE context_id=p_context AND owner_id=actor AND project_key=p_project),
        production.submission_question_id(actor,p_project,p_key))));
  END IF;
  IF p_payload->>'schema_version' IS DISTINCT FROM '2' OR jsonb_typeof(p_payload->'plates') IS DISTINCT FROM 'array'
    OR jsonb_array_length(p_payload->'plates') NOT BETWEEN 1 AND 100 OR pg_column_size(p_payload)>131072
    THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  aid:=(p_payload->>'artifact_id')::uuid;
  SELECT * INTO ref FROM production.artifact_reference WHERE artifact_id=aid AND owner_id=actor AND project_key=p_project
    AND parser_manifest IS NOT NULL ORDER BY reference_id LIMIT 1;
  IF NOT FOUND THEN RETURN jsonb_build_object('outcome','not_found'); END IF;
  FOR unit IN SELECT value FROM jsonb_array_elements(p_payload->'plates') LOOP
    IF jsonb_typeof(unit->'copies') IS DISTINCT FROM 'number' OR (unit->>'copies') !~ '^[1-9][0-9]{0,2}$'
      OR jsonb_typeof(unit->'plate_index') IS DISTINCT FROM 'number' OR (unit->>'plate_index') !~ '^[1-9][0-9]{0,3}$'
      OR (unit ? 'expected_quantity' AND (unit->>'expected_quantity') !~ '^[1-9][0-9]{0,3}$')
      THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
    n:=n+(unit->>'copies')::int;
  END LOOP;
  IF n>100 THEN RETURN jsonb_build_object('outcome','invalid'); END IF;
  captured:=clock_timestamp();
  INSERT INTO production.job(artifact_id,owner_id,project_key,request_payload,request_digest,reference_id,destination)
    VALUES(aid,actor,p_project,p_payload,finger,ref.reference_id,p_destination) RETURNING job_id INTO j;
  INSERT INTO production.idempotency_receipt(owner_id,project_key,operation,submission_key,origin_epoch,context_id,
    request_digest,job_id,original_outcome,recorded_at,retain_until) VALUES(actor,p_project,'submit',p_key,p_live,
    p_context,finger,j,'held',captured,captured+interval '13 months') RETURNING receipt_id INTO rid;
  n:=0;
  -- Even inert artifacts require an independent reviewer. Executable/unqualified artifacts remain held.
  target:=CASE WHEN production.job_preflight(j) THEN 'awaiting_approval' ELSE 'held' END;
  FOR unit IN SELECT value FROM jsonb_array_elements(p_payload->'plates') LOOP
    FOR i IN 1..(unit->>'copies')::int LOOP
      INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,source_index,expected_quantity)
        VALUES(j,aid,actor,p_project,n,(unit->>'plate_index')::int,coalesce((unit->>'expected_quantity')::int,1))
        RETURNING plate_id INTO ident;
      n:=n+1;
      PERFORM production.move_plate(ident,'validating',actor,ARRAY['admission_valid','current_actor_authorized'],to_jsonb(p_context));
      PERFORM production.move_plate(ident,target,actor,CASE WHEN target='held' THEN ARRAY['preflight_blocker_recorded']
        ELSE ARRAY['preflight_valid','approval_required'] END,to_jsonb(ref.reference_id));
    END LOOP;
  END LOOP;
  INSERT INTO production.private_event(kind,owner_id,project_id,occurred_at,source,source_key,payload)
    VALUES('job.held',actor,nullif(p_project,''),captured,'job_admission',rid::text,jsonb_build_object('job_id',j,'state',target));
  RETURN jsonb_build_object('outcome','created','job_id',j,'revision',1,'receipt_id',rid,'approval_required',true,
    'counts',jsonb_build_object(target,n),'state',target,'recovery_state','held');
END $$;
REVOKE ALL ON FUNCTION api.production_submit_job(uuid,uuid,uuid,text,text,uuid,jsonb) FROM PUBLIC;

-- Prospective evidence only. Do not rewrite historical receipts, contexts or their immutability triggers.
CREATE TABLE production.scope_context_resolution (
  context_id uuid PRIMARY KEY REFERENCES production.admission_context(context_id) DEFERRABLE INITIALLY DEFERRED,
  owner_id text NOT NULL,project_key text NOT NULL,submission_key uuid NOT NULL,
  submitted_job uuid,UNIQUE(owner_id,project_key,submission_key),
  FOREIGN KEY(submitted_job,owner_id,project_key) REFERENCES production.job(job_id,owner_id,project_key)
);
CREATE FUNCTION production.note_scope_submission() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_TABLE_NAME='admission_context' THEN
    -- Restore, retention and migrations cannot turn an ambiguous old context into a fresh unused context.
    IF ctx.production_submit_actor()=NEW.owner_id THEN
      INSERT INTO production.scope_context_resolution(context_id,owner_id,project_key,submission_key)
        VALUES(NEW.context_id,NEW.owner_id,NEW.project_key,NEW.submission_key);
    END IF;
  ELSE
    UPDATE production.scope_context_resolution SET submitted_job=NEW.job_id
      WHERE context_id=NEW.context_id AND (owner_id,project_key,submission_key)=(NEW.owner_id,NEW.project_key,NEW.submission_key)
        AND submitted_job IS NULL;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.note_scope_submission() FROM PUBLIC;
CREATE TRIGGER scope_context_issue BEFORE INSERT ON production.admission_context
  FOR EACH ROW EXECUTE FUNCTION production.note_scope_submission();
CREATE TRIGGER scope_submitted_receipt AFTER INSERT ON production.idempotency_receipt
  FOR EACH ROW EXECUTE FUNCTION production.note_scope_submission();

CREATE FUNCTION production.scope_context_access(p_context uuid,p_owner text,p_project text,p_key uuid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE mode integer:=ctx.production_scope_mode(); linked uuid;
BEGIN
  IF mode<>1 THEN RETURN mode=0; END IF;
  SELECT r.submitted_job INTO linked FROM production.scope_context_resolution r
    WHERE (r.owner_id,r.project_key,r.submission_key)=(p_owner,p_project,p_key)
      AND (p_context IS NULL OR r.context_id=p_context);
  IF NOT FOUND THEN RETURN false; END IF;
  RETURN linked IS NULL OR ctx.production_scope_related('job',linked);
END $$;
REVOKE ALL ON FUNCTION production.scope_context_access(uuid,text,text,uuid) FROM PUBLIC;

-- The existing view owner applies the same forced row policies; raw positions never leave this function.
GRANT USAGE,CREATE ON SCHEMA v_self TO sw_views;
SET LOCAL ROLE sw_views;
CREATE FUNCTION v_self.production_event_page(p_cursor text,p_limit integer,p_epoch uuid)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE active uuid:=ctx.production_event_epoch(); visible bigint:=0; base bigint:=0; scope text;
  nonce text; masked bigint; parts text[]; item record; page jsonb:='[]'; next_pos bigint;
  mode integer:=ctx.production_scope_mode(); all_owners boolean:=ctx.production_visible(NULL); owner_key text:=ctx.user_id();
BEGIN
  IF active IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 200 OR p_epoch IS DISTINCT FROM active AND p_epoch IS NOT NULL THEN
    RETURN jsonb_build_object('outcome','reset');
  END IF;
  IF p_cursor IS NOT NULL THEN
    IF length(p_cursor)>140 THEN RETURN jsonb_build_object('outcome','reset'); END IF;
    parts:=regexp_match(p_cursor,'^(0|[1-9][0-9]{0,18})[.]([0-9a-f]{32})([0-9a-f]{16})([0-9a-f]{64})$');
    IF parts IS NULL OR parts[1]::numeric>9223372036854775807 THEN RETURN jsonb_build_object('outcome','reset'); END IF;
    visible:=parts[1]::bigint; scope:=ctx.production_page_tag(visible); masked:=('x'||parts[3])::bit(64)::bigint;
    IF scope IS NULL OR parts[4] IS DISTINCT FROM ctx.production_event_cursor(scope,parts[2],masked,false) THEN
      RETURN jsonb_build_object('outcome','reset');
    END IF;
    base:=ctx.production_event_cursor(scope,parts[2],masked,true)::bigint;
  END IF;
  -- In the default deployment an owner (or an authorized manager) has one completely visible indexed
  -- stream. In scoped mode, keyset-page across only the caller's authorized slices so foreign events
  -- never consume a page or advance an empty poll cursor.
  next_pos:=base;
  IF mode=0 AND NOT all_owners THEN
    FOR item IN
      SELECT e.event_id,e.kind,e.occurred_at,e.payload,e.stream_sequence
      FROM production.private_event e
      WHERE e.owner_id=owner_key AND e.event_epoch=active AND e.stream_sequence>base
      ORDER BY e.stream_sequence LIMIT p_limit
    LOOP
      next_pos:=item.stream_sequence; visible:=visible+1;
      page:=page||jsonb_build_array(jsonb_build_object('id',item.event_id,'kind',item.kind,'at',item.occurred_at,'data',item.payload));
    END LOOP;
  ELSIF mode=0 AND all_owners THEN
    FOR item IN
      SELECT e.event_id,e.kind,e.occurred_at,e.payload,e.stream_sequence
      FROM production.private_event e
      WHERE e.event_epoch=active AND e.stream_sequence>base
      ORDER BY e.stream_sequence LIMIT p_limit
    LOOP
      next_pos:=item.stream_sequence; visible:=visible+1;
      page:=page||jsonb_build_array(jsonb_build_object('id',item.event_id,'kind',item.kind,'at',item.occurred_at,'data',item.payload));
    END LOOP;
  ELSIF mode=1 THEN
    FOR item IN
      SELECT e.event_id,e.kind,e.occurred_at,e.payload,e.stream_sequence
      FROM ctx.production_scope_event_slices() s
      CROSS JOIN LATERAL (
        SELECT p.event_id,p.kind,p.occurred_at,p.payload,p.stream_sequence
        FROM production.private_event p
        WHERE p.owner_id=s.owner_id
          AND p.scope_project_key=s.project_key
          AND p.scope_pool_key=s.pool_key
          AND p.event_epoch=active
          AND p.stream_sequence>base
        ORDER BY p.stream_sequence
        LIMIT p_limit
      ) e
      ORDER BY e.stream_sequence
      LIMIT p_limit
    LOOP
      next_pos:=item.stream_sequence; visible:=visible+1;
      page:=page||jsonb_build_array(jsonb_build_object('id',item.event_id,'kind',item.kind,'at',item.occurred_at,'data',item.payload));
    END LOOP;
  END IF;
  scope:=ctx.production_page_tag(visible);
  IF scope IS NULL THEN RETURN jsonb_build_object('outcome','denied'); END IF;
  nonce:=replace(gen_random_uuid()::text,'-','');
  masked:=ctx.production_event_cursor(scope,nonce,next_pos,true)::bigint;
  RETURN jsonb_build_object('outcome','ok','events',page,'cursor',visible::text||'.'||nonce||
    lpad(to_hex(masked),16,'0')||ctx.production_event_cursor(scope,nonce,masked,false));
END $$;
REVOKE ALL ON FUNCTION v_self.production_event_page(text,integer,uuid) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA v_self FROM sw_views;

-- Derive pool_id before scope_pool_key is stored for historic producers that omit pool_id.
CREATE OR REPLACE FUNCTION production.sequence_event() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
DECLARE dest text;
BEGIN
  UPDATE production.control SET last_sequence=last_sequence+1 WHERE singleton
    RETURNING event_epoch,last_sequence INTO STRICT NEW.event_epoch,NEW.stream_sequence;
  IF NEW.pool_id IS NULL THEN
    BEGIN
      IF NEW.printer_id IS NOT NULL THEN
        SELECT p.pool_id INTO NEW.pool_id FROM production.printer_profile p
          WHERE p.printer_id=NEW.printer_id AND p.owner_id=NEW.owner_id;
      ELSIF NEW.source='job_admission' AND NEW.payload ? 'job_id' THEN
        SELECT j.destination INTO dest FROM production.job j
          WHERE j.job_id=(NEW.payload->>'job_id')::uuid AND j.owner_id=NEW.owner_id;
        IF dest IS NOT NULL AND dest<>'hub' THEN
          SELECT p.pool_id INTO NEW.pool_id FROM production.printer_profile p
            WHERE p.printer_id=dest AND p.owner_id=NEW.owner_id;
          IF NOT FOUND THEN NEW.pool_id:=dest; END IF;
        END IF;
      ELSIF NEW.source='job_plate' AND NEW.payload ? 'plate_id' THEN
        IF NEW.payload ? 'attempt_id' THEN
          SELECT p.pool_id INTO NEW.pool_id FROM production.attempt a
            JOIN production.printer_profile p ON p.printer_id=a.printer_id AND p.owner_id=a.owner_id
            WHERE a.attempt_id=(NEW.payload->>'attempt_id')::uuid AND a.owner_id=NEW.owner_id;
        ELSE
          SELECT j.destination INTO dest FROM production.plate pl JOIN production.job j USING(job_id)
            WHERE pl.plate_id=(NEW.payload->>'plate_id')::uuid AND pl.owner_id=NEW.owner_id;
          IF dest IS NOT NULL AND dest<>'hub' THEN
            SELECT p.pool_id INTO NEW.pool_id FROM production.printer_profile p
              WHERE p.printer_id=dest AND p.owner_id=NEW.owner_id;
            IF NOT FOUND THEN NEW.pool_id:=dest; END IF;
          END IF;
        END IF;
      ELSIF NEW.source IN ('manual_inspection','manual_prepare','run_observation','work_withdrawal','configuration_drift','managed_usage')
        AND NEW.payload ? 'attempt_id' THEN
        SELECT p.pool_id INTO NEW.pool_id FROM production.attempt a
          JOIN production.printer_profile p ON p.printer_id=a.printer_id AND p.owner_id=a.owner_id
          WHERE a.attempt_id=(NEW.payload->>'attempt_id')::uuid AND a.owner_id=NEW.owner_id;
      END IF;
    EXCEPTION WHEN invalid_text_representation THEN NULL;
    END;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.sequence_event() FROM PUBLIC;
