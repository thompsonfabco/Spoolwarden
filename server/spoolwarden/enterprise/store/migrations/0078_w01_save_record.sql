-- kind: expand
-- F87: the Hub's records of saves, so an Add sent twice makes its spools once. Each row holds what the record's file
-- holds in the other modes (`inventory.save_records`). Grants and policies come from manifest.xml.

CREATE TABLE intake.save_record (
  key text PRIMARY KEY,                     -- digest of the sender and the save id
  record bytea,                             -- the record; null once it is removed or set aside
  aside bytea,                              -- a damaged record that was set aside
  reserved boolean NOT NULL DEFAULT false,  -- the record may reserve a tag
  finished boolean NOT NULL DEFAULT false   -- finished, and the record removed after its retention
);
