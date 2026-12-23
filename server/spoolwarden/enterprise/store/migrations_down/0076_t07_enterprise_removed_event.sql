-- Undo of 0076_t07_enterprise_removed_event.sql
DELETE FROM audit.kind WHERE name = 'enterprise.removed';
