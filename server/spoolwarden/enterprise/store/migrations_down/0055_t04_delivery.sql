-- Undo of 0055_t04_delivery.sql
DROP TABLE delivery.pm_webhook_egress;
DROP TABLE delivery.pm_webhook_seen;
DROP TABLE delivery.pm_webhook_delivery;
DROP TABLE delivery.pm_webhook_subscription;
DROP TABLE delivery.share_state;
DROP TABLE delivery.webhook_delivery;
DROP TABLE delivery.webhook_rule;
DROP TABLE delivery.web_event_rejected;
DROP TABLE delivery.web_event_outbox;
DROP TABLE delivery.push_subscription;
DROP SCHEMA delivery;
