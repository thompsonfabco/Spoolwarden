-- kind: expand
-- Keep the transaction clock, the verified event actor and exact reversal separate from attributed usage.
ALTER TABLE ops.workshop_fact ADD COLUMN occurred_at timestamptz;
ALTER TABLE ops.workshop_fact ADD COLUMN verified_actor text;
ALTER TABLE ops.workshop_fact ADD COLUMN undo_of bigint;
ALTER TABLE ops.workshop_fact ADD COLUMN reversed_by bigint;

CREATE FUNCTION ops.workshop_ended(raw text) RETURNS timestamptz
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF length(raw) <= 32 AND raw ~ '^[0-9]{1,12}([.][0-9]{1,12})?$' THEN
    RETURN to_timestamp(raw::double precision);
  END IF;
  IF length(raw) <= 40 AND raw ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$' THEN
    RETURN raw::timestamptz;
  END IF;
  RETURN NULL;
EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format OR numeric_value_out_of_range THEN
  RETURN NULL;
END $$;

-- Only a unique, strictly earlier checkout can establish ownership at the observed occurrence.
CREATE FUNCTION ops.workshop_checkout(generation text, sid text, birth text, occurred timestamptz, seq bigint)
RETURNS bigint LANGUAGE sql STABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
  WITH movements AS (
    SELECT event_id, kind, person, verified_actor, at, undo_of, dense_rank() OVER (ORDER BY at DESC) AS position
    FROM ops.workshop_fact WHERE origin=generation AND spool=sid AND registered=birth
    AND kind IN ('spool.loaded','spool.returned','spool.unloaded','spool.emptied','spool.moved','slot.cleared')
    AND generation ~ '[^[:space:]]' AND sid ~ '[^[:space:]]' AND birth ~ '[^[:space:]]'
    AND event_id<seq AND at<=occurred
  )
  SELECT CASE WHEN count(*)=1 AND bool_and(kind='spool.loaded' AND person IS NOT NULL AND verified_actor IS NOT DISTINCT FROM person AND undo_of IS NULL AND at<occurred)
              THEN min(event_id) END FROM movements WHERE position=1
$$;

CREATE FUNCTION ops.workshop_original(generation text, sid text, birth text, pid text, eid text,
                                      occurred timestamptz, has_clock boolean, seq bigint)
RETURNS bigint LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN count(*)=1 THEN min(event_id) END FROM ops.workshop_fact
  WHERE kind='usage.recorded' AND event_id<seq AND origin=nullif(generation,'') AND spool=nullif(sid,'')
    AND registered=nullif(birth,'') AND printer=nullif(pid,'') AND entry=nullif(eid,'')
    AND generation ~ '[^[:space:]]' AND sid ~ '[^[:space:]]' AND birth ~ '[^[:space:]]'
    AND pid ~ '[^[:space:]]' AND eid ~ '[^[:space:]]'
    AND (NOT has_clock OR occurred_at=occurred)
$$;

-- Repair retained history before publishing the new trigger. Missing source clocks/identities stay unknown.
-- Migration ownership bypasses its own forced projection policies only inside this schema transaction.
ALTER TABLE ops.workshop_fact NO FORCE ROW LEVEL SECURITY;
ALTER TABLE audit.event NO FORCE ROW LEVEL SECURITY;
INSERT INTO ops.workshop_fact(event_id,kind,at,origin,spool,registered,person,provenance,verified_actor,undo_of)
SELECT id,kind,at,value_values[array_position(value_names,'inventory_authority')],
       value_values[array_position(value_names,'spool')],value_values[array_position(value_names,'spool_registered')],
       actor_user_id,CASE WHEN actor_user_id IS NULL THEN 'unattributed' ELSE 'verified_actor' END,actor_user_id,undo_of
FROM audit.event WHERE kind IN ('spool.added','spool.opened','spool.weighed','slot.cleared')
ON CONFLICT (event_id) DO NOTHING;

UPDATE ops.workshop_fact f SET verified_actor=e.actor_user_id, undo_of=e.undo_of,
       occurred_at=ops.workshop_ended(e.value_values[array_position(e.value_names,'ended')])
FROM audit.event e WHERE f.event_id=e.id;
UPDATE ops.workshop_fact SET evidence=CASE WHEN occurred_at<=at THEN ops.workshop_checkout(origin,spool,registered,occurred_at,event_id) END
WHERE kind='usage.recorded';
-- Historical center selections cannot be reconstructed from today's preference.
UPDATE ops.workshop_fact f SET person=c.person, provenance='checkout',
  department=c.department, project=c.project, center_id=c.center_id
FROM ops.workshop_fact c WHERE f.kind='usage.recorded' AND f.evidence=c.event_id;
UPDATE ops.workshop_fact SET person=NULL,provenance='unattributed',center_id=NULL,department=NULL,project=NULL
WHERE kind='usage.recorded' AND evidence IS NULL;

UPDATE ops.workshop_fact SET evidence=NULL, person=NULL, provenance='reversal',
       center_id=NULL,department=NULL,project=NULL WHERE kind='usage.undone';
UPDATE ops.workshop_fact u SET evidence=ops.workshop_original(u.origin,u.spool,u.registered,u.printer,u.entry,
       u.occurred_at,'ended'=ANY(e.value_names),u.event_id)
FROM audit.event e WHERE u.event_id=e.id AND u.kind='usage.undone';
UPDATE ops.workshop_fact u SET person=r.person,center_id=r.center_id,department=r.department,project=r.project,
       occurred_at=r.occurred_at FROM ops.workshop_fact r
