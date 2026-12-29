-- kind: expand
-- F114: deleting an account cascades into the scope mappings, whose triggers advance the scope revision. PostgreSQL 16
-- and 17 run them as the role that deleted, the helper, which has no right on `production`. The function runs as its
-- owner instead: it only advances that counter, nothing can call it but a trigger, and the helper gets no new right.

ALTER FUNCTION production.advance_scope_revision() SECURITY DEFINER;
