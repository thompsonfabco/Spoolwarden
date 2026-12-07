-- kind: expand
ALTER TABLE production.artifact_reference ADD COLUMN parser_manifest jsonb;
CREATE TRIGGER artifact_content_immutable BEFORE UPDATE OR DELETE ON production.artifact
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();
CREATE TRIGGER artifact_reference_immutable BEFORE UPDATE OR DELETE ON production.artifact_reference
  FOR EACH ROW EXECUTE FUNCTION production.keep_manual_evidence();

-- Upload reservations and verifier attestations are machine-local temporary state, excluded from restores.
CREATE TABLE production.upload_session (
  upload_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),owner_id text NOT NULL,project_key text NOT NULL,
  filename text NOT NULL CHECK(length(filename) BETWEEN 1 AND 200),digest text NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
  byte_length bigint NOT NULL CHECK(byte_length BETWEEN 1 AND 536870912),
  received bigint NOT NULL DEFAULT 0 CHECK(received BETWEEN 0 AND byte_length),
  state text NOT NULL DEFAULT 'open' CHECK(state IN ('open','verified','finalized','cancelled','rejected')),
  expires_at timestamptz NOT NULL DEFAULT now()+interval '24 hours',next_sweep timestamptz NOT NULL DEFAULT '-infinity',
  parser_manifest jsonb,manifest_digest text,artifact_id uuid REFERENCES production.artifact(artifact_id)
);
CREATE INDEX production_upload_expiry ON production.upload_session(expires_at);
INSERT INTO ops.task(name) VALUES('production_artifact_seal');
INSERT INTO ops.task_grant(process,task) VALUES('service_w','production_artifact_seal');

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_submit_actor() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.user_id() WHERE ctx.kind()='user' AND ctx.has('production.jobs.submit',2::smallint)
$$;
REVOKE ALL ON FUNCTION ctx.production_submit_actor() FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

CREATE FUNCTION api.production_upload_create(p_size bigint,p_digest text,p_filename text,p_project text,p_free bigint)
RETURNS TABLE(result text,id uuid) LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text:=ctx.production_submit_actor(); own_bytes bigint; project_bytes bigint; reserved bigint; parallel_count bigint;
BEGIN
  IF actor IS NULL
    OR p_project IS NULL OR (p_project<>'' AND NOT EXISTS(SELECT 1 FROM production.printer_profile
      WHERE owner_id=actor AND project_id=p_project)) THEN RETURN; END IF;
  IF NOT EXISTS(SELECT 1 FROM production.control WHERE singleton AND NOT recovery_hold) THEN RETURN; END IF;
  -- Serialize the short reservation calculation across processes, including new principals with no existing rows.
  PERFORM pg_advisory_xact_lock(hashtextextended('production:artifact-reservations',0));
  SELECT count(*) FILTER(WHERE owner_id=actor),coalesce(sum(byte_length) FILTER(WHERE owner_id=actor),0),
    coalesce(sum(byte_length) FILTER(WHERE project_key=p_project),0),coalesce(sum(byte_length),0)
    INTO parallel_count,own_bytes,project_bytes,reserved FROM production.upload_session
    WHERE state IN ('open','verified') AND expires_at>clock_timestamp();
  SELECT own_bytes+coalesce(sum(byte_length) FILTER(WHERE owner_id=actor),0),
         project_bytes+coalesce(sum(byte_length) FILTER(WHERE project_key=p_project),0)
    INTO own_bytes,project_bytes FROM production.artifact WHERE owner_id=actor OR project_key=p_project;
  IF parallel_count>=4 OR own_bytes+p_size>4294967296 OR (p_project<>'' AND project_bytes+p_size>17179869184)
    OR p_free IS NULL OR p_free-reserved-p_size<67108864 THEN RETURN QUERY SELECT 'quota',NULL::uuid; RETURN; END IF;
  RETURN QUERY INSERT INTO production.upload_session(owner_id,project_key,filename,digest,byte_length)
    VALUES(actor,p_project,p_filename,p_digest,p_size) RETURNING 'open'::text,upload_id;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_create(bigint,text,text,text,bigint) FROM PUBLIC;

CREATE FUNCTION api.production_upload_lock(p_id uuid) RETURNS TABLE(filename text,digest text,byte_length bigint,
  received bigint,state text,artifact_id uuid,disposition text) LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT u.filename,u.digest,u.byte_length,u.received,u.state,u.artifact_id,u.parser_manifest->>'disposition' FROM production.upload_session u
    WHERE u.upload_id=p_id AND u.owner_id=ctx.production_submit_actor()
      AND (u.project_key='' OR EXISTS(SELECT 1 FROM production.printer_profile p WHERE p.owner_id=u.owner_id AND p.project_id=u.project_key))
      AND u.expires_at>clock_timestamp() AND EXISTS(SELECT 1 FROM production.control WHERE singleton AND NOT recovery_hold)
    FOR UPDATE OF u
$$;
REVOKE ALL ON FUNCTION api.production_upload_lock(uuid) FROM PUBLIC;
CREATE FUNCTION api.production_upload_guard(p_kind text,p_id uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE target record;
BEGIN
  IF ctx.production_submit_actor() IS NULL THEN RETURN false; END IF;
  IF p_kind='budget' AND p_id IS NULL THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('production:artifact-reservations',0));
    RETURN true;
  END IF;
  SELECT * INTO target FROM api.production_upload_lock(p_id);
  IF NOT FOUND THEN RETURN false; END IF;
  IF p_kind='scratch' AND target.state='open' AND target.received=0 THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('production:scratch:'||p_id::text,0));
  ELSIF p_kind='blob' AND target.state IN ('open','verified') AND target.received=target.byte_length THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('production:blob:'||target.digest,0));
  ELSE RETURN false; END IF;
  RETURN true;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_guard(text,uuid) FROM PUBLIC;
