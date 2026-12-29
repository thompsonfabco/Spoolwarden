-- kind: expand
-- The queue page asks for the commands of each job's attempts; with no index on the attempt every job read the whole
-- command table, and a few thousand jobs ran the page into the statement limit. The page's filter for uncertain jobs
-- also asks for the attempts of each plate, finished ones included, which the partial unique index does not hold.

CREATE INDEX command_intent_attempt_idx ON production.command_intent(attempt_id);
CREATE INDEX attempt_plate_idx ON production.attempt(plate_id);
