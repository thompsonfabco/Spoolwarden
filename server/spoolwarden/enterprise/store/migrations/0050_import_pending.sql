-- kind: expand
-- Rows held for shared tables until activation inserts them. Owner only; transient.
-- Grants and policies come from manifest.xml.

CREATE TABLE sw_meta.import_pending (
  run_id text NOT NULL REFERENCES sw_meta.migration_run (run_id),  -- the run that staged it
  target_table text NOT NULL CHECK (target_table ~ '^[a-z_]+[.][a-z0-9_]+$'),  -- where it goes
  source_key text NOT NULL,                  -- its key in the source
  seq bigint NOT NULL,                       -- order of insertion
  payload text NOT NULL,                     -- the row as canonical JSON
  digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),  -- digest of the payload
  PRIMARY KEY (run_id, target_table, source_key),
  UNIQUE (run_id, seq)
);
