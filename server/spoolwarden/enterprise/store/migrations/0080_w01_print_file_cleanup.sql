-- kind: expand
-- D782: print files are cleaned up this many days after their last use. Only the bytes go: every record, approval,
-- history row and usage stays, and `artifact_blob_cleaned` says which bytes went and when. Grants and policies come
-- from manifest.xml.

CREATE TABLE production.file_retention (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  keep_days integer NOT NULL DEFAULT 0 CHECK (keep_days = 0 OR keep_days BETWEEN 7 AND 3650),  -- 0: for ever
  -- The clock the days are counted to: it follows the real one by at most two days a run.
  counted_until timestamptz NOT NULL DEFAULT clock_timestamp(),
  run_at timestamptz,                        -- the last run
  run_files bigint NOT NULL DEFAULT 0,       -- files the last run removed
  run_bytes bigint NOT NULL DEFAULT 0        -- and their bytes
);
CREATE TABLE production.artifact_blob_cleaned (
  digest text PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),
  byte_length bigint NOT NULL CHECK (byte_length >= 0),
  cleaned_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX artifact_digest_idx ON production.artifact(digest);
CREATE INDEX job_artifact_idx ON production.job(artifact_id);
CREATE INDEX plate_artifact_idx ON production.plate(artifact_id);
CREATE INDEX attempt_artifact_idx ON production.attempt(artifact_id);

