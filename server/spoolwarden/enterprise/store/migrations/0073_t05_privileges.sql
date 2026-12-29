-- kind: expand
-- T05-2: rights no code uses are no longer granted (the web unit's direct reads and its O16 and C29 stores, unused
-- DELETE and UPDATE). The grants and policies come from manifest.xml; this makes an existing database render them.

COMMENT ON TABLE delivery.push_subscription IS 'the Hub''s: the web unit asks the Hub';

-- D478.1: the web unit reads no production data. A render takes a function from a role but leaves a kept view's
-- grants, so an existing database revokes the views here; sw_views owns them.
SET ROLE sw_views;
DO $$
DECLARE
  production_view regclass;  -- a view of production rows in v_self
BEGIN
  FOR production_view IN
    SELECT oid FROM pg_catalog.pg_class
     WHERE relnamespace = to_regnamespace('v_self') AND relkind = 'v' AND relname LIKE 'production\_%'
  LOOP
    EXECUTE format('REVOKE SELECT ON %s FROM sw_web_r', production_view);
  END LOOP;
END $$;
RESET ROLE;
