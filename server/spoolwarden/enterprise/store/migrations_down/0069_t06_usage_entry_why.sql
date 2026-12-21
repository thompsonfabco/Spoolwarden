-- Undo of 0069_t06_usage_entry_why.sql
ALTER TABLE inventory.usage_entry DROP COLUMN earlier;
ALTER TABLE inventory.usage_entry DROP COLUMN why;
