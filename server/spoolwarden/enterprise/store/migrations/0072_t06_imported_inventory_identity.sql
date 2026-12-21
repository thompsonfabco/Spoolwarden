-- kind: expand
-- An imported inventory keeps its old identity (D471.1): per selection, for the generation it was imported into.

ALTER TABLE ops.inventory_selection ADD COLUMN imported_identity text    -- the identity the file-side Hub had
  CHECK (imported_identity ~ '^[0-9a-f]{64}$');
ALTER TABLE ops.inventory_selection ADD COLUMN imported_generation bigint;  -- the generation it stands for
