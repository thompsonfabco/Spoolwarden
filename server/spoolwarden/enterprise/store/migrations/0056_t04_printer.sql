-- kind: expand
-- Printer registry, slot mapping and care records. Access codes and API keys are in ops.sealed_secret.
-- Grants and policies come from manifest.xml.

CREATE SCHEMA printer;

CREATE TABLE printer.registry (  -- S04
  printer_id text PRIMARY KEY CHECK (printer_id ~ '^[A-Za-z0-9_-]{1,64}$'),  -- serial or id
  family text NOT NULL CHECK (family IN ('bambu', 'klipper')),  -- family
  body jsonb NOT NULL,  -- name, model, address and options
  revision bigint NOT NULL DEFAULT 0  -- raised on each change
);

CREATE TABLE printer.slot_map (  -- M03
  serial text PRIMARY KEY,  -- printer
  doc jsonb NOT NULL,  -- the map
  updated double precision NOT NULL  -- save stamp
);

CREATE TABLE printer.manual_map_offer (  -- M04
  serial text PRIMARY KEY,  -- printer
  share boolean NOT NULL  -- answer
);

CREATE TABLE printer.mapping_status (  -- M05
  serial text PRIMARY KEY,  -- printer
  doc jsonb NOT NULL  -- status
);

CREATE TABLE printer.slot_rename_intent (  -- M07
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),  -- the only row
  doc jsonb NOT NULL  -- the pending rename
);

CREATE TABLE printer.slot_snapshot (  -- M08
  serial text PRIMARY KEY,  -- printer
  kind text NOT NULL,  -- why taken
  doc jsonb NOT NULL,  -- slots and test colours
  saved_at timestamptz NOT NULL DEFAULT now()  -- when
);

CREATE TABLE printer.klipper_detection (  -- M26
  serial text PRIMARY KEY,  -- printer
  model_key text,  -- model
  system_key text,  -- filament system
  verified boolean NOT NULL DEFAULT false,  -- confirmed
  hostname text,  -- reported name
  reasons jsonb  -- why
);

CREATE TABLE printer.klipper_slot_map (  -- M27
  serial text PRIMARY KEY,  -- printer
  entries jsonb NOT NULL,  -- manual map
  revision bigint NOT NULL DEFAULT 0  -- readers cache by it
);

CREATE TABLE printer.care_record (  -- O25
  printer_id text PRIMARY KEY,  -- printer
  version integer NOT NULL,  -- record version
  document jsonb NOT NULL  -- schedules, capability, meters, receipts
);

CREATE TABLE printer.care_entry (  -- O25
  printer_id text NOT NULL,  -- printer
  kind text NOT NULL CHECK (kind IN ('completion', 'downtime', 'failure', 'capability')),  -- what
  entry_id text NOT NULL,  -- its id
  at timestamptz NOT NULL,  -- when
  body jsonb NOT NULL,  -- the entry
  PRIMARY KEY (printer_id, kind, entry_id)
);

CREATE TABLE printer.care_meter_reading (  -- O25
  printer_id text NOT NULL,  -- printer
  unit text NOT NULL,  -- hours or grams
  at timestamptz NOT NULL,  -- when
  total double precision NOT NULL,  -- meter total
  source text NOT NULL,  -- who read it
  PRIMARY KEY (printer_id, unit, at, source)
);

CREATE TABLE printer.observed_interval (  -- O26
  printer_ref text NOT NULL,  -- hashed printer id
  started_at timestamptz NOT NULL,  -- start
  ended_at timestamptz NOT NULL,  -- end
  state text NOT NULL,  -- observed state
  PRIMARY KEY (printer_ref, started_at)
);

CREATE TABLE printer.observed_total (  -- O26
  printer_ref text PRIMARY KEY,  -- hashed printer id
  busy_seconds double precision NOT NULL  -- busy time
);
