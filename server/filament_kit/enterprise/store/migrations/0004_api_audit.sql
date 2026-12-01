-- 0004_api_audit.sql
-- kind: expand
-- release: 0.6.12
-- Audit hash-chain functions, event append API, SIEM target cursor API, and monthly partition helper.

GRANT USAGE ON SCHEMA api, audit, ctx TO sw_api;
GRANT CREATE ON SCHEMA api, audit TO sw_api;
SET ROLE sw_api;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE FUNCTION audit._f(t text) RETURNS text
LANGUAGE sql IMMUTABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT octet_length(coalesce(t, ''))::text || ':' || coalesce(t, '')
$$;

CREATE FUNCTION audit.payload_v2(
  p_id bigint,
  p_at timestamptz,
  p_kind text,
  p_severity text,
  p_subject text[],
  p_actor text[],
  p_condition text[],
  p_undo_of bigint,
  p_names text[],
  p_values text[]
) RETURNS bytea
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT convert_to(
    'sw-event-v2|'
    || audit._f(p_id::text)
    || audit._f(to_char(p_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
    || audit._f(p_kind)
    || audit._f(p_severity)
    || audit._f(p_subject[1]) || audit._f(p_subject[2]) || audit._f(p_subject[3])
    || audit._f(p_actor[1]) || audit._f(p_actor[2]) || audit._f(p_actor[3])
    || audit._f(p_condition[1]) || audit._f(p_condition[2])
    || audit._f(p_undo_of::text)
    || audit._f(cardinality(coalesce(p_names, '{}'))::text)
    || coalesce(
         (SELECT string_agg(audit._f(n) || audit._f(v), '' ORDER BY n COLLATE "C")
            FROM unnest(coalesce(p_names, '{}'), coalesce(p_values, '{}')) AS x(n, v)),
         ''
       ),
    'UTF8'
  )
$$;

CREATE FUNCTION api.kind_security(p_kinds text[])
RETURNS TABLE (name text, security boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT k.name, k.security
    FROM audit.kind k
   WHERE k.name = ANY (p_kinds)
$$;

CREATE FUNCTION api.event_append(
  p_at timestamptz,
  p_kind text,
  p_severity text,
  p_subject text[],
  p_actor text[],
  p_condition text[],
  p_undo_of bigint,
  p_names text[],
  p_values text[],
  p_spool_id uuid
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  k audit.kind%ROWTYPE;
  h audit.chain_head%ROWTYPE;
  nid bigint;
  pay bytea;
  hh bytea;
  v_at timestamptz;
  v_subj_type text;
  v_subj_id text;
  v_subj_name text;
  v_act_type text;
  v_act_id text;
  v_act_name text;
  v_cond_key text;
  v_cond_state text;
  v_names text[];
  v_values text[];
  v_helper boolean;
  v_stored_at timestamptz;
  v_raised_by name;
  v_by_helper boolean;
BEGIN
  SELECT * INTO k FROM audit.kind WHERE name = p_kind;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'unknown event kind' USING ERRCODE = '22023';
  END IF;

  -- the writer is the login role (session_user), never what the caller says: the owner's own kinds (chain merges,
  -- prunes, restores) are never appended here, root's kinds and the command line's actor only by the root helper
  v_helper := EXISTS (
    SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w' AND pr.role = session_user
  ) OR (
    NOT EXISTS (SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w')
    AND session_user = 'sw_helper_w'
  );
  IF k.writer = 'owner' OR (k.writer = 'helper' AND NOT v_helper) THEN
    RAISE EXCEPTION 'event kind not permitted for this writer' USING ERRCODE = '42501';
  END IF;

  IF p_subject IS NULL OR cardinality(p_subject) < 1 OR p_subject[1] IS NULL OR p_subject[1] = '' THEN
    RAISE EXCEPTION 'bad subject' USING ERRCODE = '22023';
  END IF;

  IF p_actor IS NULL OR cardinality(p_actor) < 1 OR p_actor[1] IS NULL OR p_actor[1] = '' THEN
    RAISE EXCEPTION 'bad actor' USING ERRCODE = '22023';
  END IF;

  -- an actor type is one lower-case word, so 'CLI', 'cli ' or 'Cli' cannot pass for a different one
  IF p_actor[1] !~ '^[a-z][a-z_]{0,31}$' THEN
    RAISE EXCEPTION 'bad actor' USING ERRCODE = '22023';
  END IF;

  IF p_actor[1] = 'cli' AND NOT v_helper THEN
    RAISE EXCEPTION 'actor not permitted for this writer' USING ERRCODE = '42501';
  END IF;

  -- the hashed time stays in a range every reader formats the same way
  IF p_at IS NOT NULL
     AND (p_at < timestamptz '2000-01-01 00:00:00+00' OR p_at > statement_timestamp() + interval '1 day') THEN
    RAISE EXCEPTION 'bad event time' USING ERRCODE = '22023';
  END IF;

  IF p_condition IS NOT NULL THEN
    IF cardinality(p_condition) <> 2
       OR p_condition[1] IS NULL OR p_condition[1] = ''
       OR p_condition[2] NOT IN ('raised', 'cleared') THEN
      RAISE EXCEPTION 'bad condition' USING ERRCODE = '22023';
    END IF;
    -- a kind raises or clears only the conditions of its own base (condition.cleared: any key, clearing only)
    IF k.condition IS NULL
       OR (p_condition[2] = 'raised' AND k.condition <> 'raises')
       OR (p_condition[2] = 'cleared' AND k.condition <> 'clears')
       OR (k.condition_base IS NOT NULL
           AND p_condition[1] <> k.condition_base
           AND left(p_condition[1], length(k.condition_base) + 1) <> k.condition_base || ':') THEN
      RAISE EXCEPTION 'condition not owned by this kind' USING ERRCODE = '22023';
    END IF;
    v_cond_key := p_condition[1];
    v_cond_state := p_condition[2];
  END IF;

  IF p_spool_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM audit.spool_seen WHERE spool_id = p_spool_id AND written_by = session_user
  ) THEN
    RETURN NULL;
  END IF;

  v_at := coalesce(p_at, statement_timestamp());
  v_subj_type := p_subject[1];
  v_subj_id := coalesce(p_subject[2], '');
  v_subj_name := coalesce(p_subject[3], '');
  v_act_type := p_actor[1];
  v_act_id := coalesce(p_actor[2], '');
  v_act_name := coalesce(p_actor[3], '');
  v_names := coalesce(p_names, '{}');
  v_values := coalesce(p_values, '{}');

  SELECT * INTO h FROM audit.chain_head FOR UPDATE;

  IF p_spool_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM audit.spool_seen WHERE spool_id = p_spool_id AND written_by = session_user
  ) THEN
    RETURN NULL;
  END IF;

  nid := h.last_id + 1;
  -- ids and storage times advance together under the head lock, so a higher id never lands in an older partition
  v_stored_at := greatest(clock_timestamp(), h.last_stored_at);

  -- a condition the root helper raised is cleared by the root helper only: another writer's clear is stored as
  -- clear_refused and the condition stays raised; a raise keeps the helper as its raiser
  IF v_cond_state IS NOT NULL THEN
    SELECT c.raised_by INTO v_raised_by FROM audit.condition c WHERE c.key = v_cond_key;
    v_by_helper := v_raised_by IS NOT NULL AND (
      EXISTS (
        SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w' AND pr.role = v_raised_by
      ) OR (
        NOT EXISTS (SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w')
        AND v_raised_by = 'sw_helper_w'
      )
    );
    IF v_cond_state = 'cleared' AND v_by_helper AND NOT v_helper THEN
      v_cond_state := 'clear_refused';
    END IF;
    IF NOT (v_by_helper AND NOT v_helper) THEN
      v_raised_by := session_user;
    END IF;
  END IF;

  IF k.security THEN
    pay := audit.payload_v2(
      nid,
      v_at,
      p_kind,
      p_severity,
      ARRAY[v_subj_type, v_subj_id, v_subj_name],
      ARRAY[v_act_type, v_act_id, v_act_name],
      CASE WHEN v_cond_key IS NOT NULL THEN ARRAY[v_cond_key, v_cond_state] ELSE NULL END,
      p_undo_of,
      v_names,
      v_values
    );
    hh := sha256(h.chain_hash || pay);
    UPDATE audit.chain_head SET last_id = nid, chain_id = nid, chain_hash = hh, last_stored_at = v_stored_at;
  ELSE
    UPDATE audit.chain_head SET last_id = nid, last_stored_at = v_stored_at;
  END IF;

  INSERT INTO audit.event (
    id, stored_at, at, kind, severity,
    subject_type, subject_id, subject_name,
    actor_type, actor_id, actor_name,
    actor_user_id, condition_key, condition_state, undo_of, security,
    value_names, value_values, chain_version, prev_hash, hash
  ) VALUES (
    nid, v_stored_at, v_at, p_kind, p_severity,
    v_subj_type, v_subj_id, v_subj_name,
    v_act_type, v_act_id, v_act_name,
    (SELECT ctx.user_id()), v_cond_key, v_cond_state, p_undo_of, k.security,
    v_names, v_values, 2,
    CASE WHEN k.security THEN h.chain_hash END,
    hh
  );

  IF v_cond_state = 'raised' THEN
    INSERT INTO audit.condition (
      key, state, event_id, event_at, event_kind, event_severity,
      subject_type, subject_id, subject_name,
      actor_type, actor_id, actor_name,
      value_names, value_values, raised_by
    ) VALUES (
      v_cond_key, 'raised', nid, v_at, p_kind, p_severity,
      v_subj_type, v_subj_id, v_subj_name,
      v_act_type, v_act_id, v_act_name,
      v_names, v_values, v_raised_by
    )
    -- set from the function's own values, not EXCLUDED: reading EXCLUDED.<col> needs SELECT on <col>, and
    -- sw_api holds SELECT on audit.condition(key, raised_by) only (the conflict target, the raiser, the DELETE)
    ON CONFLICT (key) DO UPDATE SET
      state = 'raised',
      event_id = nid,
      event_at = v_at,
      event_kind = p_kind,
      event_severity = p_severity,
      subject_type = v_subj_type,
      subject_id = v_subj_id,
      subject_name = v_subj_name,
      actor_type = v_act_type,
      actor_id = v_act_id,
      actor_name = v_act_name,
      value_names = v_names,
      value_values = v_values,
      raised_by = v_raised_by;
  ELSIF v_cond_state = 'cleared' THEN
    DELETE FROM audit.condition WHERE key = v_cond_key;
  END IF;

  IF p_spool_id IS NOT NULL THEN
    INSERT INTO audit.spool_seen (spool_id, event_id) VALUES (p_spool_id, nid);
  END IF;

  RETURN nid;
END $$;

CREATE FUNCTION api.siem_target_update(
  p_target text,
  p_last_id bigint,
  p_failures integer,
  p_gaps integer,
  p_anchored_at timestamptz,
  p_anchor_event_id bigint,
  p_retry_at timestamptz,
  p_stuck_id bigint,
  p_stuck_n integer,
  p_last_error text,
  p_generation bigint DEFAULT NULL
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  v_head bigint;
  v_cur bigint;
  v_last bigint;
BEGIN
  IF coalesce((SELECT ctx.task()), '') NOT IN ('siem', 'maintenance') THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_target IS NULL OR p_target NOT IN ('syslog', 'webhook') THEN
    RAISE EXCEPTION 'bad target' USING ERRCODE = '22023';
  END IF;

  IF p_last_id IS NULL OR p_last_id < 0
     OR p_failures IS NULL OR p_failures < 0
     OR p_gaps IS NULL OR p_gaps < 0
     OR p_stuck_n IS NULL OR p_stuck_n < 0 THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  -- The cursor names an event the store holds or held: never past the newest id.
  SELECT h.last_id INTO v_head FROM audit.chain_head h;
  IF p_last_id > coalesce(v_head, 0) THEN
    RAISE EXCEPTION 'cursor past the newest event' USING ERRCODE = '22023';
  END IF;

  -- It only moves forward, so retention is never held back by a cursor moved behind what was delivered. The one
  -- way back: a cursor past the newest id (another store's, after a restore) starts again where the forwarder says.
  SELECT t.last_id INTO v_cur FROM audit.siem_target t WHERE t.target = p_target FOR UPDATE;
  IF v_cur IS NOT NULL AND v_cur <= coalesce(v_head, 0) THEN
    v_last := greatest(p_last_id, v_cur);
  ELSE
    v_last := p_last_id;
  END IF;

  INSERT INTO audit.siem_target (
    target, last_id, failures, gaps,
    anchored_at, anchor_event_id, retry_at,
    stuck_id, stuck_n, last_error, updated_at
  ) VALUES (
    p_target, v_last, p_failures, p_gaps,
    p_anchored_at, p_anchor_event_id, p_retry_at,
    p_stuck_id, p_stuck_n, left(coalesce(p_last_error, ''), 300), statement_timestamp()
  )
  ON CONFLICT (target) DO UPDATE SET
    last_id = EXCLUDED.last_id,
    failures = EXCLUDED.failures,
    gaps = EXCLUDED.gaps,
    anchored_at = EXCLUDED.anchored_at,
    anchor_event_id = EXCLUDED.anchor_event_id,
    retry_at = EXCLUDED.retry_at,
    stuck_id = EXCLUDED.stuck_id,
    stuck_n = EXCLUDED.stuck_n,
    last_error = EXCLUDED.last_error,
    updated_at = EXCLUDED.updated_at;
END $$;

-- Execute every GRANT/REVOKE on sw_api-owned functions before RESET ROLE (sw_owner has INHERIT FALSE).
REVOKE ALL ON FUNCTION audit._f(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit._f(text) TO sw_api, sw_owner;

REVOKE ALL ON FUNCTION audit.payload_v2(
  bigint, timestamptz, text, text, text[], text[], text[], bigint, text[], text[]
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit.payload_v2(
  bigint, timestamptz, text, text, text[], text[], text[], bigint, text[], text[]
) TO sw_api, sw_owner;

REVOKE ALL ON FUNCTION api.kind_security(text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.kind_security(text[]) TO sw_service_w, sw_helper_w;

REVOKE ALL ON FUNCTION api.event_append(
  timestamptz, text, text, text[], text[], text[], bigint, text[], text[], uuid
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.event_append(
  timestamptz, text, text, text[], text[], text[], bigint, text[], text[], uuid
) TO sw_service_w, sw_helper_w;

REVOKE ALL ON FUNCTION api.siem_target_update(
  text, bigint, integer, integer, timestamptz, bigint, timestamptz, bigint, integer, text, bigint
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.siem_target_update(
  text, bigint, integer, integer, timestamptz, bigint, timestamptz, bigint, integer, text, bigint
) TO sw_service_w;

RESET ROLE;
REVOKE CREATE ON SCHEMA api, audit FROM sw_api;

-- Owner-owned grants and chain_head seed guard.
GRANT EXECUTE ON FUNCTION audit.values_ok(text[], text[]) TO sw_api, sw_owner;

INSERT INTO audit.chain_head (singleton) VALUES (true) ON CONFLICT (singleton) DO NOTHING;
