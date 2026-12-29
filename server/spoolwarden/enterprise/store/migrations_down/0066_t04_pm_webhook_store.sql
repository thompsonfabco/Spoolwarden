-- Undo of 0066_t04_pm_webhook_store.sql
ALTER TABLE delivery.push_subscription DROP COLUMN owner_user_id;
ALTER TABLE delivery.webhook_rule DROP COLUMN position;
DROP TABLE delivery.pm_webhook_dropped;
ALTER TABLE delivery.pm_webhook_delivery DROP COLUMN failed_at;
