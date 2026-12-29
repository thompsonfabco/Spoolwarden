-- kind: expand
-- The gate every inventory write passes. One row; a missing row is read as maintenance, never as idle.
-- Grants and policies come from manifest.xml.

CREATE TABLE inventory.write_gate (
  singleton_id integer PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),  -- permits only the one row
  state text NOT NULL CHECK (state IN ('idle', 'maintenance')),         -- whether inventory writes may run
  holder text,                                                          -- who holds a maintenance window
  started timestamptz,                                                  -- when it was taken
  expires timestamptz,                                                  -- when it ends by itself
  token text                                                            -- new for each acquisition
);

INSERT INTO inventory.write_gate (state) VALUES ('idle');
