-- kind: expand
-- A printer's recorded idle time is read from its own record, which no row policy covers: the page asks whether the
-- caller's production scope holds the printer before it adds the idle spans.

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_scope_holds_printer(p_printer text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx.production_scope_printer(NULL, p_printer)
$$;
REVOKE ALL ON FUNCTION ctx.production_scope_holds_printer(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_scope_holds_printer(text) TO sw_service_r;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
