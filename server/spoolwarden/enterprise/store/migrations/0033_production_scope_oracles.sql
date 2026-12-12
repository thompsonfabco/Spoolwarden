-- kind: expand
-- Production scope: a caller outside a row's scope learns nothing about it.
--   RTA-X0190  maintenance complete and override: out of scope is not_found, the same as an unknown due id
-- Signatures, owners and grants of the replaced functions are unchanged.

-- RTA-X0190
CREATE OR REPLACE FUNCTION api.production_maintenance_complete(
  p_due_id uuid,
  p_checklist_result jsonb,
  p_calibration_ref text DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  d production.maintenance_due%ROWTYPE;
  s production.maintenance_schedule%ROWTYPE;
  actor text;
  v_p_owner text;
  v_p_project text;
  v_p_pool text;
  v_log_id uuid;
  v_cur_val numeric(18, 3) := 0;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO d FROM production.maintenance_due WHERE due_id = p_due_id FOR UPDATE;
  IF d.due_id IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_readiness_actor('production.maintenance.manage', d.owner_id);
  IF actor IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT p.owner_id, p.project_id, p.pool_id
  INTO v_p_owner, v_p_project, v_p_pool
  FROM production.printer_profile p
  WHERE p.printer_id = d.printer_id;
  IF NOT FOUND OR NOT ctx.production_scope_match(v_p_owner, v_p_project, v_p_pool) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF p_checklist_result IS NULL OR jsonb_typeof(p_checklist_result) NOT IN ('object', 'array') THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF d.state = 'completed' THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  SELECT * INTO STRICT s FROM production.maintenance_schedule WHERE schedule_id = d.schedule_id FOR UPDATE;

  IF s.trigger_kind <> 'calendar_days' THEN
    SELECT coalesce(mc.total_value, 0) INTO v_cur_val
    FROM production.maintenance_counter mc
    WHERE mc.printer_id = s.printer_id AND mc.counter_kind = s.trigger_kind;
    v_cur_val := coalesce(v_cur_val, 0);
  END IF;

  INSERT INTO production.maintenance_service_log (
    schedule_id, printer_id, owner_id, project_key, checklist_version,
    checklist_result, calibration_ref, actor, recorded_at
  ) VALUES (
    s.schedule_id, s.printer_id, s.owner_id, s.project_key, s.checklist_version,
    p_checklist_result, nullif(p_calibration_ref, ''), actor, v_now
  )
  RETURNING log_id INTO v_log_id;

  UPDATE production.maintenance_due
  SET state = 'completed',
      completion_ref = v_log_id,
      updated_at = v_now
  WHERE due_id = p_due_id;

  UPDATE production.maintenance_schedule
  SET last_service_counter = v_cur_val,
      last_service_at = v_now,
      updated_at = v_now
  WHERE schedule_id = s.schedule_id;

  RETURN jsonb_build_object('outcome', 'ok', 'log_id', v_log_id, 'due_id', p_due_id);
END $$;

-- RTA-X0190
CREATE OR REPLACE FUNCTION api.production_maintenance_override(
  p_due_id uuid,
  p_reason text,
  p_expires_at timestamptz
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  d production.maintenance_due%ROWTYPE;
  actor text;
  v_p_owner text;
  v_p_project text;
  v_p_pool text;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF ctx.production_readiness_actor('production.maintenance.manage', NULL) IS NULL THEN
    RETURN '{"outcome":"denied"}'::jsonb;
  END IF;
  SELECT * INTO d FROM production.maintenance_due WHERE due_id = p_due_id FOR UPDATE;
  IF d.due_id IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  actor := ctx.production_readiness_actor('production.maintenance.manage', d.owner_id);
  IF actor IS NULL THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  SELECT p.owner_id, p.project_id, p.pool_id
  INTO v_p_owner, v_p_project, v_p_pool
  FROM production.printer_profile p
  WHERE p.printer_id = d.printer_id;
  IF NOT FOUND OR NOT ctx.production_scope_match(v_p_owner, v_p_project, v_p_pool) THEN
    RETURN '{"outcome":"not_found"}'::jsonb;
  END IF;
  IF p_reason IS NULL OR length(btrim(p_reason)) NOT BETWEEN 1 AND 512
    OR p_expires_at IS NULL OR p_expires_at <= v_now THEN
    RETURN '{"outcome":"invalid"}'::jsonb;
  END IF;
  IF d.state = 'completed' THEN
    RETURN '{"outcome":"conflict"}'::jsonb;
  END IF;

  UPDATE production.maintenance_due
  SET state = 'overridden',
      override_reviewer = actor,
      override_reason = p_reason,
      override_expires_at = p_expires_at,
      updated_at = v_now
  WHERE due_id = p_due_id;

  RETURN jsonb_build_object('outcome', 'ok', 'due_id', p_due_id, 'state', 'overridden');
END $$;
