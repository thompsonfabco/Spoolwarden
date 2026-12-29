-- kind: expand
-- The order ratings were added in, and one spool for each spool number of a save.

ALTER TABLE inventory.rating_v1 ADD COLUMN added bigint GENERATED ALWAYS AS IDENTITY;  -- newest is largest

CREATE UNIQUE INDEX spool_save_mark_idx ON inventory.spool
  ((payload_json #>> '{_sw_save,save}'), (payload_json #>> '{_sw_save,number}'))
  WHERE payload_json #>> '{_sw_save,save}' IS NOT NULL;
