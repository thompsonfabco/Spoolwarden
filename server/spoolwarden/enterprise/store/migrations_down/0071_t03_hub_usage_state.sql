-- Undo of 0071_t03_hub_usage_state.sql
DELETE FROM audit.kind WHERE name = 'usage.reported';
DROP FUNCTION api.usage_audit_on();
DROP TABLE ops.hub_usage_state;
