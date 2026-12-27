-- kind: expand
-- The queue page asks for the commands of each job's attempts; with no index on the attempt every job read the whole
-- command table, and a few thousand jobs ran the page into the statement limit.

CREATE INDEX command_intent_attempt_idx ON production.command_intent(attempt_id);
