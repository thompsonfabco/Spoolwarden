-- kind: expand
-- The dataset's identity and epoch (docs/architecture/datastore_singleton.sql is the contract). The table stays empty
-- until the move to PostgreSQL inserts its only row. Grants and policies come from manifest.xml.

INSERT INTO ops.process (name) VALUES ('inventory_r'), ('inventory_w') ON CONFLICT (name) DO NOTHING;

CREATE SCHEMA sw_meta;
REVOKE ALL ON SCHEMA sw_meta FROM PUBLIC;

CREATE TABLE sw_meta.datastore_singleton (
  singleton_id integer PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1),  -- permits only the one dataset row
  cutover_id text NOT NULL CHECK (btrim(cutover_id) <> ''),             -- identifies the cutover that made the dataset
  generation bigint NOT NULL CHECK (generation >= 1),                   -- matches the mode record's generation
  epoch bigint NOT NULL CHECK (epoch >= 1),                             -- monotonic counter of bound dataset changes
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp()             -- when the binding last changed
);
ALTER TABLE sw_meta.datastore_singleton ENABLE ROW LEVEL SECURITY;
ALTER TABLE sw_meta.datastore_singleton FORCE ROW LEVEL SECURITY;

-- The row is never removed, by its owner or a superuser either. UPDATE stays open: the epoch function needs it.
CREATE FUNCTION sw_meta.trg_datastore_singleton_keep() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'the datastore identity row cannot be removed' USING ERRCODE = '42501';
END $$;
REVOKE ALL ON FUNCTION sw_meta.trg_datastore_singleton_keep() FROM PUBLIC;

CREATE TRIGGER datastore_singleton_keep_d
  BEFORE DELETE ON sw_meta.datastore_singleton
  FOR EACH ROW
  EXECUTE FUNCTION sw_meta.trg_datastore_singleton_keep();
CREATE TRIGGER datastore_singleton_keep_tr
  BEFORE TRUNCATE ON sw_meta.datastore_singleton
  FOR EACH STATEMENT
  EXECUTE FUNCTION sw_meta.trg_datastore_singleton_keep();

CREATE FUNCTION sw_meta.raise_datastore_epoch() RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  new_epoch bigint; -- Counter read from this update, never supplied by a caller.
BEGIN
  UPDATE sw_meta.datastore_singleton
     SET epoch = epoch + 1, updated_at = clock_timestamp()
   WHERE singleton_id = 1
   RETURNING epoch INTO STRICT new_epoch;
  RETURN new_epoch;
END;
$$;
REVOKE ALL ON FUNCTION sw_meta.raise_datastore_epoch() FROM PUBLIC;
