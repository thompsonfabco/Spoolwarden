-- kind: expand
-- F59: the clean-up before a new upload never waits for an upload in work. This takes, without waiting, every lock
-- api.production_upload_reap (0017) takes on one upload, for the rest of the transaction. False: something of it is
-- held, so the caller leaves it for a later sweep. An upload with no row is free to clean up.
-- No login role or owner may run the pg_try_advisory functions (bootstrap.sql): a 1 ms lock limit stands in for them.

CREATE FUNCTION api.production_upload_claim(p_id uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET lock_timeout='1ms' AS $$
DECLARE u record;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN false; END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:scratch:'||p_id::text,0));
  SELECT s.digest INTO u FROM production.upload_session s WHERE s.upload_id=p_id FOR UPDATE SKIP LOCKED;
  -- A held row is skipped like a missing one; only a missing one is free.
  IF NOT FOUND THEN RETURN NOT EXISTS(SELECT 1 FROM production.upload_session s WHERE s.upload_id=p_id); END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('production:blob:'||u.digest,0));
  RETURN true;
EXCEPTION WHEN lock_not_available THEN RETURN false;  -- the block's locks are given back
END $$;
REVOKE ALL ON FUNCTION api.production_upload_claim(uuid) FROM PUBLIC;
