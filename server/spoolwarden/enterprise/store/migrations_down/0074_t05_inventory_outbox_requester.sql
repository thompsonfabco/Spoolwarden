-- Undo of 0074_t05_inventory_outbox_requester.sql
ALTER TABLE ops.inventory_outbox DROP COLUMN requested_by;
