-- Undo of 0077_t07_enterprise_removed_event.sql
DELETE FROM audit.kind WHERE name = 'enterprise.removed';
