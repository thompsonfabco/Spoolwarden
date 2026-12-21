-- kind: expand
-- Drill result, rule journal, digests, assurance, command guards and Hub documents.
-- Grants and policies come from manifest.xml.

CREATE TABLE ops.drill_result (  -- E13a
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),  -- the only row
  ok boolean NOT NULL,  -- outcome
  at timestamptz NOT NULL,  -- when
  duration_s double precision,  -- how long
  failures_in_a_row integer NOT NULL DEFAULT 0,  -- consecutive failures
  reason text,  -- why it failed
  removed_by_never_wider jsonb  -- grants the drill removed
);

CREATE TABLE ops.rule_cursor (  -- O06
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),  -- the only row
  event_id bigint NOT NULL  -- last event the rules saw
);

CREATE TABLE ops.rule_intent (  -- O06
  rule text NOT NULL,  -- the rule
  event_id bigint NOT NULL,  -- the event
  action text NOT NULL,  -- what to do
  arguments jsonb,  -- its arguments
  status text NOT NULL CHECK (status IN ('pending', 'claimed', 'denied')),  -- progress
  definition text,  -- the rule as it was
  event_digest text,  -- the event as it was
  PRIMARY KEY (rule, event_id)
);

CREATE TABLE ops.digest_schedule (  -- O23
  user_ref text PRIMARY KEY,  -- hashed user
  cadence text NOT NULL CHECK (cadence IN ('daily', 'weekly')),  -- how often
  quiet jsonb,  -- quiet hours
  since timestamptz,  -- collect from
  period date,  -- last period sent
  start_date date,  -- first day
  inbox_ref text  -- where it goes
);

CREATE TABLE ops.maintenance_attempt (  -- O24
  task_key text PRIMARY KEY,  -- scheduled task
  revision integer NOT NULL,  -- its revision
  attempted_at timestamptz NOT NULL  -- last try
);

CREATE TABLE ops.assurance_setting (  -- O27
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),  -- the only row
  enabled boolean NOT NULL  -- sampling on
);

CREATE TABLE ops.assurance_sample (  -- O27
  bucket bigint PRIMARY KEY,  -- time bucket
  at timestamptz NOT NULL,  -- sample time
  authority text NOT NULL,  -- the inventory
  document jsonb NOT NULL  -- the sample
);

CREATE TABLE ops.command_barrier (  -- O28
  printer_ref text PRIMARY KEY,  -- hashed printer
  wall double precision NOT NULL,  -- wall clock of the command
  mark double precision  -- the clock no setting moves
);

CREATE TABLE ops.printer_maintenance_request (  -- O29
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),  -- the only row
  requested_at double precision NOT NULL  -- when asked
);

CREATE TABLE ops.printer_maintenance_status (  -- O29
  printer_id text PRIMARY KEY,  -- the printer
  family text NOT NULL,  -- printer family
  state text NOT NULL,  -- reported state
  online boolean NOT NULL,  -- reachable
  observed double precision,  -- report time
  mark double precision,  -- report mark
  sampled double precision,  -- sample time
  sampled_mark double precision  -- sample mark
);

CREATE TABLE ops.hub_document (  -- M12 M16 M22 S01
  name text PRIMARY KEY CHECK (name IN ('firstrun', 'languages', 'voice', 'settings')),  -- which document
  doc jsonb NOT NULL,  -- its content
  version bigint NOT NULL DEFAULT 0  -- raised on each change
);
