-- kind: expand
-- A request kept before a restore is never sent to the restored inventory: it stays, marked, until it is marked seen.

ALTER TABLE ops.inventory_outbox ADD COLUMN not_sent_at timestamptz;  -- when it was found to be for another inventory
ALTER TABLE ops.inventory_outbox ADD COLUMN seen_at timestamptz;      -- when a person marked that as seen
