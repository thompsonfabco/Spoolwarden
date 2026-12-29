-- kind: expand
-- D860: a reservation a restore holds as uncertain is settled by the person who settles its attempt, after that
-- attempt: 'released' gives the grams back, 'held' keeps them set aside until the print's usage is confirmed. No
-- spool weight is written by either.

CREATE OR REPLACE FUNCTION api.production_reconcile_reservation_resolve(
  p_reservation uuid, p_action text, p_evidence text
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  r production.material_reservation%ROWTYPE;
  a production.attempt%ROWTYPE;
  pr production.printer_profile%ROWTYPE;
  v_event uuid;             -- the reconciliation row, so each settling has its own event key
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_execution_actor('reconcile', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  IF p_reservation IS NULL OR p_action IS NULL OR p_action NOT IN ('consumed', 'released', 'held')
     OR p_evidence IS NULL OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 512 THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  PERFORM 1 FROM production.control WHERE singleton FOR UPDATE;
  SELECT * INTO r FROM production.material_reservation WHERE reservation_id = p_reservation;
  IF NOT FOUND THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT * INTO STRICT a FROM production.attempt WHERE attempt_id = r.attempt_id FOR UPDATE;
  SELECT * INTO STRICT pr FROM production.printer_profile WHERE printer_id = a.printer_id FOR SHARE;
  actor := ctx.production_execution_actor('reconcile', r.owner_id);
  IF actor IS NULL OR NOT ctx.production_scope_match(r.owner_id, nullif(r.project_key, ''), pr.pool_id) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  PERFORM 1 FROM production.spool_guard
  WHERE authority_id = r.authority_id AND spool_id = r.spool_id AND registration_marker = r.registration_marker
  FOR UPDATE;
  SELECT * INTO STRICT r FROM production.material_reservation WHERE reservation_id = p_reservation FOR UPDATE;
  -- The attempt and its claim are settled first. Grams come back only once no claim holds the printer, and are not
  -- kept for a print that never started: nothing would ever end that reservation.
  IF r.state <> 'uncertain'
     OR production.attempt_phase(a.state, a.no_start_proven) = 'uncertain'
     OR EXISTS(SELECT 1 FROM production.execution_claim c WHERE c.attempt_id = a.attempt_id
               AND (c.state = 'uncertain' OR (p_action <> 'held' AND c.state <> 'released')))
     OR (p_action = 'held' AND production.attempt_phase(a.state, a.no_start_proven) = 'not_started') THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  UPDATE production.material_reservation
  SET state = p_action, discrepancy_reason = NULL
  WHERE reservation_id = p_reservation;

  INSERT INTO production.reservation_reconciliation_event (
    reservation_id, attempt_id, owner_id, project_key, event_kind, delta_g,
    actor_id, evidence, occurred_at
  ) VALUES (
    r.reservation_id, r.attempt_id, r.owner_id, r.project_key,
    'reviewer_resolved', 0, actor, btrim(p_evidence), v_now
  ) RETURNING reconciliation_id INTO v_event;

  INSERT INTO production.private_event(kind, owner_id, project_id, pool_id, printer_id, occurred_at, source, source_key, payload)
    VALUES ('reservation.changed', r.owner_id, nullif(r.project_key, ''), pr.pool_id, a.printer_id, v_now,
      'manual_reconcile', p_reservation::text || '/' || v_event::text,
      jsonb_build_object('reservation_id', p_reservation, 'attempt_id', r.attempt_id, 'state', p_action,
                         'actor_id', actor, 'evidence', btrim(p_evidence)));

  RETURN jsonb_build_object('outcome', 'ok', 'reservation_id', p_reservation, 'state', p_action);
END $$;
REVOKE ALL ON FUNCTION api.production_reconcile_reservation_resolve(uuid, text, text) FROM PUBLIC;
