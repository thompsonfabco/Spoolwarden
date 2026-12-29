-- kind: expand
-- A spool that was saved and whose tag is still to be linked, so a repeat of the save makes no second spool.
-- Grants and policies come from manifest.xml.

CREATE TABLE inventory.save_intent (
  installation text NOT NULL,               -- installation namespace
  producer text NOT NULL,                   -- who saved
  save_id text NOT NULL,                    -- the save's operation id
  request_digest text NOT NULL,             -- digest of the save request
  dataset_generation bigint NOT NULL,       -- dataset generation it was saved in
  spool_id bigint NOT NULL,                 -- the spool made
  spool_registered text,                    -- its registration time, so a reused id is another spool
  pending_uid text NOT NULL,                -- tag to link, normalised
  keep_sealed boolean NOT NULL DEFAULT false,  -- linking must not open a sealed spool
  link_state text NOT NULL DEFAULT 'pending' CHECK (link_state IN ('pending', 'linked', 'conflict')),  -- where the link stands
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),  -- when it was saved
  linked_at timestamptz,                    -- when the tag was linked
  PRIMARY KEY (installation, producer, save_id)
);
CREATE UNIQUE INDEX save_intent_pending_uid_idx ON inventory.save_intent (installation, pending_uid) WHERE link_state = 'pending';
CREATE INDEX save_intent_spool_idx ON inventory.save_intent (spool_id);