WHERE u.kind='usage.undone' AND u.evidence=r.event_id;
-- The owner of an original sees its correction state without needing access to the reversing actor.
UPDATE ops.workshop_fact f SET reversed_by=(
  SELECT min(u.event_id) FROM ops.workshop_fact u
  WHERE u.event_id>f.event_id AND u.origin=f.origin AND u.spool=f.spool AND u.registered=f.registered
    AND f.origin ~ '[^[:space:]]' AND f.spool ~ '[^[:space:]]' AND f.registered ~ '[^[:space:]]'
    AND ((u.undo_of=f.event_id AND u.kind=f.kind) OR (u.kind='usage.undone' AND u.evidence=f.event_id))
);
ALTER TABLE audit.event FORCE ROW LEVEL SECURITY;
ALTER TABLE ops.workshop_fact FORCE ROW LEVEL SECURITY;

REVOKE ALL ON FUNCTION ops.workshop_ended(text), ops.workshop_checkout(text,text,text,timestamptz,bigint),
  ops.workshop_original(text,text,text,text,text,timestamptz,boolean,bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops.workshop_ended(text), ops.workshop_checkout(text,text,text,timestamptz,bigint),
  ops.workshop_original(text,text,text,text,text,timestamptz,boolean,bigint) TO sw_api;

GRANT CREATE ON SCHEMA ops TO sw_api;
SET ROLE sw_api;
CREATE OR REPLACE FUNCTION ops.project_workshop_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  origin_key text := nullif(NEW.value_values[array_position(NEW.value_names,'inventory_authority')],'');
  sid text := nullif(NEW.value_values[array_position(NEW.value_names,'spool')],'');
  birth text := nullif(NEW.value_values[array_position(NEW.value_names,'spool_registered')],'');
  pid text := NEW.value_values[array_position(NEW.value_names,'printer')];
  eid text := NEW.value_values[array_position(NEW.value_names,'entry')];
  mass text := NEW.value_values[array_position(NEW.value_names,'grams')];
  ended text := NEW.value_values[array_position(NEW.value_names,'ended')];
  occurred timestamptz := ops.workshop_ended(ended);
  who text := NEW.actor_user_id;
  source text := CASE WHEN who IS NULL THEN 'unattributed' ELSE 'verified_actor' END;
  prior ops.workshop_fact%ROWTYPE;
  chosen ops.workshop_center%ROWTYPE;
BEGIN
  IF ctx.kind() IS NULL THEN RETURN NEW; END IF;
  IF NEW.kind='usage.recorded' THEN
    SELECT * INTO prior FROM ops.workshop_fact
      WHERE event_id=ops.workshop_checkout(origin_key,sid,birth,occurred,NEW.id) AND occurred<=NEW.at;
    who := prior.person;
    source := CASE WHEN who IS NULL THEN 'unattributed' ELSE 'checkout' END;
  ELSIF NEW.kind='usage.undone' THEN
    SELECT * INTO prior FROM ops.workshop_fact
      WHERE event_id=ops.workshop_original(origin_key,sid,birth,pid,eid,occurred,ended IS NOT NULL,NEW.id);
    who := prior.person;
    source := 'reversal';
    occurred := prior.occurred_at;
  END IF;
  IF NEW.kind NOT IN ('usage.recorded','usage.undone') AND who IS NOT NULL THEN
    SELECT c.* INTO chosen FROM ops.workshop_choice s JOIN ops.workshop_center c ON c.id=s.center_id
      WHERE s.person=who AND who=ANY(c.members);
  END IF;
  INSERT INTO ops.workshop_fact(event_id,kind,at,origin,spool,registered,printer,entry,grams,person,
    provenance,evidence,center_id,department,project,occurred_at,verified_actor,undo_of)
  VALUES(NEW.id,NEW.kind,NEW.at,origin_key,sid,birth,pid,eid,
    CASE WHEN mass ~ '^[0-9]{1,14}([.][0-9]{1,12})?$' THEN mass::numeric END,who,source,prior.event_id,
    coalesce(prior.center_id,chosen.id),coalesce(prior.department,chosen.department),coalesce(prior.project,chosen.project),
    occurred,NEW.actor_user_id,NEW.undo_of);
  IF NEW.undo_of IS NOT NULL OR (NEW.kind='usage.undone' AND prior.event_id IS NOT NULL) THEN
    UPDATE ops.workshop_fact SET reversed_by=NEW.id WHERE reversed_by IS NULL AND event_id<NEW.id
      AND origin=origin_key AND spool=sid AND registered=birth
      AND origin_key ~ '[^[:space:]]' AND sid ~ '[^[:space:]]' AND birth ~ '[^[:space:]]'
      AND ((kind=NEW.kind AND event_id=NEW.undo_of) OR (NEW.kind='usage.undone' AND event_id=prior.event_id));
  END IF;
  RETURN NEW;
END $$;
RESET ROLE;
REVOKE CREATE ON SCHEMA ops FROM sw_api;

-- The v8 trigger continues to project its original kinds through the updated function.
CREATE TRIGGER workshop_lifecycle_projection AFTER INSERT ON audit.event FOR EACH ROW
  WHEN (NEW.kind IN ('spool.added','spool.opened','spool.weighed','slot.cleared'))
  EXECUTE FUNCTION ops.project_workshop_event();
