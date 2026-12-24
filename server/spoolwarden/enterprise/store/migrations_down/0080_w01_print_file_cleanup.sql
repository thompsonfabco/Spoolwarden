-- Undo of 0080_w01_print_file_cleanup.sql. Bytes that were cleaned up stay gone, and an older release does not
-- know why.
DROP TRIGGER plate_file_kept ON production.plate;
DROP TRIGGER job_file_kept ON production.job;
DELETE FROM audit.kind WHERE name = 'extension.print_management.files_cleaned';
DROP FUNCTION production.refuse_cleaned_file();
DROP FUNCTION api.production_file_retention_save(integer);
DROP FUNCTION api.production_file_retention_read();
DROP FUNCTION ctx.production_file_cleaned_at(uuid);
DROP FUNCTION api.production_file_cleanup_still(text);
DROP FUNCTION api.production_file_cleanup_marked();
DROP FUNCTION api.production_file_cleanup_take(text,boolean);
DROP FUNCTION api.production_file_cleanup_candidates(integer);
DROP FUNCTION api.production_file_cleanup_begin();
DROP FUNCTION production.file_cleanup_due(integer,text);
DROP INDEX production.attempt_artifact_idx,production.plate_artifact_idx,production.job_artifact_idx,
  production.artifact_digest_idx;
CREATE OR REPLACE FUNCTION production.keep_artifact_payload() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    IF NOT EXISTS(SELECT 1 FROM production.artifact WHERE digest=OLD.digest) THEN RETURN OLD; END IF;
  END IF;
  RAISE EXCEPTION 'stored artifact bytes are immutable' USING ERRCODE='23514';
END $$;

CREATE OR REPLACE FUNCTION api.production_upload_guard(p_kind text,p_id uuid) RETURNS boolean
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

GRANT CREATE ON SCHEMA api TO sw_api;
SET LOCAL ROLE sw_api;
CREATE OR REPLACE FUNCTION api.production_upload_capacity(p_actor text,p_project text,p_size bigint,p_free bigint) RETURNS boolean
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
RESET ROLE;
REVOKE CREATE ON SCHEMA api FROM sw_api;
DROP TABLE production.artifact_blob_cleaned;
DROP TABLE production.file_retention;
