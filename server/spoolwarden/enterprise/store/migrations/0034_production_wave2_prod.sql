-- kind: expand
-- RTA-X0024: two meters bound to one printer at the same time could both commit overlapping bindings; the
--   overlap trigger now serializes binds per target and bind_meter numbers a meter's revisions one at a time.
-- RTA-X0025: the held-reservation reconciliation read every held reservation and the caller kept the first
--   50, so later ones were never reached; the read now takes a page after a cursor.
-- RTA-X0011 / RTA-X0083: a gateway client (service account) reads its endpoint list and the endpoint status,
--   and the status carries the endpoint's active attempt id and revision.

CREATE OR REPLACE FUNCTION production.check_meter_binding_overlap() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  new_span tstzrange := tstzrange(NEW.effective_from, coalesce(NEW.effective_to, 'infinity'::timestamptz), '[)');
BEGIN
  -- Binds of different meters to one target do not see each other's uncommitted rows, so they take this lock
  -- (held to the end of the transaction) before they look; the second one then sees the first and is refused.
  PERFORM pg_advisory_xact_lock(hashtextextended('production.meter_binding.target:' || NEW.target_kind || ':' || NEW.target_id, 0));
  IF EXISTS (
    SELECT 1 FROM production.meter_binding b
    WHERE b.meter_id = NEW.meter_id
      AND b.target_kind = NEW.target_kind
      AND b.target_id = NEW.target_id
      AND tstzrange(b.effective_from, coalesce(b.effective_to, 'infinity'::timestamptz), '[)') && new_span
  ) THEN
    RAISE EXCEPTION 'overlapping meter binding for meter and target' USING ERRCODE = '23P01';
  END IF;

  IF NEW.target_kind = 'printer' AND EXISTS (
    SELECT 1 FROM production.meter_binding b
    WHERE b.target_kind = 'printer'
      AND b.target_id = NEW.target_id
      AND tstzrange(b.effective_from, coalesce(b.effective_to, 'infinity'::timestamptz), '[)') && new_span
  ) THEN
    RAISE EXCEPTION 'overlapping direct printer meter binding' USING ERRCODE = '23P01';
  END IF;

  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION production.check_meter_binding_overlap() FROM PUBLIC;

