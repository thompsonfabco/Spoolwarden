-- kind: expand
-- One row for each conversion run. Owner only.
-- Grants and policies come from manifest.xml.

CREATE TABLE sw_meta.migration_run (
  run_id text PRIMARY KEY CHECK (run_id ~ '^[0-9a-f]{32}$'),                -- the run
  cutover_id text NOT NULL UNIQUE CHECK (btrim(cutover_id) <> ''),          -- cutover id reserved for it
  earlier_mode text NOT NULL DEFAULT 'LEGACY_SPLIT' CHECK (earlier_mode = 'LEGACY_SPLIT'),  -- mode before the run
  state text NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'stopped', 'activated', 'abandoned')),  -- outcome so far
  phase smallint NOT NULL DEFAULT 1 CHECK (phase BETWEEN 1 AND 7),          -- phase reached
  hashes_complete boolean NOT NULL DEFAULT false,                           -- every source has its digest
  source_hashes jsonb NOT NULL DEFAULT '[]',                                -- each source, its copy and digests
  domains jsonb NOT NULL DEFAULT '{}',                                      -- progress of each domain
  report_revision bigint NOT NULL DEFAULT 0 CHECK (report_revision >= 0),   -- revision of the collision report
  choices jsonb NOT NULL DEFAULT '[]',                                      -- choice made for each collision
  seals jsonb NOT NULL DEFAULT '[]',                                        -- sealed sources
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),                -- when it began
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp()                 -- last checkpoint
);
CREATE UNIQUE INDEX migration_run_open_idx ON sw_meta.migration_run ((true)) WHERE state IN ('running', 'stopped');
