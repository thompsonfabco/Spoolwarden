-- kind: expand
-- Every secret of the moved stores, sealed with the master key that is not in the database (D445).
-- Grants and policies come from manifest.xml.

CREATE TABLE ops.sealed_secret (  -- O16 O17 O20 O42 O43 S04 S08 S09 S26 C15 C29 C35
  store text NOT NULL CHECK (store IN ('O16', 'O17', 'O20', 'O42', 'O43', 'S04', 'S08', 'S09', 'S26', 'C15', 'C29')),  -- which store
  key text NOT NULL DEFAULT '',  -- which record, and which of its secrets
  value_enc text NOT NULL CHECK (value_enc ~ '^enc:v1:[A-Za-z0-9+/=]+$'),  -- sealed value
  updated_at timestamptz NOT NULL DEFAULT now(),  -- last change
  updated_by text NOT NULL,  -- who
  PRIMARY KEY (store, key)
);
