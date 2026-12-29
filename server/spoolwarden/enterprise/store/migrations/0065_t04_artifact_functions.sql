-- kind: expand
-- O40 O41a: the application roles have no access to the payload tables of 0060; these functions are the only way in.
-- Ownership and actor checks are those of api.production_upload_* (0017) and api.production_open_artifact (0011).

CREATE FUNCTION api.production_upload_put_chunk(p_id uuid,p_offset bigint,p_data bytea) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF NOT api.production_upload_advance(p_id,p_offset,octet_length(p_data)) THEN RETURN false; END IF;
  INSERT INTO production.upload_chunk(upload_id,chunk_offset,data,chunk_sha256)
    VALUES(p_id,p_offset,p_data,encode(sha256(p_data),'hex'));
  RETURN true;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_put_chunk(uuid,bigint,bytea) FROM PUBLIC;

CREATE FUNCTION api.production_upload_read_chunk(p_id uuid,p_offset bigint) RETURNS TABLE(data bytea,chunk_sha256 text)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT c.data,c.chunk_sha256 FROM production.upload_chunk c WHERE c.upload_id=p_id AND c.chunk_offset=p_offset
    AND EXISTS(SELECT 1 FROM api.production_upload_lock(p_id))
$$;
REVOKE ALL ON FUNCTION api.production_upload_read_chunk(uuid,bigint) FROM PUBLIC;

-- Copy a complete upload into the blob of its declared digest. The caller has hashed the whole; each piece is
-- checked here, before anything is written. An existing blob is never overwritten.
CREATE FUNCTION api.production_upload_publish(p_id uuid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE u record; pieces bigint; total bigint; intact boolean; stored production.artifact_blob%ROWTYPE;
BEGIN
  IF NOT api.production_upload_guard('blob',p_id) THEN RETURN 'closed'; END IF;
  SELECT digest,byte_length INTO u FROM api.production_upload_lock(p_id);
  SELECT * INTO stored FROM production.artifact_blob WHERE digest=u.digest;
  IF FOUND THEN
    SELECT count(*),coalesce(sum(octet_length(c.data)),0),bool_and(c.chunk_sha256=encode(sha256(c.data),'hex'))
      INTO pieces,total,intact FROM production.artifact_chunk c WHERE c.digest=u.digest;
    IF pieces=stored.chunk_count AND total=u.byte_length AND intact THEN RETURN 'published'; END IF;
    RETURN 'damaged';
  END IF;
  SELECT count(*),coalesce(sum(octet_length(s.data)),0),
      bool_and(s.chunk_sha256=encode(sha256(s.data),'hex') AND s.chunk_offset=s.before)
    INTO pieces,total,intact
    FROM (SELECT c.data,c.chunk_sha256,c.chunk_offset,coalesce(sum(octet_length(c.data))
        OVER (ORDER BY c.chunk_offset ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0) AS before
      FROM production.upload_chunk c WHERE c.upload_id=p_id) s;
  IF total<>u.byte_length OR intact IS NOT TRUE THEN RETURN 'damaged'; END IF;
  INSERT INTO production.artifact_blob(digest,byte_length,chunk_count) VALUES(u.digest,u.byte_length,pieces);
  INSERT INTO production.artifact_chunk(digest,seq,data,chunk_sha256)
    SELECT u.digest,row_number() OVER (ORDER BY c.chunk_offset)-1,c.data,c.chunk_sha256
      FROM production.upload_chunk c WHERE c.upload_id=p_id;
  RETURN 'published';
END $$;
REVOKE ALL ON FUNCTION api.production_upload_publish(uuid) FROM PUBLIC;

-- Reap one upload (api.production_upload_reap) and remove what it left: its chunks once it can take no more, and its
-- blob when no artifact and no other open upload has that digest.
CREATE FUNCTION api.production_upload_discard(p_id uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE outcome record;
BEGIN
  IF ctx.task() IS DISTINCT FROM 'production_artifact_seal' THEN RETURN false; END IF;
  SELECT * INTO outcome FROM api.production_upload_reap(p_id,false);
  IF NOT FOUND THEN RETURN false; END IF;
  IF outcome.orphan_digest IS NOT NULL AND NOT outcome.retain_origin THEN
    DELETE FROM production.artifact_blob WHERE digest=outcome.orphan_digest;
  END IF;
  DELETE FROM production.upload_chunk c USING production.upload_session u
    WHERE c.upload_id=p_id AND u.upload_id=c.upload_id AND u.state IN ('finalized','rejected','cancelled');
  RETURN true;
END $$;
REVOKE ALL ON FUNCTION api.production_upload_discard(uuid) FROM PUBLIC;

-- One piece of a blob, for the dispatcher or for a user who may download an artifact with that digest.
CREATE FUNCTION api.production_blob_chunk(p_digest text,p_seq integer)
RETURNS TABLE(data bytea,chunk_sha256 text,chunk_count integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT c.data,c.chunk_sha256,b.chunk_count FROM production.artifact_blob b
    JOIN production.artifact_chunk c ON c.digest=b.digest
    WHERE b.digest=p_digest AND c.seq=p_seq AND (ctx.task()='production_dispatch' OR EXISTS(
      SELECT 1 FROM production.artifact a WHERE a.digest=p_digest
        AND ctx.production_download_actor(a.owner_id) IS NOT NULL))
$$;
REVOKE ALL ON FUNCTION api.production_blob_chunk(text,integer) FROM PUBLIC;

-- Stored bytes never change, and those of a committed artifact are never removed.
CREATE FUNCTION production.keep_artifact_payload() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF TG_OP='DELETE' THEN
    IF NOT EXISTS(SELECT 1 FROM production.artifact WHERE digest=OLD.digest) THEN RETURN OLD; END IF;
  END IF;
  RAISE EXCEPTION 'stored artifact bytes are immutable' USING ERRCODE='23514';
END $$;
REVOKE ALL ON FUNCTION production.keep_artifact_payload() FROM PUBLIC;
CREATE TRIGGER artifact_blob_immutable BEFORE UPDATE OR DELETE ON production.artifact_blob
  FOR EACH ROW EXECUTE FUNCTION production.keep_artifact_payload();
CREATE TRIGGER artifact_chunk_immutable BEFORE UPDATE OR DELETE ON production.artifact_chunk
  FOR EACH ROW EXECUTE FUNCTION production.keep_artifact_payload();
