-- Undo of 0081_w01_reservation_release.sql

CREATE OR REPLACE FUNCTION api.production_reconcile_reservation_resolve(
  p_reservation uuid, p_action text, p_evidence text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  r production.material_reservation%ROWTYPE;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_usage_actor(true, NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_action NOT IN ('consumed', 'released')
     OR p_evidence IS NULL OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR SHARE;
  SELECT * INTO r FROM production.material_reservation WHERE reservation_id = p_reservation FOR UPDATE;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_usage_actor(true, r.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), NULL) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF r.state <> 'uncertain' THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  PERFORM 1 FROM production.spool_guard
  WHERE authority_id = r.authority_id AND spool_id = r.spool_id AND registration_marker = r.registration_marker
  FOR UPDATE;

  UPDATE production.material_reservation
  SET state = p_action, discrepancy_reason = NULL
  WHERE reservation_id = p_reservation;

  INSERT INTO production.reservation_reconciliation_event (
    reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
    actor_id, evidence, occurred_at
  ) VALUES (
    r.reservation_id, r.attempt_id, r.owner_id, r.project_key,
    'reviewer_resolved', 0, actor, btrim(p_evidence), v_now
  );

  RETURN jsonb_build_object('outcome', 'ok', 'reservation_id', p_reservation, 'state', p_action);
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_reservation_resolve(uuid, text, text) FROM PUBLIC;
