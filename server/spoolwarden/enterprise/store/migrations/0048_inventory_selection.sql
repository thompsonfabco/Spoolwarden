-- kind: expand
-- The generation of each inventory selection; a missing row is generation 0.
-- Grants and policies come from manifest.xml.

CREATE TABLE ops.inventory_selection (
  selection_key text PRIMARY KEY CHECK (selection_key ~ '^[0-9a-f]{64}$'),  -- digest of backend, address and demo flag
  generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0)             -- raised on each rotation
);

-- the native service's own selection: ("native", "http://127.0.0.1:7913", false)
INSERT INTO ops.inventory_selection (selection_key) VALUES ('bed8cf0df73383473e11ddeaac9a8637acffddc5f022889e9db4e2a81fcb254e');
