-- Undo of 0062_siem_target_anchored_id.sql
DROP VIEW IF EXISTS v_auditor.siem_target;  -- it uses the column; rendering makes it again
ALTER TABLE audit.siem_target DROP COLUMN anchored_id;
