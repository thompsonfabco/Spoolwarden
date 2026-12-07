-- kind: expand
ALTER TABLE production.circuit_profile ADD COLUMN site_evidence text
  CHECK(length(btrim(site_evidence)) BETWEEN 1 AND 1000);
GRANT CREATE ON SCHEMA ctx TO sw_ctx;
SET LOCAL ROLE sw_ctx;
CREATE FUNCTION ctx.production_circuit_admin_actor() RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  WITH latest AS (SELECT xmlparse(document document) AS doc FROM policy.document ORDER BY version DESC LIMIT 1),
  requirements AS (
    SELECT coalesce(overrides.aal,1) AS aal,
           least(coalesce(nullif(((xpath('/enterprise-policy/sessions/@root_op_max_age_s',
             doc))[1]::text)::int,0),900), overrides.age_s, nullif(((xpath('/enterprise-policy/step_up/@admin_max_age_s',
             doc))[1]::text)::int,0)) AS age_s
      FROM latest LEFT JOIN LATERAL (
        SELECT rule.aal,nullif(rule.max_age,0) AS age_s
          FROM XMLTABLE('/enterprise-policy/step_up/function[@name="production.circuits.manage"]'
            PASSING doc COLUMNS aal integer PATH '@aal', max_age integer PATH '@max_age_s', level text PATH '@level') rule
         WHERE rule.level IS NULL OR rule.level='RW'
         ORDER BY rule.level NULLS LAST LIMIT 1
      ) overrides ON true
  )
  SELECT ctx.user_id() FROM requirements JOIN auth.session s ON s.id=(ctx._get())[6]
    WHERE ctx.kind()='user' AND ctx.has('production.circuits.manage',2::smallint)
      AND ctx._floor_ok_p(ctx._get(),'admin_function',false) AND s.aal>=requirements.aal
      AND s.auth_time BETWEEN statement_timestamp()-make_interval(secs=>requirements.age_s) AND statement_timestamp()
$$;
REVOKE ALL ON FUNCTION ctx.production_circuit_admin_actor() FROM PUBLIC;

-- Only a complete authorized profile may be disclosed. Unmanaged loads are retained in every static sum.
CREATE FUNCTION ctx.production_circuit_visible(p_id uuid) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT ctx.kind()='user' AND ctx.has('production.circuits.manage',1::smallint)
    AND ctx.production_scope_mode() IN (0,1) AND EXISTS(
    SELECT FROM production.circuit_guard g JOIN production.circuit_profile c USING(circuit_id,revision)
    WHERE g.circuit_id=p_id
    AND (
      (EXISTS(SELECT FROM production.circuit_binding b
          WHERE (b.circuit_id,b.revision)=(g.circuit_id,g.revision) AND b.printer_id IS NOT NULL)
        AND NOT EXISTS(SELECT FROM production.circuit_binding b WHERE (b.circuit_id,b.revision)=(g.circuit_id,g.revision)
          AND b.printer_id IS NOT NULL AND NOT EXISTS(SELECT FROM production.printer_profile p
            WHERE p.printer_id=b.printer_id AND ctx.production_visible(p.owner_id)
              AND ctx.production_scope_match(p.owner_id,p.project_id,p.pool_id))))
      OR
      (NOT EXISTS(SELECT FROM production.circuit_binding b
          WHERE (b.circuit_id,b.revision)=(g.circuit_id,g.revision) AND b.printer_id IS NOT NULL)
        AND EXISTS(SELECT 1 FROM (
          SELECT max(b0.revision) AS rev FROM production.circuit_binding b0
          WHERE b0.circuit_id=g.circuit_id AND b0.printer_id IS NOT NULL
        ) prev WHERE prev.rev IS NOT NULL AND NOT EXISTS(
          SELECT FROM production.circuit_binding b WHERE (b.circuit_id,b.revision)=(g.circuit_id,prev.rev)
            AND b.printer_id IS NOT NULL AND NOT EXISTS(SELECT FROM production.printer_profile p
              WHERE p.printer_id=b.printer_id AND ctx.production_visible(p.owner_id)
                AND ctx.production_scope_match(p.owner_id,p.project_id,p.pool_id)))))))
$$;
REVOKE ALL ON FUNCTION ctx.production_circuit_visible(uuid) FROM PUBLIC;