-- The digests no file of which is younger than the days, or needed by open work. p_days NULL: the run's own days
-- and clock; else what a run with p_days days would see now. p_digest NULL: all of them.
CREATE FUNCTION production.file_cleanup_due(p_days integer,p_digest text)
RETURNS TABLE(digest text,byte_length bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  WITH kept AS (SELECT * FROM production.file_retention WHERE singleton),
  age AS (
    SELECT coalesce(p_days,(SELECT keep_days FROM kept),0) AS days,
      CASE WHEN p_days IS NULL THEN (SELECT counted_until FROM kept)
        ELSE least(clock_timestamp(),coalesce((SELECT counted_until FROM kept)+interval '2 days',clock_timestamp()))
      END AS until
  ), cut AS (
    SELECT until - make_interval(days=>days) AS at FROM age
      WHERE days>0 AND EXISTS(SELECT 1 FROM production.control WHERE singleton AND NOT recovery_hold)
  ), files AS (
    SELECT a.digest, max(a.byte_length) AS byte_length, bool_or(
      a.created_at>cut.at
      OR EXISTS(SELECT 1 FROM production.job j WHERE j.artifact_id=a.artifact_id
        AND (j.created_at>cut.at OR j.recovery_held))
      OR EXISTS(SELECT 1 FROM production.plate p WHERE p.artifact_id=a.artifact_id
        AND p.state NOT IN ('accepted','cancelled'))
      OR EXISTS(SELECT 1 FROM production.attempt t WHERE t.artifact_id=a.artifact_id AND (
        t.state NOT IN ('completed','failed','cancelled')
        OR EXISTS(SELECT 1 FROM production.material_reservation m WHERE m.attempt_id=t.attempt_id
          AND m.state IN ('held','uncertain'))
        OR EXISTS(SELECT 1 FROM production.execution_claim c WHERE c.attempt_id=t.attempt_id AND c.state<>'released')
        OR EXISTS(SELECT 1 FROM production.command_intent i WHERE i.attempt_id=t.attempt_id
          AND (i.created_at>cut.at OR i.state IN ('pending','claimed','send_admitted','uncertain')))))) AS needed
      FROM production.artifact a CROSS JOIN cut
      WHERE p_digest IS NULL OR a.digest=p_digest GROUP BY a.digest
  )
  SELECT f.digest,f.byte_length FROM files f WHERE NOT f.needed
    AND NOT EXISTS(SELECT 1 FROM production.artifact_blob_cleaned c WHERE c.digest=f.digest)
    AND NOT EXISTS(SELECT 1 FROM production.artifact_blob_hold h WHERE h.digest=f.digest AND h.resolved_at IS NULL)
    AND NOT EXISTS(SELECT 1 FROM production.upload_session u WHERE u.digest=f.digest
      AND u.state IN ('open','verified') AND u.expires_at>clock_timestamp())
$$;
REVOKE ALL ON FUNCTION production.file_cleanup_due(integer,text) FROM PUBLIC;

-- Start of a run. False: nothing to do now (no days set, or a run within the last day). The clock the days are
-- counted to moves on by at most two days, so a clock that jumps a year ahead does not empty the store.
CREATE FUNCTION api.production_file_cleanup_begin() RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE kept production.file_retention%ROWTYPE; present timestamptz:=clock_timestamp();
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN false; END IF;
  SELECT * INTO kept FROM production.file_retention WHERE singleton FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  -- Bytes a conversion brought back for a file already marked cleaned.
  DELETE FROM production.artifact_blob b USING production.artifact_blob_cleaned c WHERE b.digest=c.digest;
  IF present>=kept.run_at AND present<kept.run_at+interval '1 day' THEN RETURN false; END IF;
  UPDATE production.file_retention SET counted_until=least(present,counted_until+interval '2 days') WHERE singleton;
  IF kept.keep_days=0 THEN RETURN false; END IF;
  UPDATE production.file_retention SET run_at=present,run_files=0,run_bytes=0 WHERE singleton;
  RETURN true;
END $$;

-- What a run would remove; `stored` tells whether the database holds the bytes.
CREATE FUNCTION api.production_file_cleanup_candidates(p_days integer)
RETURNS TABLE(digest text,byte_length bigint,stored boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT d.digest,d.byte_length,EXISTS(SELECT 1 FROM production.artifact_blob b WHERE b.digest=d.digest)
    FROM production.file_cleanup_due(p_days,NULL) d WHERE ctx.task()='production_artifact_seal' ORDER BY d.digest
$$;

-- One file, in its own transaction: marked cleaned, and the database's bytes removed. It gives up on a lock at once:
-- a file an upload or a new job holds right now is left for the next run. p_files: the bytes are files, which the
-- caller has seen and removes after this commit. Bytes that are lost are never marked cleaned.
CREATE FUNCTION api.production_file_cleanup_take(p_digest text,p_files boolean) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET lock_timeout='100ms' AS $$
DECLARE size bigint;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN false; END IF;
  BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('production:blob:'||p_digest,0));
    PERFORM pg_advisory_xact_lock(hashtextextended('production:cleaned:'||p_digest,0));
  EXCEPTION WHEN lock_not_available THEN RETURN false; END;
  PERFORM set_config('lock_timeout','0',true);
  SELECT d.byte_length INTO size FROM production.file_cleanup_due(NULL,p_digest) d;
  IF NOT FOUND OR (NOT p_files AND NOT EXISTS(SELECT 1 FROM production.artifact_blob WHERE digest=p_digest))
    THEN RETURN false; END IF;
  INSERT INTO production.artifact_blob_cleaned(digest,byte_length) VALUES(p_digest,size);
  DELETE FROM production.artifact_blob WHERE digest=p_digest;
  UPDATE production.file_retention SET run_files=run_files+1,run_bytes=run_bytes+size WHERE singleton;
  RETURN true;
END $$;

-- Every file marked cleaned: a run that stopped before it removed a file finds it here.
CREATE FUNCTION api.production_file_cleanup_marked() RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT digest FROM production.artifact_blob_cleaned WHERE ctx.task()='production_artifact_seal'
$$;

-- Held while the caller removes the file: false when an upload of the same file has taken its place.
CREATE FUNCTION api.production_file_cleanup_still(p_digest text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET lock_timeout='100ms' AS $$
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN false; END IF;
  BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('production:blob:'||p_digest,0));
  EXCEPTION WHEN lock_not_available THEN RETURN false; END;
  RETURN EXISTS(SELECT 1 FROM production.artifact_blob_cleaned WHERE digest=p_digest);
END $$;

-- No job is accepted for bytes that are gone or going. The owner's own sessions (restore, import) load records as
-- they were.
CREATE FUNCTION production.refuse_cleaned_file() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE content text;
BEGIN
  IF pg_catalog.pg_has_role(session_user,'sw_owner','MEMBER') THEN RETURN NEW; END IF;
  SELECT digest INTO content FROM production.artifact WHERE artifact_id=NEW.artifact_id;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:cleaned:'||content,0));
  IF EXISTS(SELECT 1 FROM production.artifact_blob_cleaned WHERE digest=content) THEN
    RAISE EXCEPTION 'the print file was cleaned up' USING ERRCODE='23514',CONSTRAINT='production_file_cleaned';
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.refuse_cleaned_file() FROM PUBLIC;
CREATE TRIGGER job_file_kept BEFORE INSERT ON production.job
  FOR EACH ROW EXECUTE FUNCTION production.refuse_cleaned_file();
CREATE TRIGGER plate_file_kept BEFORE INSERT ON production.plate
  FOR EACH ROW EXECUTE FUNCTION production.refuse_cleaned_file();
REVOKE ALL ON FUNCTION api.production_file_cleanup_begin(),api.production_file_cleanup_candidates(integer),
  api.production_file_cleanup_take(text,boolean),api.production_file_cleanup_marked(),
  api.production_file_cleanup_still(text) FROM PUBLIC;

-- The setting for the command line as root: the helper's role has no right on `production` itself.
CREATE FUNCTION api.production_file_retention_read()
RETURNS TABLE(keep_days integer,run_at timestamptz,run_files bigint,run_bytes bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT f.keep_days,f.run_at,f.run_files,f.run_bytes FROM production.file_retention f WHERE f.singleton
$$;
CREATE FUNCTION api.production_file_retention_save(p_days integer) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  INSERT INTO production.file_retention(keep_days) VALUES(p_days)
    ON CONFLICT(singleton) DO UPDATE SET keep_days=excluded.keep_days
$$;
REVOKE ALL ON FUNCTION api.production_file_retention_read(),api.production_file_retention_save(integer) FROM PUBLIC;

-- When the bytes of one file the reader can see were cleaned up, or NULL.
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_file_cleaned_at(p_artifact uuid) RETURNS timestamptz
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT c.cleaned_at FROM production.artifact a JOIN production.artifact_blob_cleaned c ON c.digest=a.digest
    WHERE a.artifact_id=p_artifact
$$;
REVOKE ALL ON FUNCTION ctx.production_file_cleaned_at(uuid) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- Stored bytes never change; those of a committed artifact go only when its file is marked cleaned.
CREATE OR REPLACE FUNCTION production.keep_artifact_payload() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    IF NOT EXISTS(SELECT 1 FROM production.artifact WHERE digest=OLD.digest)
      OR EXISTS(SELECT 1 FROM production.artifact_blob_cleaned WHERE digest=OLD.digest) THEN RETURN OLD; END IF;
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
    -- The same file again takes the cleaned one's place; a publish that fails rolls this back with it.
    DELETE FROM production.artifact_blob_cleaned WHERE digest=target.digest;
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
    UNION ALL SELECT owner_id,project_key,byte_length,false FROM production.artifact a
      -- cleaned bytes take no quota
      WHERE NOT EXISTS(SELECT 1 FROM production.artifact_blob_cleaned c WHERE c.digest=a.digest)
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

-- The event of one run; the catalogue matches event_kinds.py.
INSERT INTO audit.kind (name, security, writer)
VALUES ('extension.print_management.files_cleaned', false, 'any');
