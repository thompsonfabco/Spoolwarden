-- kind: expand
-- T05-2: rights no code uses are no longer granted (the web unit's direct reads and its O16 and C29 stores, unused
-- DELETE and UPDATE). The grants and policies come from manifest.xml; this makes an existing database render them.

COMMENT ON TABLE delivery.push_subscription IS 'the Hub''s: the web unit asks the Hub';
