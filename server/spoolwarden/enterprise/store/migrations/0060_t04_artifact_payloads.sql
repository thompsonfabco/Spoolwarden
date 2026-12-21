-- kind: expand
-- Artifact bytes and quarantined upload chunks. Reached only through api functions, as the upload session is.
-- Grants and policies come from manifest.xml.

CREATE TABLE production.artifact_blob (  -- O40
  digest text PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),  -- SHA-256 of the bytes
  byte_length bigint NOT NULL CHECK (byte_length BETWEEN 1 AND 536870912),  -- size
  chunk_count integer NOT NULL CHECK (chunk_count > 0),  -- chunks
  created_at timestamptz NOT NULL DEFAULT now()  -- stored
);

CREATE TABLE production.artifact_chunk (  -- O40
  digest text NOT NULL REFERENCES production.artifact_blob (digest) ON DELETE CASCADE,  -- blob
  seq integer NOT NULL CHECK (seq >= 0),  -- order
  data bytea NOT NULL CHECK (octet_length(data) BETWEEN 1 AND 1048576),  -- bytes
  chunk_sha256 text NOT NULL,  -- digest
  PRIMARY KEY (digest, seq)
);

CREATE TABLE production.upload_chunk (  -- O41a
  upload_id uuid NOT NULL REFERENCES production.upload_session (upload_id) ON DELETE CASCADE,  -- upload
  chunk_offset bigint NOT NULL CHECK (chunk_offset >= 0),  -- byte offset
  data bytea NOT NULL CHECK (octet_length(data) BETWEEN 1 AND 1048576),  -- bytes
  chunk_sha256 text NOT NULL,  -- digest
  PRIMARY KEY (upload_id, chunk_offset)
);
