-- Undo of 0072_t06_imported_inventory_identity.sql
ALTER TABLE ops.inventory_selection DROP COLUMN imported_generation;
ALTER TABLE ops.inventory_selection DROP COLUMN imported_identity;
