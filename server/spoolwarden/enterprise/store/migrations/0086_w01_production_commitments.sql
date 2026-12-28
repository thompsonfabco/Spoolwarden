-- kind: expand
-- EI-8 (STAB-05): inventory advice subtracts the filament reserved for print jobs. Only the total of each spool leaves
-- the database (0023 spool_guard), for any verified context; no job, owner, printer or reservation is named.

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_commitments(p_authority text)
RETURNS TABLE(spool_id text, registration_marker text, outstanding_g numeric, uncertain_count bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT g.spool_id, g.registration_marker, g.outstanding_g, g.uncertain_count FROM production.spool_guard g
  WHERE ctx.kind() IS NOT NULL AND g.authority_id = p_authority AND (g.outstanding_g > 0 OR g.uncertain_count > 0)
$$;
REVOKE ALL ON FUNCTION ctx.production_commitments(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_commitments(text) TO sw_service_r;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
