-- kind: expand
-- Enterprise workshop projections retain references to canonical audit events.
CREATE TABLE ops.workshop_center (
  id uuid PRIMARY KEY,
  department text NOT NULL CHECK (length(department) BETWEEN 1 AND 120),
  project text NOT NULL CHECK (length(project) BETWEEN 1 AND 120),
  members text[] NOT NULL CHECK (cardinality(members) <= 1000)
);
CREATE TABLE ops.workshop_choice (
  person text PRIMARY KEY,
  center_id uuid NOT NULL REFERENCES ops.workshop_center(id) ON DELETE CASCADE
);
CREATE TABLE ops.workshop_group (
  id uuid PRIMARY KEY,
  label text NOT NULL CHECK (length(label) BETWEEN 1 AND 120),
  printers text[] NOT NULL CHECK (cardinality(printers) <= 1000)
);
CREATE TABLE ops.workshop_handoff (
  id uuid PRIMARY KEY,
  created timestamptz NOT NULL DEFAULT now(),
  author text NOT NULL,
  recipient text NOT NULL,
  note text NOT NULL CHECK (length(note) <= 1000),
  care_count smallint NOT NULL DEFAULT 0 CHECK (care_count BETWEEN 0 AND 100),
  evidence bigint[] NOT NULL CHECK (cardinality(evidence) <= 100)
);
CREATE TABLE ops.workshop_handoff_care (
  handoff uuid NOT NULL REFERENCES ops.workshop_handoff(id) ON DELETE CASCADE,
  printer text NOT NULL,
  task uuid NOT NULL,
  label text NOT NULL CHECK (length(label) BETWEEN 1 AND 120),
  unit text NOT NULL CHECK (unit IN ('days','hours','grams')),
  remaining numeric,
  PRIMARY KEY (handoff, printer, task)
);
CREATE TABLE ops.workshop_ack (
  handoff uuid PRIMARY KEY REFERENCES ops.workshop_handoff(id) ON DELETE CASCADE,
  person text NOT NULL,
  at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE ops.workshop_fact (
  event_id bigint PRIMARY KEY,
  kind text NOT NULL,
  at timestamptz NOT NULL,
  origin text,
  spool text,
  registered text,
  printer text,
  entry text,
  grams numeric,
  person text,
  provenance text NOT NULL,
  evidence bigint,
  center_id uuid,
  department text,
  project text
);
-- Retain original, already verified checkout actors. Prices, centers and owners that were not captured then remain unknown.
INSERT INTO ops.workshop_fact(event_id,kind,at,origin,spool,registered,printer,entry,grams,person,provenance)
SELECT id,kind,at,value_values[array_position(value_names,'inventory_authority')],value_values[array_position(value_names,'spool')],
       value_values[array_position(value_names,'spool_registered')],value_values[array_position(value_names,'printer')],
       value_values[array_position(value_names,'entry')],
       CASE WHEN value_values[array_position(value_names,'grams')] ~ '^[0-9]{1,14}([.][0-9]{1,12})?$'
            THEN value_values[array_position(value_names,'grams')]::numeric END,
       CASE WHEN kind <> 'usage.recorded' THEN actor_user_id END,
       CASE WHEN kind <> 'usage.recorded' AND actor_user_id IS NOT NULL THEN 'verified_actor' ELSE 'unattributed' END
FROM audit.event WHERE kind IN ('usage.recorded','usage.undone','spool.loaded','spool.unloaded','spool.returned','spool.emptied','spool.moved');

-- Legacy reversals name their original usage entry and printer. Bind only unambiguous source records.
UPDATE ops.workshop_fact u SET evidence=(
  SELECT CASE WHEN count(*)=1 THEN min(f.event_id) END FROM ops.workshop_fact f
  WHERE f.kind='usage.recorded' AND f.printer=u.printer AND f.entry=u.entry AND f.event_id<u.event_id
) WHERE u.kind='usage.undone';

CREATE INDEX workshop_fact_spool ON ops.workshop_fact(origin, spool, registered, event_id DESC);

CREATE FUNCTION ops.project_workshop_event() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  origin_key text := NEW.value_values[array_position(NEW.value_names, 'inventory_authority')];
  spool_key text := NEW.value_values[array_position(NEW.value_names, 'spool')];
  stamp text := NEW.value_values[array_position(NEW.value_names, 'spool_registered')];
  pid text := NEW.value_values[array_position(NEW.value_names, 'printer')];
  mass text := NEW.value_values[array_position(NEW.value_names, 'grams')];
  owner_id text := NEW.actor_user_id;
  source text := CASE WHEN NEW.actor_user_id IS NULL THEN 'unattributed' ELSE 'verified_actor' END;
  prior ops.workshop_fact%ROWTYPE;
  chosen ops.workshop_center%ROWTYPE;
BEGIN
  IF ctx.kind() IS NULL THEN RETURN NEW; END IF;
  IF NEW.kind = 'usage.undone' THEN
    SELECT * INTO prior FROM ops.workshop_fact f WHERE f.event_id=(
      SELECT CASE WHEN count(*)=1 THEN min(v.event_id) END FROM ops.workshop_fact v
      WHERE v.kind='usage.recorded' AND v.printer=pid AND v.entry=NEW.value_values[array_position(NEW.value_names,'entry')]
      AND v.event_id < NEW.id
    );
    owner_id := prior.person;
    source := 'reversal';
  ELSIF NEW.kind = 'usage.recorded' THEN
    -- A usage writer is not necessarily the owner of the material or job.
    owner_id := NULL;
    source := 'unattributed';
    IF origin_key IS NOT NULL AND spool_key IS NOT NULL AND stamp IS NOT NULL THEN
      SELECT * INTO prior FROM ops.workshop_fact
        WHERE origin=origin_key AND spool=spool_key AND registered=stamp
          AND kind IN ('spool.loaded','spool.returned','spool.unloaded','spool.emptied','spool.moved')
          AND event_id < NEW.id ORDER BY event_id DESC LIMIT 1;
      IF prior.kind='spool.loaded' AND prior.person IS NOT NULL AND prior.at <= NEW.at THEN
        owner_id := prior.person;
        source := 'checkout';
      END IF;
    END IF;
  END IF;
  IF owner_id IS NOT NULL THEN
    SELECT c.* INTO chosen FROM ops.workshop_choice s JOIN ops.workshop_center c ON c.id=s.center_id
      WHERE s.person=owner_id AND owner_id=ANY(c.members);
  END IF;
  INSERT INTO ops.workshop_fact(event_id,kind,at,origin,spool,registered,printer,entry,grams,person,provenance,evidence,center_id,department,project)
    VALUES(NEW.id, NEW.kind, NEW.at, origin_key, spool_key, stamp, pid, NEW.value_values[array_position(NEW.value_names, 'entry')],
      CASE WHEN mass ~ '^[0-9]{1,14}([.][0-9]{1,12})?$' THEN mass::numeric END,
      owner_id, source, CASE WHEN source IN ('checkout','reversal') THEN prior.event_id END, chosen.id, chosen.department, chosen.project);
  RETURN NEW;
END $$;
-- Install while the creating role owns both the trigger function and its table.
REVOKE ALL ON FUNCTION ops.project_workshop_event() FROM PUBLIC;
CREATE TRIGGER workshop_event_projection AFTER INSERT ON audit.event FOR EACH ROW
  WHEN (NEW.kind IN ('usage.recorded','usage.undone','spool.loaded','spool.unloaded','spool.returned','spool.emptied','spool.moved'))
  EXECUTE FUNCTION ops.project_workshop_event();

-- Transfer the installed function to the narrowly privileged runtime definer.
GRANT CREATE ON SCHEMA ops TO sw_api;
ALTER FUNCTION ops.project_workshop_event() OWNER TO sw_api;
REVOKE CREATE ON SCHEMA ops FROM sw_api;
-- Future partitions clone this trigger under the normal maintenance owner connection.
SET ROLE sw_api;
GRANT EXECUTE ON FUNCTION ops.project_workshop_event() TO sw_owner;
RESET ROLE;
