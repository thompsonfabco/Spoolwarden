-- 0001_base.sql
-- kind: expand
-- release: 0.6.12

ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

DROP SCHEMA IF EXISTS public;

-- ---------------------------------------------------------------- schemas (13)
-- restore_state is never dropped during restore step 2 and never dumped (backup="none")
CREATE SCHEMA IF NOT EXISTS restore_state AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA restore_state FROM PUBLIC;

-- Data schemas (backup="data")
CREATE SCHEMA ops AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA ops FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA ops GRANT SELECT ON TABLES TO sw_backup;

CREATE SCHEMA policy AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA policy FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA policy GRANT SELECT ON TABLES TO sw_backup;

CREATE SCHEMA identity AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA identity FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA identity GRANT SELECT ON TABLES TO sw_backup;

CREATE SCHEMA auth AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA auth FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA auth GRANT SELECT ON TABLES TO sw_backup;

CREATE SCHEMA federation AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA federation FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA federation GRANT SELECT ON TABLES TO sw_backup;

CREATE SCHEMA audit AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA audit FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE sw_owner IN SCHEMA audit GRANT SELECT ON TABLES TO sw_backup;

-- Function and view schemas (backup="none")
CREATE SCHEMA ctx AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA ctx FROM PUBLIC;

CREATE SCHEMA api AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA api FROM PUBLIC;

CREATE SCHEMA v_self AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA v_self FROM PUBLIC;

CREATE SCHEMA v_manager AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA v_manager FROM PUBLIC;

CREATE SCHEMA v_auditor AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA v_auditor FROM PUBLIC;

CREATE SCHEMA v_admin AUTHORIZATION sw_owner;
REVOKE ALL ON SCHEMA v_admin FROM PUBLIC;

-- ---------------------------------------------------------------- ops.new_id (FIPS-safe)
CREATE FUNCTION ops.new_id(p_prefix text) RETURNS text
LANGUAGE sql VOLATILE
SET search_path = pg_catalog, pg_temp AS $$
  -- 64 random bits: bytes 1-6 and 11-12 of version-4 UUIDs carry no fixed version or variant bits; no md5 (FIPS builds)
  SELECT p_prefix || '_' || lower(substr(encode(
    substring(uuid_send(gen_random_uuid()) FROM 1 FOR 6)
    || substring(uuid_send(gen_random_uuid()) FROM 11 FOR 2), 'hex'), 1, 16))
