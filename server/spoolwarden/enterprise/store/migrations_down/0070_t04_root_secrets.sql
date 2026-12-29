-- Undo of 0070_t04_root_secrets.sql
DROP POLICY IF EXISTS sealed_secret_root_insert ON ops.sealed_secret;
DROP POLICY IF EXISTS sealed_secret_root_update ON ops.sealed_secret;
DROP POLICY IF EXISTS sealed_secret_root_delete ON ops.sealed_secret;
COMMENT ON TABLE ops.sealed_secret IS NULL;
