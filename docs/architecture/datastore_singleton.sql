-- Install once in a single transaction after the database roles exist.
-- The migration or fixture owns the transaction. An existing schema is an error.
-- Only the cutover or restore owner binds a verified dataset. Until then the
-- table is empty and an Enterprise identity check must refuse the connection.
SET ROLE sw_owner;

CREATE SCHEMA sw_meta AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA sw_meta FROM PUBLIC;

CREATE TABLE sw_meta.datastore_singleton (
  singleton_id integer PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1), -- One binding per database.
  cutover_id text NOT NULL CHECK (btrim(cutover_id) <> ''), -- Random identity shared with the host record.
  generation bigint NOT NULL CHECK (generation >= 1), -- Host mode transition that bound the dataset.
  epoch bigint NOT NULL CHECK (epoch >= 1), -- Monotone freshness counter within the binding.
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp() -- Diagnostic only, never a freshness comparison.
);

-- Identity is checked before any user context exists. Force row security for
-- the owner too. Register this table in the data manifest on integration.
ALTER TABLE sw_meta.datastore_singleton ENABLE ROW LEVEL SECURITY;
ALTER TABLE sw_meta.datastore_singleton FORCE ROW LEVEL SECURITY;
CREATE POLICY datastore_read ON sw_meta.datastore_singleton FOR SELECT
  TO sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w, sw_backup
  USING (singleton_id = 1);
CREATE POLICY datastore_owner ON sw_meta.datastore_singleton FOR ALL
  TO sw_owner USING (singleton_id = 1) WITH CHECK (singleton_id = 1);

REVOKE ALL ON TABLE sw_meta.datastore_singleton FROM PUBLIC,
  sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w, sw_backup;
GRANT USAGE ON SCHEMA sw_meta TO
  sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w, sw_backup;
GRANT SELECT ON TABLE sw_meta.datastore_singleton TO
  sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w, sw_backup;

-- Call in a separate writable transaction after checking the binding. No input
-- can select a value or change identity. Concurrent updates serialize on the row.
-- sw_owner owns this fixed, no-argument function so no other role needs permanent write access to the table.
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

-- STRICT raises on a missing binding. Overflow also aborts the transaction.
-- The backup and read roles cannot advance the counter even in read-write mode.
REVOKE ALL ON FUNCTION sw_meta.raise_datastore_epoch() FROM PUBLIC,
  sw_service_r, sw_web_r, sw_helper_r, sw_backup;
GRANT EXECUTE ON FUNCTION sw_meta.raise_datastore_epoch() TO
  sw_owner, sw_service_w, sw_helper_w;

RESET ROLE;
