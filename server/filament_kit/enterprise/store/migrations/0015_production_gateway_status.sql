-- kind: expand
-- Match collected observations to the exact reviewed enrollment in both sealed contexts.
CREATE FUNCTION api.production_gateway_enrollments(p_ids text[])
RETURNS TABLE(printer_id text,generation bigint,changed_at timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT p.printer_id,coalesce(v.generation,0),coalesce(v.changed_at,c.enrollment_started_at)
    FROM production.printer_profile p CROSS JOIN production.control c
    LEFT JOIN production.endpoint_target_revision v ON v.kind='physical' AND v.target_id=p.printer_id
    WHERE c.singleton AND NOT c.recovery_hold AND ctx.task()='production_ingest'
      AND cardinality(p_ids)<=32 AND p.printer_id=ANY(p_ids)
$$;
REVOKE ALL ON FUNCTION api.production_gateway_enrollments(text[]) FROM PUBLIC;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_gateway_binding(p_id uuid) RETURNS TABLE(event_epoch uuid,enrollment bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
  SELECT c.event_epoch,coalesce(v.generation,0) FROM production.control c CROSS JOIN production.gateway_endpoint e
    LEFT JOIN production.endpoint_binding b ON b.endpoint_id=e.physical_binding_id AND b.owner_id=e.owner_id
    LEFT JOIN production.endpoint_target_revision v ON v.kind='physical' AND v.target_id=b.printer_id
    WHERE c.singleton AND NOT c.recovery_hold AND e.endpoint_id=p_id
      AND ctx.production_endpoint_state(p_id) IN ('disabled','enabled')
$$;
REVOKE ALL ON FUNCTION ctx.production_gateway_binding(uuid) FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