CREATE FUNCTION ctx.production_circuit_list() RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN ctx.kind()='user' AND ctx.has('production.circuits.manage',1::smallint)
    THEN jsonb_build_object('outcome','ok','circuits',coalesce((SELECT jsonb_agg(jsonb_build_object(
      'id',c.circuit_id,'revision',c.revision,'usable_budget_w',c.usable_budget_w,'external_allowance_w',c.external_allowance_w,
      'member_list_complete',c.member_list_complete,'site_evidence',c.site_evidence,'members',(
        SELECT coalesce(jsonb_agg(jsonb_build_object('member_id',b.member_id,'printer_id',b.printer_id,'max_input_w',b.max_input_w)
          ORDER BY b.member_id),'[]'::jsonb) FROM production.circuit_binding b WHERE (b.circuit_id,b.revision)=(c.circuit_id,c.revision)))
      ORDER BY c.circuit_id) FROM production.circuit_guard g JOIN production.circuit_profile c USING(circuit_id,revision)
      WHERE ctx.production_circuit_visible(g.circuit_id)),'[]'::jsonb))
    ELSE '{"outcome":"denied"}'::jsonb END
$$;
REVOKE ALL ON FUNCTION ctx.production_circuit_list() FROM PUBLIC;
RESET ROLE;
REVOKE CREATE ON SCHEMA ctx FROM sw_ctx;

-- The caller serializes the registry and holds all affected circuit and printer guards.
CREATE FUNCTION production.publish_circuit(p_id uuid,p_rev bigint,p_budget integer,p_allow integer,
  p_members jsonb,p_evidence text,p_actor text) RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  UPDATE production.readiness SET invalidated_at=clock_timestamp()
    WHERE invalidated_at IS NULL AND consumed_at IS NULL
      AND ((circuit_id=p_id AND circuit_revision<p_rev)
        OR printer_id IN (
          SELECT m->>'printer_id' FROM jsonb_array_elements(p_members) m WHERE m->>'printer_id' IS NOT NULL
          UNION
          SELECT b.printer_id FROM production.circuit_binding b JOIN production.circuit_guard g USING(circuit_id,revision)
            WHERE g.circuit_id=p_id AND b.printer_id IS NOT NULL));
  INSERT INTO production.circuit_profile(circuit_id,revision,usable_budget_w,external_allowance_w,
    member_list_complete,reviewer_id,site_evidence)
    VALUES(p_id,p_rev,p_budget,p_allow,p_members IS NOT NULL,p_actor,p_evidence);
  INSERT INTO production.circuit_binding(circuit_id,revision,member_id,printer_id,active,max_input_w)
    SELECT p_id,p_rev,m.member_id,m.printer_id,true,m.max_input_w FROM jsonb_to_recordset(p_members)
      AS m(member_id text,printer_id text,max_input_w integer);
  INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,printer_id,occurred_at,source,source_key,payload)
    SELECT 'policy.changed', p.owner_id, nullif(p.project_id, ''), p.pool_id, p.printer_id, clock_timestamp(),
      'circuit_review', p_id||':'||p_rev||':'||p.printer_id,
      jsonb_build_object('circuit_id',p_id,'revision',p_rev,'usable_budget_w',p_budget,
        'external_allowance_w',p_allow,'member_count',jsonb_array_length(p_members),
        'removed',NOT EXISTS(SELECT 1 FROM jsonb_array_elements(p_members) m WHERE m->>'printer_id'=p.printer_id))
    FROM production.printer_profile p
    WHERE p.printer_id IN (
      SELECT m->>'printer_id' FROM jsonb_array_elements(p_members) m WHERE m->>'printer_id' IS NOT NULL
      UNION
      SELECT b.printer_id FROM production.circuit_binding b JOIN production.circuit_guard g USING(circuit_id,revision)
        WHERE g.circuit_id=p_id AND b.printer_id IS NOT NULL
    )
    ORDER BY p.printer_id;
  INSERT INTO production.circuit_guard VALUES(p_id,p_rev) ON CONFLICT(circuit_id) DO UPDATE SET revision=excluded.revision;
END $$;
REVOKE ALL ON FUNCTION production.publish_circuit(uuid,bigint,integer,integer,jsonb,text,text) FROM PUBLIC;

CREATE FUNCTION api.production_review_circuit(p_id uuid,p_expected bigint,p_budget integer,p_allow integer,
  p_members jsonb,p_from uuid,p_from_rev bigint,p_evidence text) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,pg_temp AS $$
DECLARE actor text:=ctx.production_circuit_admin_actor(); target uuid:=coalesce(p_id,gen_random_uuid());
  current_profile production.circuit_profile%ROWTYPE; source_profile production.circuit_profile%ROWTYPE;
  next_members jsonb; remaining jsonb; affected text[]; item jsonb; watts numeric; moved integer;
