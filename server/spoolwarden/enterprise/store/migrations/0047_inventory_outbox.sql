-- kind: expand
-- An inventory operation the Hub is sending, committed before the send so that a repeat uses the same key.
-- Grants and policies come from manifest.xml.

CREATE TABLE ops.inventory_outbox (
  operation_id text NOT NULL,               -- key of the operation
  producer text NOT NULL,                   -- who asked
  method text NOT NULL,                     -- HTTP method to send
  path text NOT NULL,                       -- path to send it to
  request_body text NOT NULL,               -- the exact body
  request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),  -- digest of the request
  dataset_id text NOT NULL CHECK (dataset_id ~ '^[0-9a-f]{64}$'),          -- inventory it was meant for
  state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'confirmed', 'refused')),  -- where the send stands
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),  -- send order
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),  -- last change of state
  PRIMARY KEY (producer, operation_id)
);
CREATE INDEX inventory_outbox_pending_idx ON ops.inventory_outbox (created_at) WHERE state = 'pending';
