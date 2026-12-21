-- kind: expand
-- One receipt for each inventory operation a producer asked for, so a repeat is answered and not applied again.
-- Grants and policies come from manifest.xml.

CREATE TABLE inventory.receipt (
  installation text NOT NULL,               -- installation namespace, given by the writer
  producer text NOT NULL,                   -- who asked, as <namespace>:<principal>
  operation_id text NOT NULL,               -- the producer's key for the operation
  producer_binding text,                    -- digest of a browser handle, when one is bound
  operation_kind text NOT NULL,             -- what was asked for
  request_digest text NOT NULL,             -- digest of the canonical request
  dataset_generation bigint NOT NULL,       -- dataset generation it was applied to
  outcome text NOT NULL,                    -- committed or uncertain
  result_kind text,                         -- spool or usage_entry
  result_id text,                           -- id of that result
  response_status bigint,                   -- HTTP status of the answer
  response text,                            -- the answer as JSON text; empty after compaction
  ledger_printer_id text,                   -- ledger entry it made, with the next column
  ledger_entry_id text,                     -- no reference: retention must not be blocked
  reversed_operation_id text,               -- the operation this one reverses
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),  -- when it was taken
  completed_at timestamptz,                 -- when it was done
  compacted_at timestamptz,                 -- when the answer was dropped
  PRIMARY KEY (installation, producer, operation_id),
  UNIQUE (installation, reversed_operation_id)
);
CREATE UNIQUE INDEX receipt_reversal_entry_idx ON inventory.receipt (ledger_printer_id, ledger_entry_id) WHERE operation_kind = 'reversal';
CREATE INDEX receipt_open_idx ON inventory.receipt (outcome) WHERE outcome <> 'committed';
