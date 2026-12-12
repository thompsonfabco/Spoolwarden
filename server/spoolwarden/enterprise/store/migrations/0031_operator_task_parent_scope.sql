-- kind: expand
-- Operator task creation checks that the plate, attempt and work order it names belong to the owner and project
-- the task is filed under (RTA-X0035). Signature, owner and grants are unchanged.

CREATE OR REPLACE FUNCTION api.production_operator_task_create(
  p_task_kind text,
  p_printer text,
  p_plate uuid,
  p_attempt uuid,
  p_work_order uuid,
  p_escalate_after timestamptz,
  p_evidence jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  actor text;
  pr production.printer_profile%ROWTYPE;
  pg production.printer_guard%ROWTYPE;
  v_owner text;
  v_project text := '';
  v_pool text;
  v_config_revision bigint;
  v_task_id uuid;
  res jsonb;
BEGIN
  actor := ctx.production_readiness_actor('production.fleet.ready', NULL);
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_task_kind NOT IN ('bed_clearance', 'material_load', 'qa_inspection', 'rework_review', 'shift_handoff') THEN
    RETURN '{"outcome":"invalid"}';
  END IF;
  PERFORM ctx.production_set_operator_scope(true);
  BEGIN
    IF p_printer IS NOT NULL THEN
      SELECT * INTO pr FROM production.printer_profile WHERE printer_id = p_printer;
      IF NOT FOUND THEN res := '{"outcome":"not_found"}'; END IF;
      IF res IS NULL THEN
        SELECT * INTO pg FROM production.printer_guard WHERE printer_id = p_printer;
        SELECT q.configuration_revision INTO v_config_revision
          FROM production.profile_qualification q
          WHERE q.printer_id = pr.printer_id
            AND q.profile_revision = pr.revision
            AND q.registration_generation = pr.registry_generation
            AND q.configuration_digest = pr.config_digest
            AND q.configuration_revision >= pr.configuration_floor
          ORDER BY q.configuration_revision DESC, q.reviewed_at DESC
          LIMIT 1;
        v_owner := pr.owner_id;
        v_project := coalesce(pr.project_id, '');
        v_pool := pr.pool_id;
      END IF;
    ELSE
      v_owner := actor;
    END IF;
    IF res IS NULL AND NOT ctx.production_operator_scope_match(v_owner, nullif(v_project, ''), v_pool) THEN
      res := '{"outcome":"denied"}';
    END IF;

    -- the parents named by the caller must belong to the owner and project the task is filed under; a parent of
    -- another owner or project reads as not found, the same as one that does not exist
    IF res IS NULL AND p_plate IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.plate pl
       WHERE pl.plate_id = p_plate AND pl.owner_id = v_owner AND pl.project_key = coalesce(v_project, '')
    ) THEN
      res := '{"outcome":"not_found"}';
    END IF;
    IF res IS NULL AND p_attempt IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.attempt at
       WHERE at.attempt_id = p_attempt AND at.owner_id = v_owner AND at.project_key = coalesce(v_project, '')
         AND (p_plate IS NULL OR at.plate_id = p_plate)
    ) THEN
      res := '{"outcome":"not_found"}';
    END IF;
    IF res IS NULL AND p_work_order IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM production.work_order wo
       WHERE wo.work_order_id = p_work_order AND wo.owner_id = v_owner AND wo.project_key = coalesce(v_project, '')
    ) THEN
      res := '{"outcome":"not_found"}';
    END IF;

    IF res IS NULL THEN
      INSERT INTO production.operator_task(
        owner_id, project_key, pool_id, printer_id, plate_id, attempt_id, work_order_id,
        task_kind, state, printer_generation, idle_epoch, config_revision, evidence, escalate_after
      ) VALUES (
        v_owner, v_project, v_pool, p_printer, p_plate, p_attempt, p_work_order,
        p_task_kind, 'open', pg.generation, pg.idle_epoch, v_config_revision, p_evidence, p_escalate_after
      ) RETURNING task_id INTO v_task_id;

      res := jsonb_build_object('outcome', 'ok', 'task_id', v_task_id, 'state', 'open', 'revision', 1);
    END IF;
  EXCEPTION WHEN OTHERS THEN
    PERFORM ctx.production_set_operator_scope(false);
    RAISE;
  END;
  PERFORM ctx.production_set_operator_scope(false);
  RETURN res;
END $$;
REVOKE ALL ON FUNCTION api.production_operator_task_create(text, text, uuid, uuid, uuid, timestamptz, jsonb) FROM PUBLIC;
