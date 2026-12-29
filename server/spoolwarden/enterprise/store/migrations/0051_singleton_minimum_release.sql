-- kind: expand
-- The oldest release that may run on this dataset. Set by the insert that activates it.
-- Grants and policies come from manifest.xml.

ALTER TABLE sw_meta.datastore_singleton
  ADD COLUMN minimum_release text CHECK (minimum_release ~ '^[0-9]+[.][0-9]+[.][0-9]+$');  -- MAJOR.MINOR.PATCH
