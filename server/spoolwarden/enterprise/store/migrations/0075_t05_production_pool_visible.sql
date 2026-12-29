-- kind: expand
-- T05-3 F1: a webhook for a pool is checked inside the transaction that writes it, by the write role, which has no
-- read view of the printer profiles. This answers the one question and returns no row. NULL: no fleet right.
-- The scope is the one the fleet view applies (0029 ctx.production_scope_match, the caller's own printers).

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_pool_visible(p_pool text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN NOT ctx.has('production.fleet.view', 1::smallint) THEN NULL ELSE EXISTS (
    SELECT 1 FROM production.printer_profile p
    WHERE p.owner_id = ctx.user_id() AND p.pool_id = p_pool
      AND ctx.production_scope_match(p.owner_id, p.project_id, p.pool_id)) END
$$;
REVOKE ALL ON FUNCTION ctx.production_pool_visible(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_pool_visible(text) TO sw_service_r, sw_service_w;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
