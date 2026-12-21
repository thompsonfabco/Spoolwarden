-- kind: expand
-- What a settlement plan knows about a doubtful entry: why it is open, and the earlier reports of the same print.

ALTER TABLE inventory.usage_entry ADD COLUMN why text;          -- why it is uncertain; the set of reasons is open
ALTER TABLE inventory.usage_entry ADD COLUMN earlier text[];    -- print ids of the earlier reports it stands for
