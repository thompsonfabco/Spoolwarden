-- Undo of 0066_t04_pm_webhook_store.sql
DROP TABLE delivery.pm_webhook_dropped;
ALTER TABLE delivery.pm_webhook_delivery DROP COLUMN failed_at;
