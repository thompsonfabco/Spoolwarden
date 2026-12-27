-- kind: expand
-- The queue page asks who the caller is once per statement instead of once per job. PostgreSQL 16 prepares the body
-- of an SQL function anew at each call from another, so the page ran into the statement limit below 2,000 jobs.
-- The jobs a caller sees are the same.

GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET ROLE sw_ctx;

CREATE OR REPLACE FUNCTION ctx.production_jobs_queue(p_status text, p_offset integer, p_limit integer) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_offset integer := greatest(coalesce(p_offset, 0), 0);
  v_limit integer := greatest(1, least(coalesce(p_limit, 50), 200));
  v_total integer;
  v_jobs jsonb;
  v_user text;      -- the caller, read once for the statement
  v_all boolean;    -- the caller sees every owner's jobs, decided once for the statement
BEGIN
  IF ctx.kind() IS DISTINCT FROM 'user' OR NOT ctx.has('production.jobs.view', 1::smallint) THEN
    RETURN NULL;
  END IF;
  IF p_status IS NOT NULL AND p_status NOT IN (
    'all', 'awaiting_approval', 'held', 'queued', 'assigned', 'executing',
    'quality_review', 'rework_required', 'uncertain', 'recovery_held', 'accepted', 'cancelled'
  ) THEN
    RETURN NULL;
  END IF;
  -- ctx.production_visible(j.owner_id) in two parts: the caller's here, the job's in each WHERE.
  v_user := ctx.user_id();
  v_all := ctx.production_manage_all();

  SELECT count(*)::integer INTO v_total
  FROM production.job j
  JOIN production.artifact a ON a.artifact_id = j.artifact_id
  WHERE v_user IS NOT NULL AND (j.owner_id = v_user OR v_all)
    AND ctx.production_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
    AND (
      p_status IS NULL OR p_status = 'all'
      OR (p_status = 'recovery_held' AND j.recovery_held)
      OR (p_status = 'uncertain' AND EXISTS (
        SELECT 1 FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        WHERE p.job_id = j.job_id
          AND (att.state = 'uncertain' OR EXISTS (
            SELECT 1 FROM production.command_intent ci
            WHERE ci.attempt_id = att.attempt_id AND ci.state = 'uncertain'
          ))
      ))
      OR (p_status = 'held' AND (
        EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'held')
        OR production.artifact_blob_held(j.artifact_id)
      ))
      OR (p_status IN ('awaiting_approval', 'queued', 'assigned', 'executing', 'quality_review', 'rework_required', 'accepted', 'cancelled')
          AND EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = p_status))
    );

  SELECT coalesce(jsonb_agg(row_obj), '[]'::jsonb) INTO v_jobs
  FROM (
    SELECT jsonb_build_object(
      'id', j.job_id,
      'job_id', j.job_id,
      'artifact_id', j.artifact_id,
      'artifact_digest_suffix', right(a.digest, 12),
      'created_at', j.created_at,
      'destination', j.destination,
      'revision', j.revision,
      'recovery_held', j.recovery_held,
      'recovery_disposition', j.recovery_disposition,
      'counts', coalesce(
        (SELECT jsonb_object_agg(s.state, s.cnt)
         FROM (
           SELECT p.state, count(*)::integer AS cnt
           FROM production.plate p
           WHERE p.job_id = j.job_id
           GROUP BY p.state
         ) s),
        '{}'::jsonb
      ),
      'hold_reason', coalesce(
        (SELECT CASE WHEN jr.action = 'hold' THEN nullif(jr.reason, '') ELSE NULL END
         FROM production.job_review jr
         WHERE jr.job_id = j.job_id
         ORDER BY jr.revision DESC
         LIMIT 1),
        (SELECT h.reason FROM production.artifact_blob_hold h WHERE h.digest = a.digest AND h.resolved_at IS NULL),
        CASE WHEN j.recovery_held THEN 'recovery_hold' END,
        CASE WHEN EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'held') THEN 'preflight_hold' END
      ),
      'requested_quantity', coalesce((SELECT sum(p.expected_quantity)::integer FROM production.plate p WHERE p.job_id = j.job_id), 0),
      'accepted_quantity', coalesce((SELECT sum(p.expected_quantity)::integer FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'accepted'), 0),
      'unresolved_attempts_count', coalesce((
        SELECT count(*)::integer
        FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        WHERE p.job_id = j.job_id AND att.state NOT IN ('completed', 'failed', 'cancelled')
      ), 0),
      'uncertain_count', coalesce((
        SELECT count(*)::integer
        FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        WHERE p.job_id = j.job_id
          AND (att.state = 'uncertain' OR EXISTS (
            SELECT 1 FROM production.command_intent ci
            WHERE ci.attempt_id = att.attempt_id AND ci.state = 'uncertain'
          ))
      ), 0),
      'latest_command', (
        SELECT jsonb_build_object(
          'command_id', ci.command_id,
          'attempt_id', ci.attempt_id,
          'plate_id', att.plate_id,
          'printer_id', att.printer_id,
          'action', ci.action,
          'state', ci.state,
          'revision', ci.revision,
          'created_at', ci.created_at
        )
        FROM production.plate p
        JOIN production.attempt att ON att.plate_id = p.plate_id
        JOIN production.command_intent ci ON ci.attempt_id = att.attempt_id
        WHERE p.job_id = j.job_id
        ORDER BY ci.created_at DESC, ci.command_id DESC
        LIMIT 1
      )
    ) AS row_obj
    FROM production.job j
    JOIN production.artifact a ON a.artifact_id = j.artifact_id
    WHERE v_user IS NOT NULL AND (j.owner_id = v_user OR v_all)
      AND ctx.production_scope_match(j.owner_id, nullif(j.project_key, ''), NULL)
      AND (
        p_status IS NULL OR p_status = 'all'
        OR (p_status = 'recovery_held' AND j.recovery_held)
        OR (p_status = 'uncertain' AND EXISTS (
          SELECT 1 FROM production.plate p
          JOIN production.attempt att ON att.plate_id = p.plate_id
          WHERE p.job_id = j.job_id
            AND (att.state = 'uncertain' OR EXISTS (
              SELECT 1 FROM production.command_intent ci
              WHERE ci.attempt_id = att.attempt_id AND ci.state = 'uncertain'
            ))
        ))
        OR (p_status = 'held' AND (
          EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = 'held')
          OR production.artifact_blob_held(j.artifact_id)
        ))
        OR (p_status IN ('awaiting_approval', 'queued', 'assigned', 'executing', 'quality_review', 'rework_required', 'accepted', 'cancelled')
            AND EXISTS (SELECT 1 FROM production.plate p WHERE p.job_id = j.job_id AND p.state = p_status))
      )
    ORDER BY j.created_at DESC, j.job_id DESC
    OFFSET v_offset LIMIT v_limit
  ) rows;

  RETURN jsonb_build_object(
    'jobs', v_jobs,
    'count', jsonb_array_length(v_jobs),
    'total', v_total,
    'more', (v_offset + jsonb_array_length(v_jobs)) < v_total
  );
END $$;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;