$$;
REVOKE ALL ON FUNCTION ops.new_id(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ops.new_id(text) TO sw_owner, sw_mint, sw_api, sw_helper_w;

-- ---------------------------------------------------------------- restore_state (1 table)
CREATE TABLE IF NOT EXISTS restore_state.restore_pending (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  restore_id text NOT NULL,
  step text NOT NULL CHECK (step IN ('started', 'schema', 'loaded')),
  dump_sha256 bytea NOT NULL,
  started_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- ops (8 tables)
CREATE TABLE ops.schema_state (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  version integer NOT NULL,
  compatible_from integer NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.schema_migration (
  version integer PRIMARY KEY,
  name text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('expand', 'contract')),
  sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
  release text NOT NULL,
  applied_at timestamptz NOT NULL DEFAULT now(),
  applied_by name NOT NULL DEFAULT session_user
);

CREATE TABLE ops.process (
  name text PRIMARY KEY CHECK (name ~ '^[a-z_]{1,32}$')
);
INSERT INTO ops.process (name) VALUES
  ('service_r'),
  ('service_w'),
  ('web_r'),
  ('helper_r'),
  ('helper_w'),
  ('backup');

CREATE TABLE ops.process_role (
  process text PRIMARY KEY REFERENCES ops.process (name) ON DELETE CASCADE,
  role name NOT NULL UNIQUE
);

CREATE TABLE ops.task (
  name text PRIMARY KEY CHECK (name ~ '^[a-z_]{1,32}$')
);
INSERT INTO ops.task (name) VALUES
  ('signin'),
  ('directory'),
  ('ldap_sync'),
  ('acme'),
  ('siem'),
  ('status'),
  ('maintenance'),
  ('scim');

CREATE TABLE ops.task_grant (
  process text NOT NULL REFERENCES ops.process (name) ON DELETE CASCADE,
  task text NOT NULL REFERENCES ops.task (name) ON DELETE CASCADE,
  PRIMARY KEY (process, task)
);
INSERT INTO ops.task_grant (process, task) VALUES
  ('service_w', 'signin'),
  ('service_w', 'directory'),
  ('service_w', 'ldap_sync'),
  ('service_w', 'acme'),
  ('service_w', 'siem'),
  ('service_w', 'maintenance'),
  ('service_r', 'siem'),
  ('service_r', 'status'),
  ('helper_r',  'maintenance'),
  ('helper_w',  'maintenance'),
  ('helper_w',  'scim');

CREATE TABLE ops.note (
  name text PRIMARY KEY CHECK (name ~ '^[a-z_]{1,40}$'),
  at timestamptz NOT NULL,
  value text NOT NULL DEFAULT '' CHECK (length(value) <= 200)
);

-- The gone-entry snapshot of the last LDAP sync pass the share guard stopped (F-070): confirm removes only these
-- accounts. One pending snapshot at a time; typed columns, never JSON in ops.note.
CREATE TABLE ops.ldap_sync_snapshot (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  pass_id text NOT NULL CHECK (pass_id ~ '^lsnap_[0-9a-f]{24}$'),
  server text NOT NULL DEFAULT '' CHECK (length(server) <= 2048 AND server !~ '[[:cntrl:]]'),
  checked_count integer NOT NULL CHECK (checked_count >= 0),
  gone_user_ids text[] NOT NULL CHECK (cardinality(gone_user_ids) <= 100000 AND array_position(gone_user_ids, NULL) IS NULL),
  taken_at timestamptz NOT NULL DEFAULT statement_timestamp(),
  expires_at timestamptz NOT NULL,
  CHECK (expires_at > taken_at)
);

CREATE TABLE ops.acme_account (
  directory_url text PRIMARY KEY CHECK (length(directory_url) <= 2048),
  account_url text NOT NULL DEFAULT '',
  key_enc text NOT NULL CHECK (key_enc ~ '^enc:v1:'),
  created_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- policy (8 tables)
CREATE TABLE policy.document (
  version bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  created_at timestamptz NOT NULL DEFAULT now(),
  written_by name NOT NULL DEFAULT session_user,
  actor_type text NOT NULL CHECK (actor_type IN ('user', 'cli', 'installer', 'restore')),
  actor_id text NOT NULL DEFAULT '',
  actor_name text NOT NULL DEFAULT '',
  reason text NOT NULL DEFAULT '' CHECK (length(reason) <= 500),
  document text NOT NULL CHECK (octet_length(document) <= 1048576),
  document_sha256 bytea NOT NULL CHECK (octet_length(document_sha256) = 32),
  toggles_on text[] NOT NULL,
  admins_local_only boolean NOT NULL DEFAULT true,
  password_max_age_days integer NOT NULL DEFAULT 0 CHECK (password_max_age_days BETWEEN 0 AND 3650),
  browser_idle_s integer NOT NULL CHECK (browser_idle_s > 0),
  browser_abs_s integer NOT NULL CHECK (browser_abs_s > 0),
  client_sliding_s integer NOT NULL CHECK (client_sliding_s > 0),
  client_abs_s integer NOT NULL CHECK (client_abs_s > 0),
  sso_client_sliding_s integer NOT NULL CHECK (sso_client_sliding_s > 0),
  sso_client_abs_s integer NOT NULL CHECK (sso_client_abs_s > 0),
  max_sessions_per_user integer NOT NULL CHECK (max_sessions_per_user BETWEEN 1 AND 1000),
  manager_min_aal smallint NOT NULL DEFAULT 1 CHECK (manager_min_aal BETWEEN 1 AND 3),
  admin_min_aal smallint NOT NULL DEFAULT 1 CHECK (admin_min_aal BETWEEN 1 AND 3),
  auditor_min_aal smallint NOT NULL DEFAULT 1 CHECK (auditor_min_aal BETWEEN 1 AND 3),
  sso_mfa_contexts text[] NOT NULL DEFAULT ARRAY[
    'https://refeds.org/profile/mfa',
    'http://schemas.microsoft.com/claims/multipleauthn',
    'urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract',
    'urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorUnregistered'
  ]::text[] CHECK (cardinality(sso_mfa_contexts) <= 32),
  step_up_directory_exempt boolean NOT NULL DEFAULT false,
  step_up_service_accounts_exempt boolean NOT NULL DEFAULT true,
  -- the lifetime cap of a key a caller other than the built-in administrator creates or renews; 3650 is no cap
  service_accounts_delegated_max_days integer NOT NULL DEFAULT 90
    CHECK (service_accounts_delegated_max_days BETWEEN 1 AND 3650),
  audit_keep_days integer NOT NULL CHECK (audit_keep_days BETWEEN 365 AND 3650)
);

CREATE TABLE policy.source_setting (
  version bigint NOT NULL REFERENCES policy.document (version) ON DELETE RESTRICT,
  source text NOT NULL CHECK (source IN ('ldap', 'saml', 'oidc')),
  issuer text NOT NULL DEFAULT '',
  jit boolean NOT NULL,
  default_role text NOT NULL,
  PRIMARY KEY (version, source)
);

CREATE TABLE policy.group_rule (
  version bigint NOT NULL,
  source text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('rule', 'map')),
  ord integer NOT NULL,
  group_exact text NOT NULL,
  group_lower text GENERATED ALWAYS AS (lower(group_exact)) STORED,
  role_id text NOT NULL,
  PRIMARY KEY (version, source, kind, ord),
  FOREIGN KEY (version, source) REFERENCES policy.source_setting (version, source) ON DELETE CASCADE
);

CREATE TABLE policy.function (
  name text PRIMARY KEY CHECK (name ~ '^[a-z]+\.[a-z_]+$'),
  section text NOT NULL CHECK (section ~ '^[a-z]+$'),
  -- a table's manager scope (manifest manager-scope, written by render.apply_manifest): only these reach the
  -- manager tier (ctx._at_least_p) and so list other accounts (ctx.visible_users)
  manager_scope boolean NOT NULL DEFAULT false
);

CREATE TABLE policy.role (
  id text PRIMARY KEY CHECK (id ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
  name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200 AND name !~ '[[:cntrl:]]'),
  builtin boolean NOT NULL DEFAULT false,
  device boolean NOT NULL DEFAULT false,
  admin_class boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  written_by name NOT NULL DEFAULT session_user,
  CHECK (NOT (device AND admin_class))
);

CREATE TABLE policy.device_role (
  version bigint NOT NULL REFERENCES policy.document (version) ON DELETE RESTRICT,
  kind text NOT NULL CHECK (kind IN ('legacy_role', 'web_role', 'intake_role', 'station_role', 'cli_role', 'ha_role', 'reader_role')),
  role_id text NOT NULL REFERENCES policy.role (id) ON DELETE RESTRICT,
  PRIMARY KEY (version, kind)
);

CREATE TABLE policy.role_grant (
  role_id text NOT NULL REFERENCES policy.role (id) ON DELETE CASCADE,
  scope text NOT NULL CHECK (scope IN ('section', 'function')),
  name text NOT NULL CHECK (name ~ '^[a-z]+(\.[a-z_]+)?$'),
  level smallint NOT NULL CHECK (level BETWEEN 0 AND 2),
  PRIMARY KEY (role_id, scope, name)
);

CREATE TABLE policy.config_secret (
  name text PRIMARY KEY CHECK (name IN (
    'ldap_bind_pw', 'saml_sp_key', 'saml_sp_cert',
    'ca_bundle', 'siem_webhook_secret', 'oidc_client_secret'
  )),
  value_enc text NOT NULL CHECK (value_enc ~ '^enc:v1:[A-Za-z0-9+/=]+$'),
  updated_at timestamptz NOT NULL DEFAULT now(),
  updated_by text NOT NULL
);

-- ---------------------------------------------------------------- identity (12 tables)
CREATE TABLE identity.app_user (
  id text PRIMARY KEY DEFAULT ops.new_id('usr') CHECK (id ~ '^usr_[0-9a-z]{1,32}$'),
  username text NOT NULL CHECK (length(username) BETWEEN 1 AND 128 AND username !~ '[[:cntrl:]]'),
  -- the one username normalisation (users.fold_username): ASCII letters lowered, nothing else, whatever the collation
  username_key text GENERATED ALWAYS AS (
    translate(username, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')) STORED,
  display_name text NOT NULL DEFAULT '' CHECK (length(display_name) <= 200),
  email text NOT NULL DEFAULT '' CHECK (length(email) <= 320),
  source text NOT NULL CHECK (source IN ('local', 'ldap', 'saml', 'oidc', 'scim')),
  issuer text CHECK (length(issuer) <= 1024),
  subject text CHECK (length(subject) <= 1024),
  role_id text NOT NULL REFERENCES policy.role (id) ON DELETE RESTRICT,
  active boolean NOT NULL DEFAULT true,
  must_change_password boolean NOT NULL DEFAULT false,
  webauthn_handle bytea CHECK (webauthn_handle IS NULL OR octet_length(webauthn_handle) = 64),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  last_login_at timestamptz,
  disabled_at timestamptz,
  disabled_by text NOT NULL DEFAULT '',
  -- created or changed by SCIM: SCIM is the role's only source, and a sign-in never maps it from groups again
  scim_managed boolean NOT NULL DEFAULT false,
  written_by name NOT NULL DEFAULT session_user,
  CHECK ((source = 'local') = (issuer IS NULL AND subject IS NULL)),
  CHECK (source = 'local' OR webauthn_handle IS NULL)
);

CREATE TABLE identity.credential_type (
  id text PRIMARY KEY CHECK (id ~ '^[a-z_]{1,32}$'),
  roles text[] NOT NULL CHECK (roles <@ ARRAY['first', 'second'] AND cardinality(roles) >= 1),
  phishing_resistant boolean NOT NULL,
  secret_table text NOT NULL
);
INSERT INTO identity.credential_type (id, roles, phishing_resistant, secret_table) VALUES
  ('password',       ARRAY['first'],  false, 'identity.credential_password'),
  ('totp',           ARRAY['second'], false, 'identity.credential_totp'),
  ('recovery_codes', ARRAY['second'], false, 'identity.recovery_code');

CREATE TABLE identity.credential (
  id text PRIMARY KEY DEFAULT ops.new_id('cr') CHECK (id ~ '^cr_[0-9a-z]{1,32}$'),
  user_id text NOT NULL REFERENCES identity.app_user (id) ON DELETE CASCADE,
  type text NOT NULL REFERENCES identity.credential_type (id) ON DELETE RESTRICT,
  state text NOT NULL CHECK (state IN ('active', 'pending', 'previous')),
  name text NOT NULL DEFAULT '' CHECK (length(name) <= 64 AND name !~ '[[:cntrl:]]'),
  created_at timestamptz NOT NULL DEFAULT now(),
  changed_at timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  expires_at timestamptz,
  written_by name NOT NULL DEFAULT session_user,
  UNIQUE (id, type),
  CHECK ((state = 'pending') = (expires_at IS NOT NULL))
);

CREATE TABLE identity.credential_password (
  credential_id text PRIMARY KEY,
  type text NOT NULL DEFAULT 'password' CHECK (type = 'password'),
  phc text NOT NULL CHECK (phc ~ '^\$scrypt\$ln=[0-9]{2},r=[0-9]{1,2},p=[0-9]{1,2}\$[A-Za-z0-9+/]{16,}\$[A-Za-z0-9+/]{40,}$'),
  FOREIGN KEY (credential_id, type) REFERENCES identity.credential (id, type) ON DELETE CASCADE
);

CREATE TABLE identity.credential_totp (
  credential_id text PRIMARY KEY,
  type text NOT NULL DEFAULT 'totp' CHECK (type = 'totp'),
  seed_enc text NOT NULL CHECK (seed_enc ~ '^enc:v2:[A-Za-z0-9+/=]+$'),
  last_step bigint NOT NULL DEFAULT 0 CHECK (last_step >= 0),
  FOREIGN KEY (credential_id, type) REFERENCES identity.credential (id, type) ON DELETE CASCADE
);

CREATE TABLE identity.recovery_code (
  credential_id text NOT NULL,
  type text NOT NULL DEFAULT 'recovery_codes' CHECK (type = 'recovery_codes'),
  n smallint NOT NULL CHECK (n BETWEEN 1 AND 20),
  code_hash text NOT NULL CHECK (code_hash ~ '^\$s1\$'),
  used_at timestamptz,
  PRIMARY KEY (credential_id, n),
  FOREIGN KEY (credential_id, type) REFERENCES identity.credential (id, type) ON DELETE CASCADE
);

CREATE TABLE identity.enrol_code (
  user_id text PRIMARY KEY REFERENCES identity.app_user (id) ON DELETE CASCADE,
  code_hash text NOT NULL,
  issued_by text NOT NULL,
  issued_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);

CREATE TABLE identity.helper_attempt (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id text NOT NULL REFERENCES identity.app_user (id) ON DELETE CASCADE,
  at timestamptz NOT NULL DEFAULT now(),
  refunded boolean NOT NULL DEFAULT false
);

CREATE TABLE identity.service_account (
  id text PRIMARY KEY DEFAULT ops.new_id('sa') CHECK (id ~ '^sa_[0-9a-z]{1,32}$'),
  name text NOT NULL UNIQUE CHECK (length(name) BETWEEN 1 AND 128),
  token_hash bytea NOT NULL CHECK (octet_length(token_hash) = 32),
  role_id text NOT NULL REFERENCES policy.role (id) ON DELETE RESTRICT,
  owner_id text REFERENCES identity.app_user (id) ON DELETE SET NULL,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz,
  active boolean NOT NULL DEFAULT true,
  last_used_at timestamptz
);

CREATE TABLE identity.service_account_cidr (
  service_account_id text NOT NULL REFERENCES identity.service_account (id) ON DELETE CASCADE,
  cidr cidr NOT NULL,
  PRIMARY KEY (service_account_id, cidr)
);

CREATE TABLE identity.service_account_disable (
  service_account_id text PRIMARY KEY REFERENCES identity.service_account (id) ON DELETE CASCADE,
  reason text NOT NULL CHECK (length(reason) <= 200),
  at timestamptz NOT NULL DEFAULT now(),
  written_by name NOT NULL DEFAULT session_user
);

CREATE TABLE identity.service_account_use (
  service_account_id text NOT NULL,
  at timestamptz NOT NULL DEFAULT now(),
  ip inet
) PARTITION BY RANGE (at);

-- ---------------------------------------------------------------- auth (11 tables)
CREATE TABLE auth.session (
  id text PRIMARY KEY DEFAULT ops.new_id('ses') CHECK (id ~ '^ses_[0-9a-z]{1,32}$'),
  token_hash bytea NOT NULL CHECK (octet_length(token_hash) = 32),
  user_id text NOT NULL REFERENCES identity.app_user (id) ON DELETE CASCADE,
  kind text NOT NULL CHECK (kind IN ('browser', 'client')),
  client_type text NOT NULL DEFAULT '' CHECK (length(client_type) <= 32),
  auth_method text NOT NULL CHECK (auth_method IN ('local', 'ldap', 'saml', 'oidc')),
  amr text[] NOT NULL CHECK (cardinality(amr) BETWEEN 1 AND 8),
  aal smallint NOT NULL CHECK (aal BETWEEN 1 AND 3),
  phishing_resistant boolean NOT NULL,
  auth_time timestamptz NOT NULL,
  idp_acr text NOT NULL DEFAULT '' CHECK (length(idp_acr) <= 256),
  client_ip inet,
  user_agent text NOT NULL DEFAULT '' CHECK (length(user_agent) <= 512),
  created_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  abs_expires_at timestamptz NOT NULL,
  idle_s integer NOT NULL CHECK (idle_s >= 0),
  sliding_s integer NOT NULL CHECK (sliding_s >= 0),
  saml_name_id text NOT NULL DEFAULT '',
  saml_session_index text NOT NULL DEFAULT '',
  oidc_sid text NOT NULL DEFAULT '',
  minted_by name NOT NULL DEFAULT session_user,
  CHECK (expires_at <= abs_expires_at)
) WITH (fillfactor = 80);

CREATE TABLE auth.session_seal (
  session_id text PRIMARY KEY REFERENCES auth.session (id) ON DELETE CASCADE,
  token_hash bytea NOT NULL CHECK (octet_length(token_hash) = 32),
  user_id text NOT NULL REFERENCES identity.app_user (id) ON DELETE CASCADE,
  factor_count smallint NOT NULL CHECK (factor_count BETWEEN 1 AND 8),
  aal smallint NOT NULL CHECK (aal >= 2),
  amr text[] NOT NULL,
  sealed_at timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz NOT NULL DEFAULT now(),
  idle_s integer NOT NULL,
  expires_at timestamptz NOT NULL
) WITH (fillfactor = 80);

CREATE TABLE auth.seal_credential (
  session_id text NOT NULL REFERENCES auth.session_seal (session_id) ON DELETE CASCADE,
  credential_id text NOT NULL REFERENCES identity.credential (id) ON DELETE CASCADE,
  PRIMARY KEY (session_id, credential_id)
);

CREATE TABLE auth.signin_pending (
  ref_hash bytea PRIMARY KEY CHECK (octet_length(ref_hash) = 32),
  user_id text REFERENCES identity.app_user (id) ON DELETE CASCADE,
  client_kind text NOT NULL CHECK (client_kind IN ('browser', 'client')),
  client_type text NOT NULL DEFAULT '',
  client_ip inet,
  network text NOT NULL DEFAULT '',
  pkce_challenge text NOT NULL DEFAULT '',
  redirect_uri text NOT NULL DEFAULT '' CHECK (length(redirect_uri) <= 2048),
  first_method text CHECK (first_method IN ('local', 'ldap', 'saml', 'oidc')),
  amr text[] NOT NULL DEFAULT '{}',
  phishing_resistant boolean NOT NULL DEFAULT false,
  satisfied text[] NOT NULL DEFAULT '{}',
  fails smallint NOT NULL DEFAULT 0 CHECK (fails BETWEEN 0 AND 100),
  reauth boolean NOT NULL DEFAULT false,
  reauth_min_aal smallint CHECK (reauth_min_aal BETWEEN 1 AND 2),
  reauth_requested_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);

CREATE TABLE auth.signin_proof (
  ref_hash bytea PRIMARY KEY CHECK (octet_length(ref_hash) = 32),
  user_id text NOT NULL REFERENCES identity.app_user (id) ON DELETE CASCADE,
  satisfied text[] NOT NULL,
  amr text[] NOT NULL,
  credential_ids text[] NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);

CREATE TABLE auth.pkce_code (
  code_hash bytea PRIMARY KEY CHECK (octet_length(code_hash) = 32),
  user_id text NOT NULL REFERENCES identity.app_user (id) ON DELETE CASCADE,
  client_type text NOT NULL,
  code_challenge text NOT NULL CHECK (code_challenge ~ '^[A-Za-z0-9_-]{43}$'),
  redirect_uri text NOT NULL CHECK (length(redirect_uri) <= 2048),
  auth_method text NOT NULL,
  amr text[] NOT NULL,
  aal smallint NOT NULL,
  phishing_resistant boolean NOT NULL,
  auth_time timestamptz NOT NULL,
  idp_acr text NOT NULL DEFAULT '',
  saml_name_id text NOT NULL DEFAULT '',
  saml_session_index text NOT NULL DEFAULT '',
  oidc_sid text NOT NULL DEFAULT '',
  minted_by name NOT NULL DEFAULT session_user,
  expires_at timestamptz NOT NULL
);

CREATE TABLE auth.code_grant (
  ref_hash bytea PRIMARY KEY CHECK (octet_length(ref_hash) = 32),
  client text NOT NULL,
  admin_level boolean NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL CHECK (expires_at <= created_at + interval '60 seconds')
);

CREATE TABLE auth.session_revocation (
  subject text PRIMARY KEY CHECK (subject = '*' OR subject ~ '^usr_[0-9a-z]{1,32}$'),
  at timestamptz NOT NULL
);

CREATE TABLE auth.attempt_counter (
  key text PRIMARY KEY CHECK (length(key) <= 300),
  touched_at timestamptz NOT NULL DEFAULT now()
) WITH (fillfactor = 70);

CREATE TABLE auth.attempt (
  reservation uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  key text NOT NULL REFERENCES auth.attempt_counter (key) ON DELETE CASCADE,
  at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE auth.network_marker (
  key text PRIMARY KEY CHECK (length(key) <= 300),
  until timestamptz NOT NULL
);

-- ---------------------------------------------------------------- federation (5 tables)
CREATE TABLE federation.saml_request (
  id text PRIMARY KEY CHECK (length(id) BETWEEN 16 AND 128),
  client text NOT NULL,
  network text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);

CREATE TABLE federation.saml_assertion_seen (
  assertion_id text PRIMARY KEY CHECK (length(assertion_id) <= 256),
  expires_at timestamptz NOT NULL
);

CREATE TABLE federation.oidc_flow (
  state_hash bytea PRIMARY KEY CHECK (octet_length(state_hash) = 32),
  nonce text NOT NULL,
  code_verifier text NOT NULL,
  redirect_uri text NOT NULL,
  client text NOT NULL,
  network text NOT NULL DEFAULT '',
  pending_ref bytea,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);

CREATE TABLE federation.oidc_logout_jti (
  jti_hash bytea PRIMARY KEY CHECK (octet_length(jti_hash) = 32),
  until timestamptz NOT NULL
);

CREATE TABLE federation.scim_token (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  token_hash bytea NOT NULL CHECK (octet_length(token_hash) = 32),
  created_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- audit (8 tables)
CREATE TABLE audit.kind (
  name text PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_.]{0,63}$'),
  security boolean NOT NULL,
  -- who may append it through api.event_append: any writer, the root helper only, or nobody (the owner writes it
  -- directly: chain merges, prunes, restores)
  writer text NOT NULL DEFAULT 'any' CHECK (writer IN ('any', 'helper', 'owner')),
  -- the condition the kind raises or clears (event_kinds.py) and the key base it owns; a clearing kind with no base
  -- names its key in a value (condition.cleared)
  condition text CHECK (condition IN ('raises', 'clears')),
  condition_base text,
  CHECK (condition IS NOT NULL OR condition_base IS NULL),
  CHECK (condition_base IS NOT NULL OR condition IS DISTINCT FROM 'raises')
);

CREATE FUNCTION audit.values_ok(n text[], v text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT cardinality(n) = cardinality(v)
     AND cardinality(n) <= 32
     AND cardinality(n) = (SELECT count(DISTINCT x) FROM unnest(n) x)
     AND coalesce((SELECT bool_and(x ~ '^[a-z][a-z0-9_]{0,40}$') FROM unnest(n) x), true)
     AND coalesce((SELECT bool_and(length(x) <= 4000) FROM unnest(v) x), true)
$$;
REVOKE ALL ON FUNCTION audit.values_ok(text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit.values_ok(text[], text[]) TO sw_owner, sw_api, sw_helper_w;

CREATE TABLE audit.event (
  id bigint NOT NULL,
  stored_at timestamptz NOT NULL DEFAULT now(),
  at timestamptz NOT NULL,
  kind text NOT NULL,
  severity text NOT NULL CHECK (severity ~ '^[a-z]{1,16}$'),
  subject_type text NOT NULL,
  subject_id text NOT NULL DEFAULT '',
  subject_name text NOT NULL DEFAULT '',
  actor_type text NOT NULL,
  actor_id text NOT NULL DEFAULT '',
  actor_name text NOT NULL DEFAULT '',
  actor_user_id text,
  condition_key text,
  condition_state text,
  undo_of bigint,
  security boolean NOT NULL,
  value_names text[] NOT NULL DEFAULT '{}',
  value_values text[] NOT NULL DEFAULT '{}',
  chain_version smallint NOT NULL CHECK (chain_version IN (1, 2)),
  prev_hash bytea CHECK (octet_length(prev_hash) = 32),
  hash bytea CHECK (octet_length(hash) = 32),
  written_by name NOT NULL DEFAULT session_user,
  CHECK (security = (hash IS NOT NULL AND prev_hash IS NOT NULL)),
  CHECK (audit.values_ok(value_names, value_values)),
  CHECK (
    length(subject_id) <= 1000
    AND length(subject_name) <= 1000
    AND length(actor_id) <= 1000
    AND length(actor_name) <= 1000
  ),
  PRIMARY KEY (id, stored_at)
) PARTITION BY RANGE (stored_at);

CREATE TABLE audit.chain_head (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  last_id bigint NOT NULL DEFAULT 0,
  chain_id bigint NOT NULL DEFAULT 0,
  chain_hash bytea NOT NULL DEFAULT decode(repeat('00', 32), 'hex'),
  pruned_below bigint NOT NULL DEFAULT 0,
  pruned_anchor_hash bytea,
  last_stored_at timestamptz
) WITH (fillfactor = 50);
INSERT INTO audit.chain_head (singleton) VALUES (true);

CREATE TABLE audit.condition (
  key text PRIMARY KEY,
  state text NOT NULL,
  event_id bigint NOT NULL,
  event_at timestamptz NOT NULL,
  event_kind text NOT NULL,
  event_severity text NOT NULL,
  subject_type text NOT NULL,
  subject_id text NOT NULL,
  subject_name text NOT NULL,
  actor_type text NOT NULL,
  actor_id text NOT NULL,
  actor_name text NOT NULL,
  value_names text[] NOT NULL,
  value_values text[] NOT NULL,
  raised_by name NOT NULL DEFAULT session_user,
  CHECK (audit.values_ok(value_names, value_values))
);

CREATE TABLE audit.chain_start (
  kind text PRIMARY KEY,
  from_id bigint NOT NULL
);

CREATE TABLE audit.spool_seen (
  spool_id uuid NOT NULL,
  event_id bigint NOT NULL,
  drained_at timestamptz NOT NULL DEFAULT now(),
  -- spool ids are per writer: one writer cannot claim another's id first
  written_by name NOT NULL DEFAULT session_user,
  PRIMARY KEY (spool_id, written_by)
);

CREATE TABLE audit.prune_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT now(),
  partition_name text NOT NULL,
  below_id bigint NOT NULL,
  anchor_hash bytea,
  removed bigint NOT NULL,
  keep_days integer NOT NULL,
  by_role name NOT NULL DEFAULT session_user
);

CREATE TABLE audit.siem_target (
  target text PRIMARY KEY CHECK (target IN ('syslog', 'webhook')),
  last_id bigint NOT NULL DEFAULT 0,
  failures integer NOT NULL DEFAULT 0,
  gaps integer NOT NULL DEFAULT 0,
  anchored_at timestamptz,
  anchor_event_id bigint,
  retry_at timestamptz,
  stuck_id bigint,
  stuck_n integer NOT NULL DEFAULT 0,
  last_error text NOT NULL DEFAULT '' CHECK (length(last_error) <= 300),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- triggers (owned by sw_owner)

-- 1. role_admin_class_guard: refuse direct UPDATE of admin_class; force false on INSERT before derivation
CREATE FUNCTION policy.trg_role_admin_class_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    NEW.admin_class := false;
    RETURN NEW;
  END IF;
  IF pg_trigger_depth() <= 1 THEN
    RAISE EXCEPTION 'admin_class is derived and cannot be set directly' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER role_admin_class_guard_ins
  BEFORE INSERT ON policy.role
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_role_admin_class_guard();

CREATE TRIGGER role_admin_class_guard_upd
  BEFORE UPDATE OF admin_class ON policy.role
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_role_admin_class_guard();

-- 2. role_admin_class_derive: statement-level derivation matching rbac.is_admin_role / is_admin_permissions
CREATE FUNCTION policy.trg_role_admin_class_derive() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  UPDATE policy.role r
     SET admin_class = d.is_admin
    FROM (
      SELECT r2.id,
             (r2.id = 'administrator'
              OR EXISTS (
                SELECT 1
                  FROM policy.function f
                 WHERE (f.section IN ('enterprise', 'system') OR f.name = 'devices.paired')
                   AND coalesce(
                         (SELECT g.level
                            FROM policy.role_grant g
                           WHERE g.role_id = r2.id AND g.scope = 'function' AND g.name = f.name),
                         (SELECT g.level
                            FROM policy.role_grant g
                           WHERE g.role_id = r2.id AND g.scope = 'section' AND g.name = f.section),
                         0
                       ) >= 2
              )) AS is_admin
        FROM policy.role r2
    ) d
   WHERE r.id = d.id
     AND r.admin_class IS DISTINCT FROM d.is_admin;
  RETURN NULL;
END $$;

CREATE TRIGGER role_admin_class_derive_role
  AFTER INSERT ON policy.role
  FOR EACH STATEMENT
  EXECUTE FUNCTION policy.trg_role_admin_class_derive();

CREATE TRIGGER role_admin_class_derive_grant
  AFTER INSERT OR UPDATE OR DELETE ON policy.role_grant
  FOR EACH STATEMENT
  EXECUTE FUNCTION policy.trg_role_admin_class_derive();

-- 3. role_device_admin_guard: refuse role becoming admin_class if named by any device kind in current policy
CREATE FUNCTION policy.trg_role_device_admin_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF EXISTS (
    SELECT 1
      FROM policy.device_role dr
     WHERE dr.version = (SELECT max(version) FROM policy.document)
       AND dr.role_id = NEW.id
  ) THEN
    RAISE EXCEPTION 'device role cannot be administrator-class' USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER role_device_admin_guard
  AFTER UPDATE OF admin_class ON policy.role
  FOR EACH ROW
  WHEN (NEW.admin_class AND NOT OLD.admin_class)
  EXECUTE FUNCTION policy.trg_role_device_admin_guard();

-- 4. device_role_not_admin: refuse admin-class role for any of the seven device kinds
CREATE FUNCTION policy.trg_device_role_not_admin() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM policy.role r WHERE r.id = NEW.role_id AND r.admin_class) THEN
    RAISE EXCEPTION 'device role cannot be administrator-class' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER device_role_not_admin
  BEFORE INSERT ON policy.device_role
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_device_role_not_admin();

-- 5. role_raise_ends_sessions: any rise in a function's effective level ends sessions of role holders
CREATE FUNCTION policy.trg_role_raise_ends_sessions() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  raised boolean := false;
  target_role text;
  sec_level smallint;
BEGIN
  IF TG_OP = 'INSERT' THEN
    target_role := NEW.role_id;
    IF NEW.scope = 'section' THEN
      raised := NEW.level > 0 AND EXISTS (
        SELECT 1
          FROM policy.function f
         WHERE f.section = NEW.name
           AND NOT EXISTS (
             SELECT 1 FROM policy.role_grant g
              WHERE g.role_id = NEW.role_id AND g.scope = 'function' AND g.name = f.name
           )
      );
    ELSE
      SELECT coalesce(g.level, 0) INTO sec_level
        FROM policy.role_grant g
       WHERE g.role_id = NEW.role_id AND g.scope = 'section' AND g.name = split_part(NEW.name, '.', 1);
      raised := NEW.level > coalesce(sec_level, 0);
    END IF;
  ELSIF TG_OP = 'UPDATE' THEN
    target_role := NEW.role_id;
    IF NEW.role_id = OLD.role_id AND NEW.scope = OLD.scope AND NEW.name = OLD.name THEN
      IF NEW.level > OLD.level THEN
        IF NEW.scope = 'section' THEN
          raised := EXISTS (
            SELECT 1
              FROM policy.function f
             WHERE f.section = NEW.name
               AND NOT EXISTS (
                 SELECT 1 FROM policy.role_grant g
                  WHERE g.role_id = NEW.role_id AND g.scope = 'function' AND g.name = f.name
               )
          );
        ELSE
          raised := true;
        END IF;
      END IF;
    ELSE
      raised := true;
    END IF;
  ELSIF TG_OP = 'DELETE' THEN
    target_role := OLD.role_id;
    IF OLD.scope = 'function' THEN
      SELECT coalesce(g.level, 0) INTO sec_level
        FROM policy.role_grant g
       WHERE g.role_id = OLD.role_id AND g.scope = 'section' AND g.name = split_part(OLD.name, '.', 1);
      raised := OLD.level < coalesce(sec_level, 0);
    END IF;
  END IF;

  IF raised THEN
    DELETE FROM auth.session s
     USING identity.app_user u
     WHERE s.user_id = u.id
       AND u.role_id = target_role;
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER role_raise_ends_sessions
  AFTER INSERT OR UPDATE OR DELETE ON policy.role_grant
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_role_raise_ends_sessions();

-- 6. user_role_ends_sessions: role change or deactivation ends account sessions (seals cascade). The account's mint
--    lock (auth.session_mint takes it before it reads the account) orders this against a mint in flight: the mint
--    either reads the new role, or commits first and its session is deleted here.
CREATE FUNCTION identity.trg_user_role_ends_sessions() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('sw.session_mint:' || NEW.id, 0));
  DELETE FROM auth.session WHERE user_id = NEW.id;
  RETURN NULL;
END $$;

CREATE TRIGGER user_role_ends_sessions
  AFTER UPDATE ON identity.app_user
  FOR EACH ROW
  WHEN (OLD.role_id IS DISTINCT FROM NEW.role_id OR (OLD.active AND NOT NEW.active))
  EXECUTE FUNCTION identity.trg_user_role_ends_sessions();

-- 7. admins_local_only_guard: refuse non-local account holding an admin-class role when admins_local_only is true
CREATE FUNCTION identity.trg_admins_local_only_user() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.source <> 'local'
     AND coalesce((SELECT d.admins_local_only FROM policy.document d ORDER BY d.version DESC LIMIT 1), false)
     AND EXISTS (SELECT 1 FROM policy.role r WHERE r.id = NEW.role_id AND r.admin_class) THEN
    RAISE EXCEPTION 'administrators must be local accounts' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER admins_local_only_guard
  BEFORE INSERT OR UPDATE OF role_id, source ON identity.app_user
  FOR EACH ROW
  EXECUTE FUNCTION identity.trg_admins_local_only_user();

CREATE FUNCTION policy.trg_admins_local_only_role() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF coalesce((SELECT d.admins_local_only FROM policy.document d ORDER BY d.version DESC LIMIT 1), false)
     AND EXISTS (SELECT 1 FROM identity.app_user u WHERE u.role_id = NEW.id AND u.source <> 'local') THEN
    RAISE EXCEPTION 'administrators must be local accounts' USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER admins_local_only_role_guard
  AFTER UPDATE OF admin_class ON policy.role
  FOR EACH ROW
  WHEN (NEW.admin_class AND NOT OLD.admin_class)
  EXECUTE FUNCTION policy.trg_admins_local_only_role();

CREATE FUNCTION policy.trg_admins_local_only_policy() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.admins_local_only
     AND EXISTS (
       SELECT 1
         FROM identity.app_user u
         JOIN policy.role r ON r.id = u.role_id
        WHERE u.active
          AND u.source <> 'local'
          AND r.admin_class
     ) THEN
    RAISE EXCEPTION 'administrators must be local accounts' USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$;

CREATE TRIGGER admins_local_only_policy_guard
  AFTER INSERT ON policy.document
  FOR EACH ROW
  WHEN (NEW.admins_local_only)
  EXECUTE FUNCTION policy.trg_admins_local_only_policy();

-- 8. credential_local_only: Non-local accounts never hold local credentials.
CREATE FUNCTION identity.trg_credential_local_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM identity.app_user u WHERE u.id = NEW.user_id AND u.source = 'local') THEN
    RAISE EXCEPTION 'credentials are allowed only for local accounts' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER credential_local_only
  BEFORE INSERT OR UPDATE OF user_id ON identity.credential
  FOR EACH ROW
  EXECUTE FUNCTION identity.trg_credential_local_only();

-- 9. app_user_source_guard: source cannot change while credentials exist
CREATE FUNCTION identity.trg_app_user_source_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.source IS DISTINCT FROM OLD.source
     AND EXISTS (SELECT 1 FROM identity.credential c WHERE c.user_id = OLD.id) THEN
    RAISE EXCEPTION 'account source cannot change while credentials exist' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER app_user_source_guard
  BEFORE UPDATE OF source ON identity.app_user
  FOR EACH ROW
  EXECUTE FUNCTION identity.trg_app_user_source_guard();

-- 10. document_append_only: policy.document, source_setting, group_rule, device_role are append-only
CREATE FUNCTION policy.trg_document_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'policy history table is append-only' USING ERRCODE = '42501';
END $$;

CREATE TRIGGER document_append_only_ud
  BEFORE UPDATE OR DELETE ON policy.document
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_document_append_only();
CREATE TRIGGER document_append_only_tr
  BEFORE TRUNCATE ON policy.document
  FOR EACH STATEMENT
  EXECUTE FUNCTION policy.trg_document_append_only();

CREATE TRIGGER source_setting_append_only_ud
  BEFORE UPDATE OR DELETE ON policy.source_setting
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_document_append_only();
CREATE TRIGGER source_setting_append_only_tr
  BEFORE TRUNCATE ON policy.source_setting
  FOR EACH STATEMENT
  EXECUTE FUNCTION policy.trg_document_append_only();

CREATE TRIGGER group_rule_append_only_ud
  BEFORE UPDATE OR DELETE ON policy.group_rule
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_document_append_only();
CREATE TRIGGER group_rule_append_only_tr
  BEFORE TRUNCATE ON policy.group_rule
  FOR EACH STATEMENT
  EXECUTE FUNCTION policy.trg_document_append_only();

CREATE TRIGGER device_role_append_only_ud
  BEFORE UPDATE OR DELETE ON policy.device_role
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_document_append_only();
CREATE TRIGGER device_role_append_only_tr
  BEFORE TRUNCATE ON policy.device_role
  FOR EACH STATEMENT
  EXECUTE FUNCTION policy.trg_document_append_only();

-- 11. event_append_only & prune_log_append_only
CREATE FUNCTION audit.trg_event_append_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'audit table is append-only' USING ERRCODE = '42501';
END $$;

CREATE TRIGGER event_append_only_ud
  BEFORE UPDATE OR DELETE ON audit.event
  FOR EACH ROW
  EXECUTE FUNCTION audit.trg_event_append_only();
CREATE TRIGGER event_append_only_tr
  BEFORE TRUNCATE ON audit.event
  FOR EACH STATEMENT
  EXECUTE FUNCTION audit.trg_event_append_only();

CREATE TRIGGER prune_log_append_only_ud
  BEFORE UPDATE OR DELETE ON audit.prune_log
  FOR EACH ROW
  EXECUTE FUNCTION audit.trg_event_append_only();
CREATE TRIGGER prune_log_append_only_tr
  BEFORE TRUNCATE ON audit.prune_log
  FOR EACH STATEMENT
  EXECUTE FUNCTION audit.trg_event_append_only();

-- 12. sa_disable_insert_only: UPDATE always raises (DELETE is allowed for helper re-enable)
CREATE FUNCTION identity.trg_sa_disable_insert_only() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'service account disable record cannot be updated' USING ERRCODE = '42501';
END $$;

CREATE TRIGGER sa_disable_insert_only
  BEFORE UPDATE ON identity.service_account_disable
  FOR EACH ROW
  EXECUTE FUNCTION identity.trg_sa_disable_insert_only();

-- 13. session_guard: protect immutable columns on auth.session and auth.session_seal; step-up helper_w only
CREATE FUNCTION auth.trg_session_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  is_helper boolean;
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.token_hash IS DISTINCT FROM OLD.token_hash
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.kind IS DISTINCT FROM OLD.kind
     OR NEW.client_type IS DISTINCT FROM OLD.client_type
     OR NEW.auth_method IS DISTINCT FROM OLD.auth_method
     OR NEW.idp_acr IS DISTINCT FROM OLD.idp_acr
     OR NEW.client_ip IS DISTINCT FROM OLD.client_ip
     OR NEW.user_agent IS DISTINCT FROM OLD.user_agent
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.abs_expires_at IS DISTINCT FROM OLD.abs_expires_at
     OR NEW.idle_s IS DISTINCT FROM OLD.idle_s
     OR NEW.sliding_s IS DISTINCT FROM OLD.sliding_s
     OR NEW.saml_name_id IS DISTINCT FROM OLD.saml_name_id
     OR NEW.saml_session_index IS DISTINCT FROM OLD.saml_session_index
     OR NEW.oidc_sid IS DISTINCT FROM OLD.oidc_sid
     OR NEW.minted_by IS DISTINCT FROM OLD.minted_by THEN
    RAISE EXCEPTION 'immutable session column cannot be modified' USING ERRCODE = '42501';
  END IF;

  IF NEW.expires_at > OLD.abs_expires_at THEN
    RAISE EXCEPTION 'session expiry cannot exceed absolute expiry' USING ERRCODE = '23514';
  END IF;

  is_helper := EXISTS (
    SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w' AND pr.role = session_user
  ) OR (
    NOT EXISTS (SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w')
    AND session_user = 'sw_helper_w'
  );

  IF NEW.aal IS DISTINCT FROM OLD.aal
     OR NEW.amr IS DISTINCT FROM OLD.amr
     OR NEW.phishing_resistant IS DISTINCT FROM OLD.phishing_resistant
     OR NEW.auth_time IS DISTINCT FROM OLD.auth_time THEN
    IF NOT is_helper THEN
      RAISE EXCEPTION 'only helper_w may modify session assurance' USING ERRCODE = '42501';
    END IF;
    IF NEW.aal < OLD.aal
       OR NOT (OLD.amr <@ NEW.amr)
       OR (OLD.phishing_resistant AND NOT NEW.phishing_resistant)
       OR NEW.auth_time < OLD.auth_time THEN
      RAISE EXCEPTION 'session assurance may only increase' USING ERRCODE = '23514';
    END IF;
  END IF;

  RETURN NEW;
END $$;

CREATE TRIGGER session_guard
  BEFORE UPDATE ON auth.session
  FOR EACH ROW
  EXECUTE FUNCTION auth.trg_session_guard();

CREATE FUNCTION auth.trg_session_seal_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  is_helper boolean;
BEGIN
  is_helper := EXISTS (
    SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w' AND pr.role = session_user
  ) OR (
    NOT EXISTS (SELECT 1 FROM ops.process_role pr WHERE pr.process = 'helper_w')
    AND session_user = 'sw_helper_w'
  );

  IF NOT is_helper THEN
    RAISE EXCEPTION 'only helper_w may update session seals' USING ERRCODE = '42501';
  END IF;

  IF NEW.session_id IS DISTINCT FROM OLD.session_id
     OR NEW.token_hash IS DISTINCT FROM OLD.token_hash
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.sealed_at IS DISTINCT FROM OLD.sealed_at
     OR NEW.idle_s IS DISTINCT FROM OLD.idle_s
     OR NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
    RAISE EXCEPTION 'immutable session seal column cannot be modified' USING ERRCODE = '42501';
  END IF;

  IF NEW.factor_count < OLD.factor_count
     OR NEW.aal < OLD.aal
     OR NOT (OLD.amr <@ NEW.amr)
     OR NEW.last_used_at < OLD.last_used_at THEN
    RAISE EXCEPTION 'session seal attributes may only advance' USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END $$;

CREATE TRIGGER session_seal_guard
  BEFORE UPDATE ON auth.session_seal
  FOR EACH ROW
  EXECUTE FUNCTION auth.trg_session_seal_guard();

-- 14. revocation_monotonic: NEW.at >= OLD.at
CREATE FUNCTION auth.trg_revocation_monotonic() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF NEW.at < OLD.at THEN
    RAISE EXCEPTION 'session revocation timestamp must be monotonic' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER revocation_monotonic
  BEFORE UPDATE ON auth.session_revocation
  FOR EACH ROW
  EXECUTE FUNCTION auth.trg_revocation_monotonic();

-- ---------------------------------------------------------------- seeds: policy.function (30 functions)
INSERT INTO policy.function (name, section) VALUES
  ('spools.inventory',      'spools'),
  ('spools.storage',        'spools'),
  ('spools.import_export',  'spools'),
  ('spools.labels',         'spools'),
  ('printers.manage',       'printers'),
  ('printers.slots',        'printers'),
  ('printers.control',      'printers'),
  ('printers.camera',       'printers'),
  ('presets.manage',        'presets'),
  ('presets.sync',          'presets'),
  ('analytics.view',        'analytics'),
  ('analytics.undo',        'analytics'),
  ('recent.intake',         'recent'),
  ('recent.corrections',    'recent'),
  ('devices.paired',        'devices'),
  ('devices.stations',      'devices'),
  ('devices.readers',       'devices'),
  ('devices.flash',         'devices'),
  ('devices.alerts',        'devices'),
  ('system.features',       'system'),
  ('system.settings',       'system'),
  ('system.backups',        'system'),
  ('system.updates',        'system'),
  ('system.logs',           'system'),
  ('enterprise.toggles',    'enterprise'),
  ('enterprise.users',      'enterprise'),
  ('enterprise.roles',      'enterprise'),
  ('enterprise.sso',        'enterprise'),
  ('enterprise.certs',      'enterprise'),
  ('enterprise.audit',      'enterprise');

-- ---------------------------------------------------------------- seeds: policy.role (4 built-in + 7 device)
INSERT INTO policy.role (id, name, builtin, device) VALUES
  ('administrator',  'Administrator',          true, false),
  ('operator',       'Operator',               true, false),
  ('viewer',         'Viewer',                 true, false),
  ('sync',           'Sync',                   true, false),
  ('device',         'Paired phone or PC',     true, true),
  ('device-web',     'Web unit',               true, true),
  ('device-intake',  'Phone web app',          true, true),
  ('device-reader',  'Printer Station reader', true, true),
  ('device-station', 'Weigh Station',          true, true),
  ('device-cli',     'Command line',           true, true),
  ('device-ha',      'Home Assistant',         true, true);

-- ---------------------------------------------------------------- seeds: policy.role_grant (exact rbac.py parity)
INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES
  -- administrator
  ('administrator', 'section', 'spools',     2),
  ('administrator', 'section', 'printers',   2),
  ('administrator', 'section', 'presets',    2),
  ('administrator', 'section', 'analytics',  2),
  ('administrator', 'section', 'recent',     2),
  ('administrator', 'section', 'devices',    2),
  ('administrator', 'section', 'system',     2),
  ('administrator', 'section', 'enterprise', 2),
  -- operator
  ('operator', 'section', 'spools',     2),
  ('operator', 'section', 'printers',   2),
  ('operator', 'section', 'presets',    2),
  ('operator', 'section', 'analytics',  2),
  ('operator', 'section', 'recent',     2),
  ('operator', 'section', 'devices',    1),
  ('operator', 'section', 'system',     1),
  ('operator', 'section', 'enterprise', 0),
  -- viewer
  ('viewer', 'section',  'spools',         1),
  ('viewer', 'section',  'printers',       1),
  ('viewer', 'section',  'presets',        1),
  ('viewer', 'section',  'analytics',      1),
  ('viewer', 'section',  'recent',         1),
  ('viewer', 'section',  'devices',        1),
  ('viewer', 'section',  'system',         0),
  ('viewer', 'section',  'enterprise',     0),
  ('viewer', 'function', 'devices.alerts', 0),
  -- sync
  ('sync', 'section',  'spools',           0),
  ('sync', 'section',  'printers',         0),
  ('sync', 'section',  'presets',          0),
  ('sync', 'section',  'analytics',        0),
  ('sync', 'section',  'recent',           0),
  ('sync', 'section',  'devices',          0),
  ('sync', 'section',  'system',           0),
  ('sync', 'section',  'enterprise',       0),
  ('sync', 'function', 'spools.inventory', 1),
  ('sync', 'function', 'presets.sync',     2),
  -- device (Paired phone or PC)
  ('device', 'section',  'spools',               0),
  ('device', 'section',  'printers',             0),
  ('device', 'section',  'presets',              0),
  ('device', 'section',  'analytics',            0),
  ('device', 'section',  'recent',               0),
  ('device', 'section',  'devices',              0),
  ('device', 'section',  'system',               0),
  ('device', 'section',  'enterprise',           0),
  ('device', 'function', 'spools.inventory',     2),
  ('device', 'function', 'spools.storage',       1),
  ('device', 'function', 'spools.import_export', 1),
  ('device', 'function', 'spools.labels',        1),
  ('device', 'function', 'printers.manage',      2),
  ('device', 'function', 'printers.slots',       2),
  ('device', 'function', 'printers.control',     2),
  ('device', 'function', 'printers.camera',      1),
  ('device', 'function', 'presets.manage',       2),
  ('device', 'function', 'presets.sync',         2),
  ('device', 'function', 'analytics.view',       1),
  ('device', 'function', 'analytics.undo',       2),
  ('device', 'function', 'recent.intake',        2),
  ('device', 'function', 'recent.corrections',   2),
  ('device', 'function', 'devices.stations',     2),
  ('device', 'function', 'devices.alerts',       2),
  -- device-web (Web unit)
  ('device-web', 'section',  'spools',               0),
  ('device-web', 'section',  'printers',             0),
  ('device-web', 'section',  'presets',              0),
  ('device-web', 'section',  'analytics',            0),
  ('device-web', 'section',  'recent',               0),
  ('device-web', 'section',  'devices',              0),
  ('device-web', 'section',  'system',               0),
  ('device-web', 'section',  'enterprise',           0),
  ('device-web', 'function', 'spools.inventory',     2),
  ('device-web', 'function', 'spools.storage',       1),
  ('device-web', 'function', 'spools.import_export', 1),
  ('device-web', 'function', 'spools.labels',        1),
  ('device-web', 'function', 'printers.manage',      2),
  ('device-web', 'function', 'printers.slots',       2),
  ('device-web', 'function', 'printers.control',     2),
  ('device-web', 'function', 'printers.camera',      1),
  ('device-web', 'function', 'presets.manage',       2),
  ('device-web', 'function', 'analytics.view',       1),
  ('device-web', 'function', 'analytics.undo',       2),
  ('device-web', 'function', 'recent.intake',        2),
  ('device-web', 'function', 'recent.corrections',   1),
  ('device-web', 'function', 'devices.readers',      2),
  ('device-web', 'function', 'devices.stations',     1),
  ('device-web', 'function', 'devices.alerts',       2),
  -- device-intake (Phone web app)
  ('device-intake', 'section',  'spools',               0),
  ('device-intake', 'section',  'printers',             0),
  ('device-intake', 'section',  'presets',              0),
  ('device-intake', 'section',  'analytics',            0),
  ('device-intake', 'section',  'recent',               0),
  ('device-intake', 'section',  'devices',              0),
  ('device-intake', 'section',  'system',               0),
  ('device-intake', 'section',  'enterprise',           0),
  ('device-intake', 'function', 'spools.inventory',     2),
  ('device-intake', 'function', 'spools.storage',       1),
  ('device-intake', 'function', 'spools.import_export', 1),
  ('device-intake', 'function', 'spools.labels',        1),
  ('device-intake', 'function', 'printers.manage',      2),
  ('device-intake', 'function', 'printers.slots',       2),
  ('device-intake', 'function', 'printers.control',     2),
  ('device-intake', 'function', 'printers.camera',      1),
  ('device-intake', 'function', 'presets.manage',       2),
  ('device-intake', 'function', 'analytics.view',       1),
  ('device-intake', 'function', 'analytics.undo',       2),
  ('device-intake', 'function', 'recent.intake',        2),
  ('device-intake', 'function', 'recent.corrections',   1),
  ('device-intake', 'function', 'devices.readers',      2),
  ('device-intake', 'function', 'devices.stations',     2),
  ('device-intake', 'function', 'devices.alerts',       2),
  -- device-reader (Printer Station reader)
  ('device-reader', 'section',  'spools',          0),
  ('device-reader', 'section',  'printers',        0),
  ('device-reader', 'section',  'presets',         0),
  ('device-reader', 'section',  'analytics',       0),
  ('device-reader', 'section',  'recent',          0),
  ('device-reader', 'section',  'devices',         0),
  ('device-reader', 'section',  'system',          0),
  ('device-reader', 'section',  'enterprise',      0),
  ('device-reader', 'function', 'printers.manage', 1),
  ('device-reader', 'function', 'printers.slots',  2),
  -- device-station (Weigh Station)
  ('device-station', 'section',  'spools',           0),
  ('device-station', 'section',  'printers',         0),
  ('device-station', 'section',  'presets',          0),
  ('device-station', 'section',  'analytics',        0),
  ('device-station', 'section',  'recent',           0),
  ('device-station', 'section',  'devices',          0),
  ('device-station', 'section',  'system',           0),
  ('device-station', 'section',  'enterprise',       0),
  ('device-station', 'function', 'devices.stations', 2),
  -- device-cli (Command line)
  ('device-cli', 'section',  'spools',           0),
  ('device-cli', 'section',  'printers',         0),
  ('device-cli', 'section',  'presets',          0),
  ('device-cli', 'section',  'analytics',        0),
  ('device-cli', 'section',  'recent',           0),
  ('device-cli', 'section',  'devices',          0),
  ('device-cli', 'section',  'system',           0),
  ('device-cli', 'section',  'enterprise',       0),
  ('device-cli', 'function', 'printers.manage',  2),
  ('device-cli', 'function', 'printers.slots',   2),
  ('device-cli', 'function', 'spools.inventory', 2),
  ('device-cli', 'function', 'analytics.view',   1),
  ('device-cli', 'function', 'devices.stations', 2),
  -- device-ha (Home Assistant)
  ('device-ha', 'section',  'spools',           0),
  ('device-ha', 'section',  'printers',         0),
  ('device-ha', 'section',  'presets',          0),
  ('device-ha', 'section',  'analytics',        0),
  ('device-ha', 'section',  'recent',           0),
  ('device-ha', 'section',  'devices',          0),
  ('device-ha', 'section',  'system',           0),
  ('device-ha', 'section',  'enterprise',       0),
  ('device-ha', 'function', 'spools.inventory', 1),
  ('device-ha', 'function', 'spools.storage',   1),
  ('device-ha', 'function', 'printers.manage',  1),
  ('device-ha', 'function', 'printers.camera',  1),
  ('device-ha', 'function', 'printers.slots',   2),
  ('device-ha', 'function', 'printers.control', 2),
  ('device-ha', 'function', 'analytics.view',   1),
  ('device-ha', 'function', 'devices.stations', 1),
  ('device-ha', 'function', 'devices.alerts',   1);

-- 15. role_builtin_immutable (attached after seeding built-in roles and grants)
CREATE FUNCTION policy.trg_role_builtin_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.builtin THEN
      RAISE EXCEPTION 'built-in roles are immutable' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'DELETE' THEN
    IF OLD.builtin THEN
      RAISE EXCEPTION 'built-in roles are immutable' USING ERRCODE = '42501';
    END IF;
    RETURN OLD;
  END IF;
  IF OLD.builtin THEN
    IF pg_trigger_depth() > 1
       AND NEW.id = OLD.id
       AND NEW.name = OLD.name
       AND NEW.builtin = OLD.builtin
       AND NEW.device = OLD.device
       AND NEW.created_at = OLD.created_at
       AND NEW.updated_at = OLD.updated_at
       AND NEW.written_by = OLD.written_by THEN
      RETURN NEW;
    END IF;
    RAISE EXCEPTION 'built-in roles are immutable' USING ERRCODE = '42501';
  END IF;
  IF NEW.builtin THEN
    RAISE EXCEPTION 'built-in roles are immutable' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER role_builtin_immutable
  BEFORE INSERT OR UPDATE OR DELETE ON policy.role
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_role_builtin_immutable();

CREATE FUNCTION policy.trg_role_grant_builtin_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    IF EXISTS (SELECT 1 FROM policy.role r WHERE r.id = NEW.role_id AND r.builtin) THEN
      RAISE EXCEPTION 'grants of built-in roles are immutable' USING ERRCODE = '42501';
    END IF;
  END IF;
  IF TG_OP IN ('UPDATE', 'DELETE') THEN
    IF EXISTS (SELECT 1 FROM policy.role r WHERE r.id = OLD.role_id AND r.builtin) THEN
      RAISE EXCEPTION 'grants of built-in roles are immutable' USING ERRCODE = '42501';
    END IF;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER role_grant_builtin_immutable
  BEFORE INSERT OR UPDATE OR DELETE ON policy.role_grant
  FOR EACH ROW
  EXECUTE FUNCTION policy.trg_role_grant_builtin_immutable();

-- ---------------------------------------------------------------- seeds: audit.kind (78 kinds: 41 non-security + 24 existing security + 13 new security)
INSERT INTO audit.kind (name, security) VALUES
  -- 41 non-security kinds (event_kinds.py)
  ('print.started',    false),
  ('print.paused',     false),
  ('print.runout',     false),
  ('print.resumed',    false),
  ('print.finished',   false),
  ('print.failed',     false),
  ('printer.error',    false),
  ('printer.offline',  false),
  ('printer.online',   false),
  ('printer.added',    false),
  ('printer.changed',  false),
  ('printer.removed',  false),
  ('usage.recorded',   false),
  ('usage.undone',     false),
  ('spool.low',        false),
  ('spool.ok',         false),
  ('spool.added',      false),
  ('spool.opened',     false),
  ('spool.weighed',    false),
  ('spool.moved',      false),
  ('spool.emptied',    false),
  ('spool.loaded',     false),
  ('spool.unloaded',   false),
  ('spool.returned',   false),
  ('slot.cleared',     false),
  ('storage.low',      false),
  ('storage.ok',       false),
  ('condition.cleared', false),
  ('location.renamed', false),
  ('device.down',      false),
  ('device.up',        false),
  ('humidity.high',    false),
  ('humidity.ok',      false),
  ('check.failed',     false),
  ('check.ok',         false),
  ('hub.started',      false),
  ('hub.updated',      false),
  ('backup.finished',  false),
  ('backup.failed',    false),
  ('catalog.changed',  false),
  ('record.changed',   false),
  -- 24 existing security kinds (event_kinds.py)
  ('auth.login',                         true),
  ('auth.login_failed',                  true),
  ('auth.logout',                        true),
  ('auth.denied',                        true),
  ('auth.mfa_enrolled',                  true),
  ('auth.mfa_failed',                    true),
  ('auth.setup_code_used',               true),
  ('enterprise.user_changed',            true),
  ('enterprise.policy_changed',          true),
  ('enterprise.role_changed',            true),
  ('enterprise.session_revoked',         true),
  ('enterprise.sso_changed',             true),
  ('enterprise.service_account_changed', true),
  ('enterprise.setup_code_fallback',     true),
  ('enterprise.admin_login_lost',        true),
  ('enterprise.audit_rejected',          true),
  ('cert.changed',                       true),
  ('cert.expiring',                      true),
  ('siem.gap',                           true),
  ('siem.anchor',                        true),
  ('device.paired',                      true),
  ('device.removed',                     true),
  ('hub.restored',                       true),
  ('settings.changed',                   true),
  -- 13 new security kinds (CONTRACT.md §8.2; SECURITY_PREFIXES includes 'audit.')
  ('auth.factor_enrolled',          true),
  ('auth.factor_revoked',           true),
  ('auth.step_up',                  true),
  ('audit.pruned',                  true),
  ('audit.restored',                true),
  ('audit.spool_broken',            true),
  ('audit.chain_merge',             true),
  ('enterprise.db_state',           true),
  ('enterprise.db_drill',           true),
  ('enterprise.db_upgraded',        true),
  ('enterprise.db_config_missing',  true),
  ('enterprise.break_glass',        true),
  ('enterprise.context_key_rotated', true);

-- writers (api.event_append): the owner's own kinds, and the kinds only root writes (directly or from its spool)
UPDATE audit.kind SET writer = 'owner' WHERE name IN ('audit.chain_merge', 'audit.pruned', 'audit.restored');
UPDATE audit.kind SET writer = 'helper'
 WHERE name IN ('enterprise.break_glass', 'enterprise.context_key_rotated', 'enterprise.db_drill',
                'enterprise.db_upgraded');

-- conditions (event_kinds.py): each kind raises or clears only the keys of its own base
UPDATE audit.kind k SET condition = c.condition, condition_base = c.base
  FROM (VALUES
    ('print.paused',      'raises', 'print-paused'),
    ('print.runout',      'raises', 'print-paused'),
    ('print.resumed',     'clears', 'print-paused'),
    ('print.finished',    'clears', 'print-paused'),
    ('print.failed',      'clears', 'print-paused'),
    ('printer.offline',   'raises', 'printer-offline'),
    ('printer.online',    'clears', 'printer-offline'),
    ('spool.low',         'raises', 'spool-low'),
    ('spool.ok',          'clears', 'spool-low'),
    ('storage.low',       'raises', 'storage-low'),
    ('storage.ok',        'clears', 'storage-low'),
    ('condition.cleared', 'clears', NULL),
    ('device.down',       'raises', 'device-down'),
    ('device.up',         'clears', 'device-down'),
    ('humidity.high',     'raises', 'humidity-high'),
    ('humidity.ok',       'clears', 'humidity-high'),
    ('check.failed',      'raises', 'check'),
    ('check.ok',          'clears', 'check')
  ) AS c(name, condition, base)
 WHERE k.name = c.name;

-- ---------------------------------------------------------------- indexes (Q1-Q34)
CREATE UNIQUE INDEX session_token_hash_uq ON auth.session (token_hash);
CREATE INDEX session_user_created_ix ON auth.session (user_id, created_at);
CREATE INDEX session_expires_at_ix ON auth.session (expires_at);
CREATE INDEX session_saml_ix ON auth.session (saml_name_id) WHERE saml_name_id <> '';
CREATE INDEX session_oidc_ix ON auth.session (oidc_sid) WHERE oidc_sid <> '';
CREATE INDEX session_seal_user_ix ON auth.session_seal (user_id);
CREATE INDEX seal_credential_credential_ix ON auth.seal_credential (credential_id);
CREATE UNIQUE INDEX app_user_username_key_uq ON identity.app_user (username_key) INCLUDE (id, source, active, role_id);
CREATE UNIQUE INDEX app_user_federated_uq ON identity.app_user (source, issuer, subject) WHERE source <> 'local';
CREATE INDEX app_user_role_ix ON identity.app_user (role_id);
CREATE INDEX credential_user_type_state_ix ON identity.credential (user_id, type, state);
CREATE UNIQUE INDEX credential_one_password_uq ON identity.credential (user_id) WHERE type = 'password' AND state = 'active';
CREATE UNIQUE INDEX credential_one_recovery_uq ON identity.credential (user_id) WHERE type = 'recovery_codes' AND state = 'active';
CREATE UNIQUE INDEX credential_one_pending_uq ON identity.credential (user_id, type) WHERE state = 'pending';
CREATE INDEX attempt_key_at_ix ON auth.attempt (key, at);
CREATE INDEX attempt_counter_touched_ix ON auth.attempt_counter (touched_at);
CREATE INDEX helper_attempt_user_at_ix ON identity.helper_attempt (user_id, at);
CREATE INDEX signin_pending_client_ix ON auth.signin_pending (client_ip);
CREATE INDEX signin_pending_network_ix ON auth.signin_pending (network) WHERE network <> '';
CREATE INDEX signin_pending_expires_at_ix ON auth.signin_pending (expires_at);
CREATE INDEX signin_proof_expires_at_ix ON auth.signin_proof (expires_at);
CREATE INDEX pkce_code_expires_at_ix ON auth.pkce_code (expires_at);
CREATE INDEX code_grant_expires_at_ix ON auth.code_grant (expires_at);
CREATE INDEX saml_request_client_ix ON federation.saml_request (client);
CREATE INDEX saml_request_network_ix ON federation.saml_request (network) WHERE network <> '';
CREATE INDEX saml_request_expires_at_ix ON federation.saml_request (expires_at);
CREATE INDEX saml_assertion_seen_expires_at_ix ON federation.saml_assertion_seen (expires_at);
CREATE INDEX oidc_flow_client_ix ON federation.oidc_flow (client);
CREATE INDEX oidc_flow_network_ix ON federation.oidc_flow (network) WHERE network <> '';
CREATE INDEX oidc_flow_expires_at_ix ON federation.oidc_flow (expires_at);
CREATE INDEX oidc_logout_jti_until_ix ON federation.oidc_logout_jti (until);
CREATE UNIQUE INDEX service_account_token_hash_uq ON identity.service_account (token_hash);
CREATE INDEX service_account_owner_ix ON identity.service_account (owner_id);
CREATE INDEX function_section_ix ON policy.function (section);
CREATE INDEX group_rule_lower_ix ON policy.group_rule (version, source, group_lower);
CREATE INDEX event_id_ix ON audit.event (id);
CREATE INDEX event_kind_id_ix ON audit.event (kind, id);
CREATE INDEX event_subject_ix ON audit.event (subject_type, subject_id, id);
CREATE INDEX event_security_id_ix ON audit.event (id) WHERE security;
CREATE INDEX event_open_id_ix ON audit.event (id) WHERE NOT security;
CREATE INDEX event_at_brin ON audit.event USING brin (at);
CREATE INDEX event_actor_user_ix ON audit.event (actor_user_id, id) WHERE actor_user_id IS NOT NULL;
CREATE INDEX service_account_use_sa_at_ix ON identity.service_account_use (service_account_id, at);
