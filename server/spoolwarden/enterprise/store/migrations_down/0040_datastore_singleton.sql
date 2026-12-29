-- Undo of 0040_datastore_singleton.sql
DROP SCHEMA sw_meta CASCADE;
DELETE FROM ops.process WHERE name IN ('inventory_r', 'inventory_w');
