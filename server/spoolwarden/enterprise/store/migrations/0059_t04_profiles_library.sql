-- kind: expand
-- Profile lines, live files, builds and the fetched library.
-- Grants and policies come from manifest.xml.

CREATE SCHEMA profiles;

CREATE TABLE profiles.line (  -- C01
  line_id text PRIMARY KEY,  -- line
  filament_id text UNIQUE CHECK (filament_id ~ '^P[0-9a-f]{7}$'),  -- preset id
  body jsonb NOT NULL,  -- the line
  revision bigint NOT NULL DEFAULT 0  -- raised on each change
);

CREATE TABLE profiles.document (  -- C03 C05 C06 C07 C08
  name text PRIMARY KEY CHECK (name IN ('owner_edits', 'current', 'deleted', 'build_state', 'rebuild_request', 'restore_deleted', 'installed', 'updates', 'pc_heartbeat')),  -- which document
  body jsonb NOT NULL,  -- content
  revision bigint NOT NULL DEFAULT 0,  -- raised on each change
  updated_at timestamptz NOT NULL DEFAULT now()  -- last change
);

CREATE TABLE profiles.live_file (  -- C02
  tree text NOT NULL CHECK (tree IN ('user', 'system', 'orca/user', 'orca/system')),  -- which tree
  rel_path text NOT NULL CHECK (length(rel_path) <= 512),  -- path in the tree
  content bytea NOT NULL CHECK (octet_length(content) <= 4194304),  -- the file
  sha256 text NOT NULL,  -- digest
  PRIMARY KEY (tree, rel_path)
);

CREATE TABLE profiles.live_meta (  -- C02
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),  -- the only row
  body jsonb NOT NULL,  -- upload facts
  revision bigint NOT NULL DEFAULT 0,  -- raised on each upload
  updated_at timestamptz NOT NULL DEFAULT now()  -- last change
);

CREATE TABLE profiles.build (  -- C04
  stamp text PRIMARY KEY,  -- build stamp
  manifest jsonb NOT NULL,  -- manifest
  slicer jsonb,  -- slicer state
  created_at timestamptz NOT NULL DEFAULT now()  -- built
);

CREATE TABLE profiles.build_file (  -- C04
  stamp text NOT NULL REFERENCES profiles.build (stamp) ON DELETE CASCADE,  -- owner
  tree text NOT NULL CHECK (tree IN ('base', 'orca')),  -- which tree
  name text NOT NULL,  -- file name
  content bytea NOT NULL,  -- the file
  sha256 text NOT NULL,  -- digest
  PRIMARY KEY (stamp, tree, name)
);

CREATE TABLE profiles.build_held (  -- M18
  stamp text NOT NULL REFERENCES profiles.build (stamp) ON DELETE CASCADE,  -- owner
  tree text NOT NULL CHECK (tree IN ('base', 'orca')),  -- which tree
  name text NOT NULL,  -- file name
  content bytea NOT NULL CHECK (octet_length(content) <= 4194304),  -- the file
  sha256 text NOT NULL,  -- digest
  PRIMARY KEY (stamp, tree, name)
);

CREATE TABLE profiles.library_version (  -- C10
  dir text PRIMARY KEY,  -- version folder
  library_version integer NOT NULL,  -- version number
  index_doc bytea NOT NULL CHECK (octet_length(index_doc) <= 8388608),  -- index, exact bytes
  installed_at timestamptz NOT NULL DEFAULT now()  -- installed
);

CREATE TABLE profiles.library_entry (  -- C10
  dir text NOT NULL REFERENCES profiles.library_version (dir) ON DELETE CASCADE,  -- version
  path text NOT NULL,  -- vendor/product path
  content bytea NOT NULL CHECK (octet_length(content) <= 262144),  -- entry
  sha256 text NOT NULL,  -- digest
  PRIMARY KEY (dir, path)
);

CREATE TABLE profiles.library_control (  -- C09
  name text PRIMARY KEY CHECK (name IN ('current', 'previous', 'rolled_back', 'last_check')),  -- which record
  body jsonb NOT NULL,  -- content
  updated_at timestamptz NOT NULL DEFAULT now()  -- last change
);

CREATE TABLE profiles.library_local_entry (  -- C11
  entry_id text PRIMARY KEY CHECK (entry_id ~ '^[a-z0-9-]+--[a-z0-9-]+$'),  -- owner's entry
  body jsonb NOT NULL,  -- content
  updated_at timestamptz NOT NULL DEFAULT now()  -- last change
);