BEGIN
  IF actor IS NULL THEN RETURN '{"outcome":"denied"}'; END IF;
  IF p_evidence IS NULL OR length(btrim(p_evidence)) NOT BETWEEN 1 AND 1000 OR (p_from IS NULL)<>(p_from_rev IS NULL)
    OR (p_from IS NOT NULL AND (p_from=target OR p_from_rev<=0 OR p_members IS NULL)) THEN RETURN '{"outcome":"invalid"}'; END IF;
  PERFORM 1 FROM production.control WHERE singleton AND NOT recovery_hold FOR UPDATE;
  IF NOT FOUND THEN RETURN '{"outcome":"conflict"}'; END IF;
  PERFORM 1 FROM production.circuit_guard WHERE circuit_id IN(target,p_from) ORDER BY circuit_id FOR UPDATE;
  IF p_id IS NOT NULL THEN
    IF NOT ctx.production_circuit_visible(target) THEN RETURN '{"outcome":"not_found"}'; END IF;
    SELECT c.* INTO STRICT current_profile FROM production.circuit_guard g JOIN production.circuit_profile c USING(circuit_id,revision)
      WHERE g.circuit_id=target;
    IF p_expected IS DISTINCT FROM current_profile.revision THEN RETURN '{"outcome":"conflict"}'; END IF;
  ELSIF p_expected IS NOT NULL OR p_from IS NOT NULL THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF p_from IS NOT NULL THEN
    IF NOT ctx.production_circuit_visible(p_from) THEN RETURN '{"outcome":"not_found"}'; END IF;
    SELECT c.* INTO STRICT source_profile FROM production.circuit_guard g JOIN production.circuit_profile c USING(circuit_id,revision)
      WHERE g.circuit_id=p_from;
    IF p_from_rev<>source_profile.revision THEN RETURN '{"outcome":"conflict"}'; END IF;
  END IF;
  p_budget:=coalesce(p_budget,current_profile.usable_budget_w); p_allow:=coalesce(p_allow,current_profile.external_allowance_w);
  IF p_budget IS NULL OR p_budget<=0 OR p_allow IS NULL OR p_allow<0 THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF p_members IS NULL THEN
    IF current_profile.member_list_complete IS DISTINCT FROM true THEN RETURN '{"outcome":"invalid"}'; END IF;
    SELECT coalesce(jsonb_agg(jsonb_build_object('member_id',member_id,'printer_id',printer_id,'max_input_w',max_input_w)),'[]'::jsonb)
      INTO next_members FROM production.circuit_binding WHERE (circuit_id,revision)=(target,current_profile.revision);
  ELSE next_members:=p_members; END IF;
  IF jsonb_typeof(next_members) IS DISTINCT FROM 'array' THEN RETURN '{"outcome":"invalid"}'; END IF;
  IF jsonb_array_length(next_members) NOT BETWEEN (CASE WHEN p_members IS NULL THEN 0 ELSE 1 END) AND 256 THEN RETURN '{"outcome":"invalid"}'; END IF;
  watts:=p_allow;
  FOR item IN SELECT value FROM jsonb_array_elements(next_members) LOOP
    IF jsonb_typeof(item)<>'object' OR NOT (item ?& ARRAY['member_id','printer_id','max_input_w'])
      OR item-ARRAY['member_id','printer_id','max_input_w']<>'{}'::jsonb
      OR jsonb_typeof(item->'member_id')<>'string' OR length(btrim(item->>'member_id'))=0
      OR length(item->>'member_id') NOT BETWEEN 1 AND 160 OR item->>'member_id' ~ '[[:cntrl:]]'
      OR jsonb_typeof(item->'printer_id') NOT IN ('null','string')
      OR (jsonb_typeof(item->'printer_id')='string' AND length(btrim(item->>'printer_id')) NOT BETWEEN 1 AND 160)
      OR jsonb_typeof(item->'max_input_w')<>'number'
      OR (CASE WHEN item->>'max_input_w' ~ '^[1-9][0-9]{0,9}$'
        THEN (item->>'max_input_w')::bigint NOT BETWEEN 1 AND 2147483647 ELSE true END)
      THEN RETURN '{"outcome":"invalid"}'; END IF;
    watts:=watts+(item->>'max_input_w')::numeric;
  END LOOP;
  IF watts>p_budget OR (p_members IS NOT NULL AND NOT EXISTS(SELECT FROM jsonb_array_elements(next_members) m WHERE m->>'printer_id' IS NOT NULL))
    OR EXISTS(SELECT FROM jsonb_array_elements(next_members) m GROUP BY m->>'member_id' HAVING count(*)>1)
    OR EXISTS(SELECT FROM jsonb_array_elements(next_members) m WHERE m->>'printer_id' IS NOT NULL GROUP BY m->>'printer_id' HAVING count(*)>1)
    THEN RETURN '{"outcome":"invalid"}'; END IF;
  SELECT array_agg(DISTINCT printer ORDER BY printer) INTO affected FROM (
    SELECT m->>'printer_id' printer FROM jsonb_array_elements(next_members) m UNION ALL
    SELECT b.printer_id FROM production.circuit_binding b JOIN production.circuit_guard g USING(circuit_id,revision)
      WHERE g.circuit_id IN(target,p_from)) members WHERE printer IS NOT NULL;
  PERFORM 1 FROM production.printer_profile WHERE printer_id=ANY(affected) ORDER BY printer_id FOR SHARE;
  IF EXISTS(SELECT FROM unnest(affected) a(id) WHERE NOT EXISTS(SELECT FROM production.printer_profile p
    WHERE p.printer_id=a.id AND ctx.production_visible(p.owner_id) AND ctx.production_scope_match(p.owner_id,p.project_id,p.pool_id)))
    THEN RETURN '{"outcome":"not_found"}'; END IF;
  INSERT INTO production.printer_guard(printer_id,generation) SELECT printer_id,registry_generation FROM production.printer_profile
    WHERE printer_id=ANY(affected) AND registry_generation>0 ORDER BY printer_id ON CONFLICT DO NOTHING;
  PERFORM 1 FROM production.printer_guard WHERE printer_id=ANY(affected) ORDER BY printer_id FOR UPDATE;
  IF EXISTS(SELECT FROM unnest(affected) a(id) WHERE NOT EXISTS(SELECT FROM production.printer_guard WHERE printer_id=a.id))
    THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF EXISTS(SELECT FROM production.printer_guard WHERE printer_id=ANY(affected) AND unsettled_claim IS NOT NULL)
    OR EXISTS(SELECT FROM production.execution_claim WHERE printer_id=ANY(affected) AND state<>'released')
    OR EXISTS(SELECT FROM production.attempt WHERE printer_id=ANY(affected) AND state NOT IN ('completed','failed','cancelled'))
    THEN RAISE EXCEPTION 'active_claim_conflict'; END IF;
  IF EXISTS(SELECT FROM production.circuit_binding b WHERE b.active AND b.printer_id=ANY(affected)
    AND b.circuit_id<>target AND b.circuit_id IS DISTINCT FROM p_from) THEN RETURN '{"outcome":"conflict"}'; END IF;
  IF p_from IS NOT NULL THEN
    SELECT count(*) INTO moved FROM production.circuit_binding b WHERE (b.circuit_id,b.revision)=(p_from,p_from_rev)
      AND EXISTS(SELECT FROM jsonb_array_elements(next_members) m WHERE m->>'printer_id'=b.printer_id);
    IF moved=0 OR NOT source_profile.member_list_complete THEN RETURN '{"outcome":"invalid"}'; END IF;
    SELECT coalesce(jsonb_agg(jsonb_build_object('member_id',b.member_id,'printer_id',b.printer_id,'max_input_w',b.max_input_w)),'[]')
      INTO remaining FROM production.circuit_binding b WHERE (b.circuit_id,b.revision)=(p_from,p_from_rev)
      AND NOT EXISTS(SELECT FROM jsonb_array_elements(next_members) m WHERE m->>'printer_id'=b.printer_id);
    IF source_profile.usable_budget_w IS NULL OR source_profile.external_allowance_w IS NULL OR
      EXISTS(SELECT FROM jsonb_array_elements(remaining) m WHERE m->>'max_input_w' IS NULL) OR
      (SELECT coalesce(sum((m->>'max_input_w')::numeric),0) FROM jsonb_array_elements(remaining) m)
        +source_profile.external_allowance_w>source_profile.usable_budget_w THEN RETURN '{"outcome":"invalid"}'; END IF;
  END IF;
  UPDATE production.circuit_binding SET active=false WHERE active AND circuit_id IN(target,p_from);
  IF p_from IS NOT NULL THEN PERFORM production.publish_circuit(p_from,p_from_rev+1,source_profile.usable_budget_w,
    source_profile.external_allowance_w,remaining,p_evidence,actor); END IF;
  PERFORM production.publish_circuit(target,coalesce(p_expected,0)+1,p_budget,p_allow,next_members,p_evidence,actor);
  RETURN jsonb_build_object('outcome',CASE WHEN p_id IS NULL THEN 'created' ELSE 'ok' END,'id',target,'revision',coalesce(p_expected,0)+1);
END $$;
REVOKE ALL ON FUNCTION api.production_review_circuit(uuid,bigint,integer,integer,jsonb,uuid,bigint,text) FROM PUBLIC;