CREATE FUNCTION api.production_upload_advance(p_id uuid,p_offset bigint,p_count integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF NOT EXISTS(SELECT 1 FROM api.production_upload_lock(p_id)) THEN RETURN false; END IF;
  UPDATE production.upload_session SET received=received+p_count WHERE upload_id=p_id AND state='open'
    AND received=p_offset AND p_count BETWEEN 1 AND 1048576 AND received+p_count<=byte_length;
  RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_advance(uuid,bigint,integer) FROM PUBLIC;
CREATE FUNCTION api.production_upload_cancel(p_id uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF NOT EXISTS(SELECT 1 FROM api.production_upload_lock(p_id)) THEN RETURN false; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:artifact-reservations',0));
  UPDATE production.upload_session SET state='cancelled' WHERE upload_id=p_id AND state IN ('open','verified','cancelled');
  RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_cancel(uuid) FROM PUBLIC;

-- Only this sealed verifier can attest that the complete quarantined bytes passed hash and parser checks.
CREATE FUNCTION api.production_upload_verify(p_id uuid,p_digest text,p_manifest jsonb,p_hash text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN false; END IF;
  IF p_manifest IS NOT NULL AND (jsonb_typeof(p_manifest)<>'object' OR pg_column_size(p_manifest)>65536
    OR coalesce(p_manifest->>'disposition','') NOT IN ('held','validated') OR p_hash IS NULL OR p_hash !~ '^[0-9a-f]{64}$') THEN RETURN false; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:artifact-reservations',0));
  UPDATE production.upload_session SET state=CASE WHEN p_manifest IS NULL THEN 'rejected' ELSE 'verified' END,
    manifest_digest=p_hash,parser_manifest=p_manifest WHERE upload_id=p_id AND state IN ('open','verified')
    AND received=byte_length AND digest=p_digest AND expires_at>clock_timestamp();
  RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_verify(uuid,text,jsonb,text) FROM PUBLIC;

CREATE FUNCTION api.production_upload_commit(p_id uuid) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE u production.upload_session%ROWTYPE; result uuid;
BEGIN
  IF NOT EXISTS(SELECT 1 FROM api.production_upload_lock(p_id)) THEN RETURN NULL; END IF;
  SELECT * INTO u FROM production.upload_session WHERE upload_id=p_id;
  IF u.state='finalized' THEN RETURN u.artifact_id; END IF;
  IF u.state<>'verified' THEN RETURN NULL; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:artifact-reservations',0));
  INSERT INTO production.artifact(owner_id,project_key,byte_length,digest)
    VALUES(u.owner_id,u.project_key,u.byte_length,u.digest) RETURNING artifact_id INTO result;
  INSERT INTO production.artifact_reference(artifact_id,owner_id,project_key,parser_revision,policy_revision,
    manifest_digest,parser_manifest,quarantined) VALUES(result,u.owner_id,u.project_key,'quarantine/1',
      u.parser_manifest->>'policy_revision',u.manifest_digest,u.parser_manifest,(u.parser_manifest->>'disposition')<>'validated');
  UPDATE production.upload_session SET state='finalized',artifact_id=result WHERE upload_id=p_id;
  RETURN result;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_commit(uuid) FROM PUBLIC;

CREATE FUNCTION api.production_upload_expired() RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT u.upload_id FROM production.upload_session u WHERE ctx.task()='production_artifact_seal'
    AND u.expires_at<=statement_timestamp() AND (u.next_sweep<=statement_timestamp()
      OR NOT EXISTS(SELECT 1 FROM production.upload_session other WHERE other.digest=u.digest
        AND other.state IN ('open','verified') AND other.expires_at>statement_timestamp()))
    ORDER BY u.expires_at,u.upload_id LIMIT 12
$$;
REVOKE ALL ON FUNCTION api.production_upload_expired() FROM PUBLIC;

CREATE FUNCTION api.production_upload_reap(p_id uuid,p_scratch_exists boolean) RETURNS TABLE(clean boolean,orphan_digest text,retain_origin boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE u production.upload_session%ROWTYPE; safe_digest text; competing boolean:=false;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:scratch:'||p_id::text,0));
  SELECT * INTO u FROM production.upload_session WHERE upload_id=p_id FOR UPDATE;
  IF NOT FOUND THEN RETURN QUERY SELECT true,NULL::text,false; RETURN; END IF;
  IF u.expires_at>clock_timestamp() AND u.state NOT IN ('finalized','rejected','cancelled') THEN RETURN; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:blob:'||u.digest,0));
  IF EXISTS(SELECT 1 FROM production.control WHERE singleton AND NOT recovery_hold)
    AND NOT EXISTS(SELECT 1 FROM production.artifact WHERE digest=u.digest)
    THEN
    safe_digest:=u.digest;
    SELECT EXISTS(SELECT 1 FROM production.upload_session o WHERE o.upload_id<>u.upload_id AND o.digest=u.digest
      AND o.state IN ('open','verified') AND o.expires_at>clock_timestamp()) INTO competing;
  END IF;
  IF u.expires_at<=clock_timestamp() THEN
    IF competing AND p_scratch_exists THEN
      UPDATE production.upload_session SET next_sweep=clock_timestamp()+interval '15 minutes' WHERE upload_id=p_id;
    ELSE DELETE FROM production.upload_session WHERE upload_id=p_id; END IF;
  END IF;
  RETURN QUERY SELECT true,safe_digest,competing;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_reap(uuid,boolean) FROM PUBLIC;
