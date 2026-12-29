-- kind: expand
-- The chain-head id of the last anchor, which the file cursor keeps apart from the anchor's own event id (O04b).

ALTER TABLE audit.siem_target ADD COLUMN anchored_id bigint;  -- chain-head id the anchor covered
