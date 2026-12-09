-- kind: expand
-- 0005_webauthn.sql
-- WebAuthn passkeys (identity.credential_webauthn), server-side challenges (auth.challenge), and passkey audit kinds.

INSERT INTO identity.credential_type (id, roles, phishing_resistant, secret_table)
VALUES ('webauthn', ARRAY['first', 'second'], true, 'identity.credential_webauthn')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE identity.credential_webauthn (
  credential_id   text    PRIMARY KEY,
  type            text    NOT NULL DEFAULT 'webauthn' CHECK (type = 'webauthn'),
  cred_id         bytea   NOT NULL CHECK (octet_length(cred_id) BETWEEN 1 AND 1024),
  public_key      bytea   NOT NULL CHECK (octet_length(public_key) BETWEEN 1 AND 4096),
  sign_count      bigint  NOT NULL DEFAULT 0 CHECK (sign_count >= 0),
  rp_id           text    NOT NULL CHECK (length(rp_id) BETWEEN 1 AND 253 AND rp_id !~ '[[:cntrl:]]'),
  aaguid          bytea   CHECK (aaguid IS NULL OR octet_length(aaguid) = 16),
  transports      text[]  NOT NULL DEFAULT '{}',
  uv              boolean NOT NULL DEFAULT false,
  backup_eligible boolean NOT NULL DEFAULT false,
  backup_state    boolean NOT NULL DEFAULT false,
  FOREIGN KEY (credential_id, type) REFERENCES identity.credential (id, type) ON DELETE CASCADE
);

CREATE UNIQUE INDEX credential_webauthn_cred_id_uq
  ON identity.credential_webauthn (rp_id, cred_id);

CREATE TABLE auth.challenge (
  id_hash     bytea       PRIMARY KEY CHECK (octet_length(id_hash) = 32),
  purpose     text        NOT NULL CHECK (purpose IN ('webauthn_create', 'webauthn_get', 'webauthn_step_up')),
  pending_ref bytea       CHECK (pending_ref IS NULL OR octet_length(pending_ref) = 32),
  user_id     text        REFERENCES identity.app_user (id) ON DELETE CASCADE,
  rp_id       text        NOT NULL CHECK (length(rp_id) BETWEEN 1 AND 253 AND rp_id !~ '[[:cntrl:]]'),
  uv_required boolean     NOT NULL DEFAULT false,
  challenge   bytea       NOT NULL CHECK (octet_length(challenge) = 32),
  created_at  timestamptz NOT NULL DEFAULT now(),
  expires_at  timestamptz NOT NULL,
  CHECK (expires_at > created_at),
  CHECK (expires_at <= created_at + interval '120 seconds')
);

CREATE INDEX challenge_expires_at_ix ON auth.challenge (expires_at);
CREATE INDEX challenge_user_id_ix ON auth.challenge (user_id) WHERE user_id IS NOT NULL;

INSERT INTO audit.kind (name, security, writer) VALUES
  ('auth.passkey_cloned', true, 'helper'),
  ('auth.recovery_under_phr', true, 'any')
ON CONFLICT (name) DO NOTHING;
