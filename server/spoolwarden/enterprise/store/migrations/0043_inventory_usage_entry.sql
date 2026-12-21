-- kind: expand
-- The usage ledger of both printer families: one row for each deduction, in place of the month files.
-- Grants and policies come from manifest.xml.

CREATE TABLE inventory.usage_entry (
  source_kind text NOT NULL CHECK (source_kind IN ('bambu', 'moonraker')),  -- which family reported it
  printer_id text NOT NULL,                 -- printer the filament ran through
  id text NOT NULL,                         -- entry id: random hex, or k-<job id> for Moonraker
  month text NOT NULL CHECK (month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),         -- month it is listed under
  at timestamptz,                           -- when it was booked
  job text,                                 -- job name, or the Moonraker job id
  file text,                                -- Moonraker file name
  started timestamptz,                      -- Moonraker job start
  ended timestamptz,                        -- Moonraker job end
  status text,                              -- Moonraker job status
  outcome text CHECK (outcome IN ('finished', 'failed', 'cancelled', 'unknown')),  -- how the print ended
  filament_mm double precision,             -- length used
  grams double precision,                   -- weight used
  spool_id bigint,                          -- spool charged; no reference, history outlives a spool
  slot text,                                -- slot it was fed from
  observe boolean NOT NULL DEFAULT false,   -- recorded only, nothing deducted
  material text,                            -- material shown in the list
  vendor text,                              -- maker shown in the list
  name text,                                -- filament name shown in the list
  color_hex text,                           -- colour shown in the list
  printer_name text,                        -- printer name at the time
  error text,                               -- why it was not booked; the set of reasons is open
  inventory_authority text,                 -- inventory the spool belonged to
  spool_registered text,                    -- its registration time, so a reused id is another spool
  price_amount double precision,            -- price of the spool at the time
  price_weight_g double precision,          -- weight that price buys
  price_currency text,                      -- currency of the price
  price_source text,                        -- where the price came from
  print_id text,                            -- the print whose rows belong together
  print_row bigint,                         -- place of the row within that print
  run text,                                 -- event run of the print
  state text NOT NULL DEFAULT 'noted' CHECK (state IN ('planned', 'sending', 'uncertain', 'confirmed', 'refused', 'noted')),  -- progress of the deduction
  attempt bigint NOT NULL DEFAULT 0,        -- send attempts
  used_before double precision,             -- spool used weight the row is measured from
  event_published boolean NOT NULL DEFAULT false,  -- whether its event went out
  event_material text,                      -- filament material named in the event
  undone_at timestamptz,                    -- when it was taken back
  credit_state text CHECK (credit_state IN ('pending', 'refused', 'confirmed')),  -- progress of giving it back
  PRIMARY KEY (printer_id, id),
  CHECK (source_kind <> 'bambu' OR state = 'noted' OR (spool_id IS NOT NULL AND grams IS NOT NULL AND grams > 0))
);
CREATE INDEX usage_entry_month_idx ON inventory.usage_entry (printer_id, month, at);
CREATE INDEX usage_entry_id_idx ON inventory.usage_entry (id);
CREATE INDEX usage_entry_open_idx ON inventory.usage_entry (state) WHERE state IN ('planned', 'sending', 'uncertain');
CREATE INDEX usage_entry_print_idx ON inventory.usage_entry (print_id);
CREATE INDEX usage_entry_marker_idx ON inventory.usage_entry (printer_id, ended DESC) WHERE source_kind = 'moonraker';
