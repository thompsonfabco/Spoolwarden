-- kind: expand
-- O42 in PostgreSQL: the per-owner dropped counts and the time a delivery failed, which 0055 lacks.
-- O20: each webhook rule's position in the event log, which 0055 lacks. O16: the user a push subscription is for.
-- Grants and policies come from manifest.xml.

ALTER TABLE delivery.pm_webhook_delivery ADD COLUMN failed_at timestamptz;  -- went to the dead letters; their order

CREATE TABLE delivery.pm_webhook_dropped (  -- O42
  owner_id text PRIMARY KEY,  -- owner; the row is also the lock the owner's count caps are checked under
  dropped bigint NOT NULL DEFAULT 0 CHECK (dropped >= 0)  -- deliveries the queue and dead-letter caps evicted
);

ALTER TABLE delivery.webhook_rule ADD COLUMN position bigint CHECK (position >= 0);  -- last event id queued, or null

ALTER TABLE delivery.push_subscription ADD COLUMN owner_user_id text;  -- user it was made for, or null