CREATE OR REPLACE FUNCTION api.production_bind_meter(
  p_meter_id uuid,
  p_target_kind text,
  p_target_id text,
  p_effective_from timestamptz,
  p_effective_to timestamptz,
  p_site_evidence text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_actor text;
  m production.meter_source%ROWTYPE;
  v_rev bigint;
  v_binding_id uuid;
  v_now timestamptz := clock_timestamp();
BEGIN
  SELECT actor_id INTO v_actor
  FROM ctx.production_effective_actor('production.meters.manage', 2::smallint, NULL, NULL, NULL, NULL)
  LIMIT 1;
  IF v_actor IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;

  SELECT * INTO m FROM production.meter_source WHERE meter_id = p_meter_id FOR SHARE;
  IF m.meter_id IS NULL OR NOT ctx.production_visible(m.owner_id)
    OR NOT ctx.production_scope_match(m.owner_id, nullif(m.project_key, ''), m.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;

  IF p_target_kind NOT IN ('printer', 'circuit', 'pool')
    OR p_target_id IS NULL OR length(btrim(p_target_id)) NOT BETWEEN 1 AND 160
    OR p_effective_from IS NULL
    OR (p_effective_to IS NOT NULL AND p_effective_to <= p_effective_from)
    OR p_site_evidence IS NULL OR length(btrim(p_site_evidence)) NOT BETWEEN 1 AND 1000 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;

  -- Two binds of one meter take their revision number one after the other.
  PERFORM pg_advisory_xact_lock(hashtextextended('production.meter_binding.revision:' || p_meter_id::text, 0));
  SELECT coalesce(max(revision), 0) + 1 INTO v_rev
  FROM production.meter_binding
  WHERE meter_id = p_meter_id;

  INSERT INTO production.meter_binding (
    meter_id, owner_id, project_key, target_kind, target_id,
    effective_from, effective_to, revision, reviewer_id, site_evidence,
    recorded_at, retain_until
  ) VALUES (
    p_meter_id, m.owner_id, m.project_key, p_target_kind, p_target_id,
    p_effective_from, p_effective_to, v_rev, v_actor, p_site_evidence,
    v_now, greatest(v_now, coalesce(p_effective_to, v_now)) + interval '13 months'
  )
  RETURNING binding_id INTO v_binding_id;

  RETURN jsonb_build_object('outcome', 'created', 'binding_id', v_binding_id, 'revision', v_rev);
EXCEPTION WHEN exclusion_violation THEN
  RETURN '{"outcome":"conflict"}'::jsonb;
END $$;

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;

CREATE FUNCTION ctx.production_active_held_reservations(p_after uuid, p_limit integer) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN NOT coalesce(ctx.task() = 'production_cost_capture', false)
         AND ctx.production_usage_actor(false, NULL) IS NULL
      THEN '{"outcome":"denied"}'::jsonb
    ELSE jsonb_build_object(
      'outcome', 'ok',
      'items', coalesce((
        SELECT jsonb_agg(jsonb_build_object(
          'reservation_id', page.reservation_id,
          'attempt_id', page.attempt_id,
          'spool_id', page.spool_id,
          'authority_id', page.authority_id,
          'authority_generation', page.authority_generation,
          'registration_marker', page.registration_marker,
          'reserved_g', page.reserved_g,
          'reconciled_g', page.reconciled_g,
          'owner_id', page.owner_id,
          'project_key', page.project_key
        ) ORDER BY page.reservation_id)
        FROM (
          SELECT mr.*
          FROM production.material_reservation mr
          WHERE mr.state = 'held'
            AND (p_after IS NULL OR mr.reservation_id > p_after)
            AND (
              coalesce(ctx.task() = 'production_cost_capture', false)
              OR (ctx.production_usage_actor(false, mr.owner_id) IS NOT NULL
                  AND ctx.production_scope_related('attempt', mr.attempt_id))
            )
          ORDER BY mr.reservation_id
          LIMIT greatest(1, least(coalesce(p_limit, 50), 100))
        ) page
      ), '[]'::jsonb)
    )
  END
$$;

-- A gateway endpoint as one status context: the reviewed binding facts and the active attempt of its printer.
-- Answers for a user session and for a bound service account alike (the endpoint target function decides who
-- may see the endpoint); nothing here names a device, only the public ids the status read already shows.
CREATE FUNCTION ctx.production_gateway_status_context(p_endpoint uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT jsonb_build_object(
    'revision', e.revision,
    'kind', e.kind,
    'printer_id', b.printer_id,
    'registry_generation', p.registry_generation,
    'event_epoch', bound.event_epoch,
    'enrollment', bound.enrollment,
    'attempt', CASE WHEN e.kind = 'physical' THEN (
      SELECT jsonb_build_object('attempt_id', a.attempt_id, 'attempt_revision', a.revision, 'state', a.state,
               'observation_id', (
                 SELECT o.observation_id FROM production.run_observation o
                  WHERE o.attempt_id = a.attempt_id
                    AND o.identity_proof IN ('correlated_run', 'reconciled_run')
                    AND o.run_identity = a.run_identity
                  ORDER BY o.occurred_at DESC, o.recorded_at DESC, o.observation_id
                  LIMIT 1))
        FROM production.attempt a
       WHERE a.printer_id = b.printer_id AND a.owner_id = e.owner_id
         AND a.state IN ('staging', 'staged', 'starting', 'running', 'paused')
         AND ctx.production_gateway_scope_match(a.owner_id, nullif(a.project_key, ''), p.pool_id)
         AND (ctx.kind() IS DISTINCT FROM 'service_account' OR EXISTS (
               SELECT 1 FROM production.gateway_client_binding gb
                WHERE gb.service_account_id = nullif((ctx._get())[6], '')
                  AND gb.enabled AND gb.revoked_at IS NULL
                  AND (cardinality(gb.allowed_projects) = 0 OR a.project_key = ANY(gb.allowed_projects))))
       ORDER BY (a.state IN ('running', 'paused')) DESC, a.attempt_id
       LIMIT 1
    ) END
  )
  FROM production.gateway_endpoint e
  LEFT JOIN production.endpoint_binding b ON b.endpoint_id = e.endpoint_id AND b.revision = e.revision AND e.kind = 'physical'
  LEFT JOIN production.printer_profile p ON p.printer_id = b.printer_id
  LEFT JOIN LATERAL (
    SELECT c.event_epoch, coalesce(v.generation, 0) AS enrollment
      FROM production.control c
      LEFT JOIN production.endpoint_target_revision v ON v.kind = 'physical' AND v.target_id = b.printer_id
     WHERE c.singleton AND NOT c.recovery_hold
       AND e.binding_digest IS NOT NULL
       AND e.binding_digest = ctx._production_endpoint_digest(e.kind, coalesce(b.printer_id, e.pool_id), e.owner_id)
  ) bound ON true
  WHERE e.endpoint_id = p_endpoint
    AND ctx.production_gateway_endpoint_target(p_endpoint) IS NOT NULL
$$;

-- The endpoints a bound service account may read the status of (the picker of a native slicer or companion agent).
CREATE FUNCTION ctx.production_gateway_client_endpoints(p_offset integer, p_limit integer) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN ctx.kind() IS DISTINCT FROM 'service_account' THEN NULL ELSE coalesce((
    SELECT jsonb_agg(jsonb_build_object(
      'id', page.endpoint_id, 'slug', page.slug, 'display_name', page.display_name, 'kind', page.kind,
      'revision', page.revision, 'reviewed', page.reviewed, 'enabled', page.reviewed AND page.enabled
    ) ORDER BY page.endpoint_id)
    FROM (
      SELECT e.endpoint_id, e.slug, e.display_name, e.kind, e.revision,
             (e.binding_digest IS NOT NULL
              AND e.binding_digest = ctx._production_endpoint_digest(e.kind, coalesce(b.printer_id, e.pool_id), e.owner_id)) AS reviewed,
             (e.enabled AND (e.kind = 'pool' OR coalesce(b.enabled, false))) AS enabled
        FROM production.gateway_endpoint e
        LEFT JOIN production.endpoint_binding b ON b.endpoint_id = e.physical_binding_id AND b.owner_id = e.owner_id AND b.revision = e.revision
       WHERE ctx.production_gateway_endpoint_target(e.endpoint_id) IS NOT NULL
         AND EXISTS (SELECT 1 FROM ctx.production_effective_actor(
               'production.gateway.status', 1::smallint, e.endpoint_id, NULL, NULL, 'status'))
       ORDER BY e.endpoint_id
       OFFSET greatest(coalesce(p_offset, 0), 0) LIMIT greatest(1, least(coalesce(p_limit, 50), 100))
    ) page
  ), '[]'::jsonb) END
$$;

REVOKE ALL ON FUNCTION
  ctx.production_active_held_reservations(uuid, integer),
  ctx.production_gateway_status_context(uuid),
  ctx.production_gateway_client_endpoints(integer, integer)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ctx.production_active_held_reservations(uuid, integer) TO sw_service_w;
GRANT EXECUTE ON FUNCTION ctx.production_gateway_status_context(uuid) TO sw_service_r, sw_service_w, sw_web_r;
GRANT EXECUTE ON FUNCTION ctx.production_gateway_client_endpoints(integer, integer) TO sw_service_r, sw_web_r;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
