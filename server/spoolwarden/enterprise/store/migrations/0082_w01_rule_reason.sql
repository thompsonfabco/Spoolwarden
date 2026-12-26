-- kind: expand
-- OD-21: why a planned rule action was denied or did not finish, as a short code. NULL on an intent without one.

ALTER TABLE ops.rule_intent ADD COLUMN reason text CHECK (length(reason) <= 32);
