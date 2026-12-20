# Spoolwarden Enterprise: security reviewer packet

Historical v0.7.2 security review reference (schema v5). The threat model, grant matrix and verification checklist below describe that baseline, not a current v0.8.0 certification or schema reference. For current deployment and administration, see [Enterprise](enterprise.md); verify security contracts against the installed release.

---

## 1. Threat model

### 1.1 Trust boundaries and principals

| Principal / Component | OS User | PostgreSQL Role(s) | Trust Level |
|---|---|---|---|
| Root CLI & installer (`sudo spoolwarden ...`) | `root` | `sw_owner`, `sw_helper_r`, `sw_helper_w`, `sw_backup` | Full Hub authority |
| Root setup helper (`filament-kit-setup@.service`) | `root` | `sw_helper_r`, `sw_helper_w` | Root boundary for policy, roles, local accounts, local factor verification, seals, and local PKCE |
| PostgreSQL cluster (`postgresql@<major>-spoolwarden`) | `postgres` (or remote DBA) | `postgres` (bootstrap/upgrade only) | Root-equivalent for Enterprise database state |
| Hub service (`filament-kit.service`) | `filament-kit` | `sw_service_r`, `sw_service_w` | Untrusted for local credentials, seals, policy/role writes, and audit mutation; terminates TLS and handles federation/API traffic |
| Web unit (`filament-kit-web.service`) | `filament-kit-web` | `sw_web_r` | Read-only session/policy verifier; no write role |
| Clients (Browser, Android app, desktop sync, service accounts, paired devices) | External | None (application principals only) | Untrusted; proof-checked per request |

### 1.2 Root-equivalent assets

- `root` shell and `/run/filament-kit-setup/setup.sock`
- `/var/lib/postgresql/<major>/spoolwarden` (mode `0700`, `postgres`) and `/etc/postgresql/<major>/spoolwarden/` (`root:postgres` `0640`, byte-checked on apply)
- `/run/spoolwarden-db` (`2750 postgres:spoolwarden-db`, setgid socket folder)
- `/etc/filament-kit/root-mfa/mfa.key` (root `0600`, encrypts TOTP seeds with `enc:v2:` and per-row AAD)
- `/etc/filament-kit/enterprise/master.key` or `/etc/credstore.encrypted/spoolwarden-enterprise-master-key` (encrypts `policy.config_secret` and `ops.acme_account` with `enc:v1:`)
- `ctx.key` inside PostgreSQL (readable only by `sw_ctx`, excluded from backups; leak allows forging `app.ctx` only inside an existing DB session; rotatable via `enterprise db rotate-context-key`)
- `/etc/filament-kit/enterprise/restore-pending.xml` and `/var/backups/filament-kit/restore-<id>/live.xml` (root `0600`)
- `/etc/filament-kit/enterprise/break-glass.xml`, `setup_code_fallback`, `key_mode`, `database.xml`, and `/etc/filament-kit/enterprise/db/*` (remote credentials)

### 1.3 Compromised Hub service (`sw_service_r` + `sw_service_w`) capability analysis

| Capability | Status under compromised `filament-kit` | Controlling barrier |
|---|---|---|
| Read local password hashes (`identity.credential_password`) | **Blocked** | No table/view grant; template `secret` (helper only) |
| Read TOTP seeds, recovery codes, enrolment codes | **Blocked** | No grant; TOTP seeds encrypted under root-only `mfa.key` |
| Mint a local user session or local PKCE session | **Blocked** | `auth.session` INSERT granted only to `sw_mint`; `auth.session_mint` requires `session_user = helper_w` for `source = 'local'` |
| Create, extend or reuse a root seal | **Blocked** | `auth.session_seal` and `auth.seal_credential` writable only by `sw_helper_w`; browser-only at `aal >= 2`; `session_guard` trigger restricts updates |
| Perform root-sealed Hub operations | **Blocked** | Helper requires live `sealed = true` from `ctx.begin_user` or a valid pre-admin setup-code grant |
| Modify policy, roles, role grants, device roles, local accounts, secrets, service accounts | **Blocked** | Writable only by `sw_helper_w`; triggers prevent `admin_class` tampering and device-role escalation |
| Lift session restrictions or use AAL-1 session after 2FA enrolled | **Blocked** | Recomputed per request inside `ctx.begin_user`; restricted context capped at `self` in RLS |
| Edit, delete, prune or forge audit events / chain hashes | **Blocked** | `event_append_only` trigger; `sw_api` has INSERT-only on `audit.event`; hash computed in DB under `chain_head FOR UPDATE`; helper appends directly |
| List other users' data without a valid context | **Blocked** | Forced RLS on all tables; `security_barrier` views; `ctx.key` HMAC bound to login role, PID and transaction timestamp |
| Capture credentials typed live during compromise | **Residual** | Hub service terminates TLS and relays user input to the helper |
| Act as a user whose live token passes through the service | **Residual** | Service receives bearer tokens/cookies in live HTTP requests |
| Create/re-map federated accounts to roles reachable by policy group rules | **Residual** | `api.user_upsert_federated` trusts groups asserted by `sw_service_w`; never grants `admin_class`; real role change terminates prior sessions |
| Mint unsealed federated admin session (`admins_local_only = false`) | **Residual (opt-out)** | Blocked when `admins_local_only = true` (`admins_local_only_guard` + `auth.session_mint`) |
| Read all audit events and decrypt config secrets | **Residual** | Required for SIEM forwarding (`task = 'siem'`) and directory/OIDC/ACME egress (`master.key`) |
| Availability disruption (lockouts, revocations, false well-formed events, pool exhaustion) | **Mitigated** | Per-role `CONNECTION LIMIT` + reserved slots (`pg_use_reserved_connections`) for `sw_helper_w`/`sw_owner`; table caps; disk Checks row |

### 1.4 Attack surface and controls

| Surface | Control |
|---|---|
| SQL injection | Server-side parameter binding (`psycopg 3`), identifiers solely via `psycopg.sql.Identifier`, AST lint forbidding formatted/concatenated SQL, zero dynamic SQL in `SECURITY DEFINER` bodies |
| Role confusion | Local `peer` + `pg_ident.conf` per OS user; remote per-unit systemd `LoadCredential=`; start-up self-check verifying `current_user`, `session_user`, `ops.process_role`, attributes and owns-nothing |
| `search_path` hijacking | `SET search_path = pg_catalog, pg_temp` on every definer/trigger function; `search_path = pg_catalog` on all runtime roles; `public` schema dropped; no `CREATE` or `TEMPORARY` for runtime roles |
| `PUBLIC EXECUTE` leakage | `ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC` executed under every function-creating definer role |
| Context forgery / replay | `app.ctx` signed with HMAC-SHA256 (`ctx.key`) covering 12 fields including `session_user`, `pg_backend_pid()` and `transaction_timestamp()` microseconds; digest comparison |
| RLS gaps & side channels | `ENABLE` + `FORCE ROW LEVEL SECURITY` on every domain table; end-of-migrate RLS gate; `security_barrier = true` views; leakproof-operator catalogue check; no `RAISE` with column values |
| Extensions, `LOAD`, `COPY PROGRAM`, server files | No database `CREATE`, empty `shared_preload_libraries`, `NOSUPERUSER`, no predefined super-read roles |
| Local socket & network exposure | `listen_addresses = ''`, explicit `host all all ... reject` in `pg_hba.conf`, setgid `/run/spoolwarden-db` (`2750`), `SupplementaryGroups=spoolwarden-db` only on `filament-kit` and `filament-kit-web` |
| Remote DB TLS & authentication | `sslmode=verify-full`, private `sslrootcert` (`system` refused), `TLSv1.2+`, `cert` or `scram-sha-256` with `channel_binding=require`, `password`/`md5` refused, helper pinned to `IPAddressAllow=<hostaddr>/32` |
| Secrets in logs / core dumps | `log_statement = 'none'`, `log_parameter_max_length = 0`, `log_parameter_max_length_on_error = 0`, `LimitCORE=0` on PostgreSQL and Hub units |
| Replication abuse | `max_wal_senders = 0`, `max_replication_slots = 0`, `NOREPLICATION` on all roles |
| Timing leaks | SHA-256 hash lookups, `dummy_verify` for unknown accounts, digest-compared HMACs |
| Owner / superuser / remote DBA tampering | Unkeyed in-DB SHA-256 chain (`sw-event-v2`) anchored hourly via `siem.anchor` to external SIEM; tamper evidence holds against SIEM-stored anchors |
| Crash during restore / access widening | 6-step crash-safe in-place restore gated by both `/etc/filament-kit/enterprise/restore-pending.xml` and never-dropped `restore_state.restore_pending`; strict never-wider order (policy -> roles -> accounts/credentials/service accounts/SCIM) |

---

## 2. Database role, grant and RLS matrices

### 2.1 The 11 PostgreSQL roles

All 11 roles are `NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT`.

| Role | Login | Conn Limit | `statement_timeout` | `lock_timeout` | `idle_in_tx` | Read-Only Default | `search_path` | Special Memberships |
|---|---|---|---|---|---|---|---|---|
| `sw_owner` | yes | 2 | 0 (migrate sets) | 10 s | 60 s | off | default | `sw_views`, `sw_ctx`, `sw_mint`, `sw_api` (`INHERIT FALSE, SET TRUE`); `pg_use_reserved_connections` (`INHERIT TRUE`) |
| `sw_views` | no | — | — | — | — | — | — | View owner (`v_self`, `v_manager`, `v_auditor`, `v_admin`) |
| `sw_ctx` | no | — | — | — | — | — | — | Definer owner (`ctx.*`, `auth.second_factor_required`) |
| `sw_mint` | no | — | — | — | — | — | — | Definer owner (`auth.session_mint`) |
| `sw_api` | no | — | — | — | — | — | — | Definer owner (`api.*`, `policy.role_for_groups`, `audit._f`, `audit.payload_v2`) |
| `sw_service_r` | yes | 12 | 3 s | 1 s | 10 s | on | `pg_catalog` | Mapped to `filament-kit` |
| `sw_service_w` | yes | 8 | 5 s | 2 s | 15 s | off | `pg_catalog` | Mapped to `filament-kit` |
| `sw_web_r` | yes | 4 | 3 s | 1 s | 10 s | on | `pg_catalog` | Mapped to `filament-kit-web` |
| `sw_helper_r` | yes | 4 | 10 s | 3 s | 30 s | on | `pg_catalog` | Mapped to `root` |
| `sw_helper_w` | yes | 8 | 10 s | 3 s | 30 s | off | `pg_catalog` | Mapped to `root`; `pg_use_reserved_connections` (`INHERIT TRUE`) |
| `sw_backup` | yes | 2 | 0 | 0 | 0 | on | `pg_catalog` | Mapped to `root` |

Server defaults: `max_connections = 60`, `superuser_reserved_connections = 3`, `reserved_connections = 4`.

### 2.2 Schema (v5) and 57-table grant matrix

Codes: **D** = direct DML/SELECT; **A** = via `api.*` (`sw_api`); **M** = via `auth.session_mint` (`sw_mint`); **V** = via `v_*` views (`sw_views`); **F** = via named `ctx.*`/`api.*` function only. `sw_owner` has full ownership; `sw_backup` has `SELECT` on all schemas with `backup != 'none'` (`restore_state` and `ctx` excluded).

| Schema (backup) | Table(s) (count) | Template | Writers | Readers |
|---|---|---|---|---|
| `restore_state` (`none`) | `restore_pending` (1) | `ops` | `sw_owner` D | All 7 login roles D (`SELECT` + `FOR SELECT USING (true)`) |
| `ops` (`data`) | `schema_state`, `schema_migration`, `process`, `process_role`, `task`, `task_grant` (6) | `ops` | `sw_owner` D | All login roles D (self-check); `sw_mint` D on `process_role`; `sw_ctx` D on `process_role`, `task_grant` |
| `ops` (`data`) | `note`, `acme_account` (2) | `ops` (`key_enc`: `secret`) | `sw_service_w` A; `sw_helper_w` D (`acme_account` key rotation) | `sw_service_r` V (`v_admin`, no `key_enc`); `sw_service_w` F (`api.acme_account_get`); `sw_helper_r` D |
| `policy` (`data`) | `document`, `source_setting`, `group_rule`, `device_role` (4) | `config` | `sw_helper_w` D (INSERT only; append-only trigger) | Anonymous via `ctx.public_policy()`; `sw_service_r`/`sw_web_r` V (`v_self`); `sw_ctx`, `sw_mint` (`document`), `sw_api`; `sw_helper_r` D |
| `policy` (`data`) | `role`, `role_grant`, `function` (3) | `config` | `sw_helper_w` D (`admin_class` derived by trigger only) | `sw_service_r`/`sw_web_r` V (`v_self`); `sw_ctx`, `sw_mint` (`role`), `sw_api`; `sw_helper_r` D |
| `policy` (`data`) | `config_secret` (1) | `secret` | `sw_helper_w` D | `sw_service_w` F (`api.config_secret_get`, task `directory` only); `sw_helper_r` D |
| `identity` (`data`) | `app_user` (1) | `owned` (`id`, `enterprise.users`) | `sw_helper_w` D; `sw_service_w` A (`user_upsert_federated`, `user_touch_login`) | `sw_service_r` V (`self`/`manager`/`admin`); `sw_ctx`, `sw_mint`, `sw_api`; `sw_helper_r` D |
| `identity` (`data`) | `credential_type`, `credential` (2) | `config` / `owned` | `sw_owner` (`credential_type`); `sw_helper_w` D (`credential`) | `sw_service_r` V (`self`/`manager`/`admin` on `credential`); `sw_ctx`; `sw_helper_r` D |
| `identity` (`data`) | `credential_password`, `credential_totp`, `credential_webauthn`, `recovery_code`, `enrol_code` (`schema-only`), `helper_attempt` (`schema-only`) (6) | `secret` | `sw_helper_w` D | `sw_helper_r` D only (zero access for service/web/views) |
| `identity` (`data`) | `service_account`, `service_account_cidr` (2) | `owned` (`owner_id`, `enterprise.users`) | `sw_helper_w` D | `sw_ctx` (`begin_service_account`); `sw_service_r` V (`manager`/`admin`, no `token_hash`); `sw_helper_r` D |
| `identity` (`data`) | `service_account_disable` (1) | `config` | `sw_service_w` A (`sa_disable`); `sw_helper_w` D | `sw_ctx`; `sw_service_r` V (`admin`); `sw_helper_r` D |
| `identity` (`data`) | `service_account_use` (1, monthly partitioned) | `owned` | `sw_service_w` A (`sa_use_note`) | `sw_service_r` V (`manager`/`admin`); `sw_helper_r` D |
| `auth` (`data`) | `session` (`schema-only`) (1) | `owned` (`user_id`, `enterprise.users`) | M (`auth.session_mint` via `sw_mint`); `sw_service_w` A (`session_touch`, `session_revoke*`); `sw_helper_w` D (delete, step-up cols) | `sw_service_r` V (`self`/`manager`/`admin`, no `token_hash`); `sw_web_r` F (`ctx.begin_user`); `sw_ctx`, `sw_mint`, `sw_api`; `sw_helper_r` D |
| `auth` (`data`) | `session_seal`, `seal_credential`, `signin_proof`, `code_grant`, `challenge` (5, all `schema-only`) | `secret` | `sw_helper_w` D | `sw_helper_r` D; `sw_ctx` (`session_seal`, `seal_credential`, `code_grant`) |
| `auth` (`data`) | `signin_pending`, `attempt_counter`, `attempt`, `network_marker` (4, all `schema-only`) | `capability` | `sw_service_w` A; `sw_helper_w` D (cleanup / unlock) | `sw_service_w` F (`api.*`); `sw_helper_r` D |
| `auth` (`data`) | `pkce_code` (`schema-only`) (1) | `capability` | `sw_helper_w` D (local); `sw_service_w` A (`pkce_put_federated`) | `sw_service_w` F (`api.pkce_exchange`, federated only); `sw_helper_r` D |
| `auth` (`data`) | `session_revocation` (1) | `config` | `sw_service_w` A (`revocation_note`); `sw_helper_w` D | `sw_ctx`; `sw_service_w` F (`api.revoked_at`); `sw_helper_r` D |
| `federation` (`data`) | `saml_request` (`schema-only`), `saml_assertion_seen`, `oidc_flow` (`schema-only`), `oidc_logout_jti` (4) | `capability` | `sw_service_w` A | `sw_service_w` F (`api.*`); `sw_helper_r` D |
| `federation` (`data`) | `scim_token` (1) | `secret` | `sw_helper_w` D | `sw_helper_r` D |
| `audit` (`data`) | `event` (monthly partitioned), `chain_head`, `spool_seen` (3) | `audit` | `sw_service_w` & `sw_helper_w` A (`api.event_append`); `sw_owner` (partition drop) | `sw_service_r` V (`member` non-security, `auditor` all, own actions, task `siem`); `sw_helper_r` D. **`sw_api` has NO `SELECT` on `audit.event`** |
| `audit` (`data`) | `kind` (80 seeded rows), `chain_start` (2) | `config` | `sw_owner` (migrations) | `sw_service_r` V; `sw_api` D (`kind`); `sw_helper_r` D |
| `audit` (`data`) | `condition`, `siem_target` (2) | `audit` | `sw_service_w` & `sw_helper_w` A (`event_append` upserts/deletes `condition`); `sw_service_w` A (`siem_target_update`) | `sw_service_r` V; `sw_helper_r` D |
| `audit` (`data`) | `prune_log` (1) | `audit` | `sw_owner` D | `sw_service_r` V (`v_auditor`); `sw_helper_r` D |
| `ctx` (`none`) | `key` (1) | `secret` | `sw_owner` D (migrate, rotate) | `sw_ctx` D only (excluded from `sw_backup`) |

### 2.3 Function `EXECUTE` grant matrix

Every `GRANT EXECUTE` on a definer-owned function executes under `SET ROLE <owning_definer>` before `RESET ROLE`.

| Owning Role | Function(s) | Granted `EXECUTE` | Notes |
|---|---|---|---|
| `sw_owner` | `ops.new_id(text)` | `sw_owner`, `sw_mint`, `sw_api`, `sw_helper_w` | FIPS-safe 64-bit random hex from `uuid_send(gen_random_uuid())` |
| `sw_owner` | `audit.values_ok(text[], text[])` | `sw_owner`, `sw_api`, `sw_helper_w` | CHECK helper on `audit.event` |
| `sw_owner` | `render.ensure_partitions()` | `sw_owner` | Creates monthly partitions 3 months ahead with owner+backup ACLs only |
| `sw_ctx` | `ctx._mac`, `ctx._set`, `ctx._get` | **None (internal only)** | Never granted to any runtime, view or API role |
| `sw_ctx` | `ctx.public_policy()` | `sw_service_r`, `sw_service_w`, `sw_web_r`, `sw_helper_r`, `sw_helper_w` | Pre-sign-in toggles, `admins_local_only`, `active_admin_exists` |
| `sw_ctx` | `ctx.kind`, `user_id`, `role_id`, `aal`, `task`, `restricted`, `has`, `is_admin`, `at_least`, `visible_users` | `sw_views`, `sw_api`, `sw_service_r`, `sw_service_w`, `sw_web_r`, `sw_helper_r`, `sw_helper_w` | `ctx.at_least('manager', ...)` excludes `'device'` contexts |
| `sw_ctx` | `ctx.role_is_subset(text, text)` | `sw_ctx`, `sw_helper_r`, `sw_helper_w` | Compares effective permission levels across all `policy.function` rows |
| `sw_ctx` | `auth.second_factor_required(text)` | `sw_ctx`, `sw_helper_r`, `sw_helper_w` | Sole source of truth for local second-factor policy |
| `sw_ctx` | `ctx.begin_user(bytea)` | `sw_service_r`, `sw_service_w`, `sw_web_r`, `sw_helper_r`, `sw_helper_w` | Returns 19 columns incl. `sealed`, `restrictions`; enforces 1-cred passkey seal check & AAL-1 refusal after 2FA enrol |
| `sw_ctx` | `ctx.begin_service_account(bytea, inet)` | `sw_service_r`, `sw_service_w` | Requires non-null `expires_at > now()`, active owner & `ctx.role_is_subset(sa.role_id, owner.role_id)`, CIDR match |
| `sw_ctx` | `ctx.begin_setup_code(bytea)`, `ctx.begin_device(text)` | `sw_service_r`, `sw_service_w` | Setup-code 60 s per-request grant; device role from `policy.device_role` (never admin-class) |
| `sw_ctx` | `ctx.begin_task(text)` | `sw_service_r`, `sw_service_w`, `sw_helper_r`, `sw_helper_w` | Checked against `ops.task_grant` (incl. `('helper_r', 'maintenance')`) |
| `sw_mint` | `auth.session_mint(...)` | `sw_helper_w`, `sw_api` | Transaction-scoped `pg_advisory_xact_lock`; enforces per-user session cap, local/federated split & `admins_local_only` |
| `sw_api` | `policy.role_for_groups(text, text[])` | `sw_api` | Internal to `api.user_upsert_federated` |
| `sw_api` | `api.event_append(...)`, `api.kind_security(text[])`, `api.cleanup_expired_flows(integer)` | `sw_service_w`, `sw_helper_w` | `event_append` updates `audit.condition` directly (`raised`/`cleared`); zero `api.*` grants to any read role |
| `sw_api` | All other 31 `api.*` functions (`session_from_federated`, `pkce_*`, `session_touch`, `session_revoke*`, `revocation_note`, `revoked_at`, `pending_*`, `attempt_*`, `marker_*`, `saml_*`, `oidc_*`, `user_upsert_federated`, `user_touch_login`, `sa_*`, `config_secret_get`, `acme_account_*`, `note_set`, `siem_target_update`) | `sw_service_w` only | `api.revoked_at` on `sw_service_w` only; `api.config_secret_get` requires task `'directory'` only; read roles hold zero `api.*` grants |
| `sw_api` | `audit._f(text)`, `audit.payload_v2(...)` | `sw_api`, `sw_owner` | Canonical `sw-event-v2` hash payload builder |

### 2.3.1 Added in schema 40 (after this baseline)

Two login roles were added, so there are 13 roles and 9 login roles. All attributes of the matrix above apply to them.

| Role | Login | Conn Limit | `statement_timeout` | `lock_timeout` | `idle_in_tx` | Read-Only Default | `search_path` | Mapped to |
|---|---|---|---|---|---|---|---|---|
| `sw_inventory_r` | yes | 4 | 3 s | 1 s | 10 s | on | `pg_catalog` | `spoolwarden-inventory` |
| `sw_inventory_w` | yes | 4 | 5 s | 2 s | 15 s | off | `pg_catalog` | `spoolwarden-inventory` |

| Schema (backup) | Table | Template | Writers | Readers |
|---|---|---|---|---|
| `sw_meta` (`data`) | `datastore_singleton` (1) | `ops` | `sw_owner` D | All 9 login roles D |

- The table is empty on every Hub whose active database is not PostgreSQL. Triggers refuse `DELETE` and `TRUNCATE` for every
  role, the owner and a superuser included. `UPDATE` stays open to `sw_owner` for the function below.
- `sw_meta.raise_datastore_epoch()` is owned by `sw_owner`; `sw_owner`, `sw_service_w` and `sw_helper_w` may execute it.
- Both roles also read `restore_state.restore_pending` and the `ops` self-check tables. They have no other right.
- On a remote database both roles are optional until its administrator runs the new role script. The renderer writes no grant
  and no policy for a role that is absent; every other role stays mandatory.
- An ordinary restore refuses a dump that holds a `datastore_singleton` row, from the sidecar before any change and again from
  the loaded rows before the commit.

### 2.4 Forced RLS policy templates and view column classes

Every domain table enables and forces RLS and includes base policies for `sw_owner` (`ALL USING (true)`), `sw_backup`
(`FOR SELECT USING (true)` on backup-eligible tables), `sw_helper_r`/`sw_helper_w` (`USING (true)`), `sw_ctx` (`FOR SELECT`
on context-checked tables), `sw_mint` (`FOR SELECT/INSERT/DELETE` on `auth.session` and `FOR SELECT` on `policy.document`,
`policy.role`, `identity.app_user`, `ops.process_role`), and `sw_api` (`FOR INSERT/UPDATE/DELETE` on `audit.condition`
plus explicit policies for `audit.chain_head`, `audit.kind`, `audit.spool_seen` and `FOR INSERT` on `audit.event`).

| Template | `sw_views` `FOR SELECT` policy | `sw_api` policy |
|---|---|---|
| `owned` (col `o`, scope `s`) | `(SELECT ctx.is_admin()) OR o IN (SELECT ctx.visible_users('s'))` | Same, `OR (SELECT ctx.task()) IN (<manifest tasks>)` |
| `config` | `(SELECT ctx.kind()) IS NOT NULL` | None unless explicitly listed |
| `audit` | `(NOT security AND (SELECT ctx.kind()) IS NOT NULL) OR (SELECT ctx.at_least('auditor', NULL)) OR actor_user_id = (SELECT ctx.user_id())` | `INSERT WITH CHECK (true)` (validated in `api.event_append`) |
| `capability` | None | `(SELECT ctx.task()) IN ('signin', 'maintenance')` |
| `secret` | None | None (`config_secret` read only via `api.config_secret_get` under task `directory`) |
| `ops` | Read-only metadata `USING (true)` | As listed in manifest |

**`security_barrier = true` view column visibility (owned by `sw_views`):**

| Column class | `v_self` | `v_manager` | `v_auditor` | `v_admin` |
|---|---|---|---|---|
| `public` | yes | yes | yes | yes |
| `personal` (email, IP, user agent) | yes | yes | events only | yes |
| `internal` (`written_by`, `minted_by`) | no | no | yes | yes |
| `secret_hash`, `secret` | never | never | never | never |

**Core database triggers (all owned by `sw_owner`):** `role_admin_class_derive`, `role_admin_class_guard`
(`pg_trigger_depth() > 1`), `role_device_admin_guard`, `device_role_not_admin`, `role_raise_ends_sessions`,
`user_role_ends_sessions` (fires only on real role change or deactivation), `admins_local_only_guard`,
`credential_local_only` (refuses local credentials on all non-local sources including LDAP), `app_user_source_guard`,
`role_builtin_immutable`, `document_append_only`, `event_append_only`, `session_guard`, `sa_disable_insert_only`,
`revocation_monotonic`.

---

## 3. Verification test map (18 test groups and sign-in invariants)

### 3.1 Storage and security test groups

| # | Test group | Primary test file(s) | What is verified |
|---|---|---|---|
| 1 | **Grants & ownership** | `server/tests/test_enterprise_pg_grants.py`, `test_enterprise_pg_events.py` | Manifest + independent forbidden matrix (zero `ctx._get` / read-role `api.*`), all-7-login-role `restore_state.restore_pending` SELECT, `sw_mint` policies, `sw_api` `audit.condition` policies, `SET ROLE` function grants, `relacl`/`proacl`/`nspacl`/`datacl` & partition ACLs, owns-nothing, usable views, `event_append` under forced RLS |
| 2 | **RLS** | `server/tests/test_enterprise_pg_rls.py`, `test_enterprise_pg_migrations.py` | Every table x read role x view level x contexts A/B/none/forged/expired/revoked/other-tx/other-backend/other-role/restricted; `at_least('manager')` device refusal; `ctx.role_is_subset`; both `admins_local_only` modes; end-of-migrate RLS gate |
| 3 | **RLS performance & index plans** | `server/tests/test_enterprise_pg_perf.py` | <= 20% median overhead on 10 hottest reads; `EXPLAIN` verifies index scans below `security_barrier` |
| 4 | **Per-request validity** | `server/tests/test_enterprise_pg_rls.py`, `test_enterprise_store_core.py`, `test_enterprise_policy_eval.py` | Every `ctx.begin_user` check in both directions, AAL-1 refusal after 2FA enrol, `change_password`/`enrol_factor` via `auth.second_factor_required`, restricted -> `self` only, second `begin_user` refusal aborts request, 1-cred seal check, non-null SA expiry + owner-role subset check |
| 5 | **One engine** | `server/tests/test_enterprise_pg_repos.py`, `test_enterprise_pg_concurrency.py`, `test_enterprise_helper_seals.py` | `sw_mint`-only INSERT on `auth.session`, lifetime matrix, 20 parallel mints never exceed `max_sessions_per_user`, local/federated split, federated `aal=1`/`phr=false`/bounded `auth_time`, local PKCE via helper, PKCE records real first-factor `auth_method` |
| 6 | **Seals** | `server/tests/test_enterprise_helper_seals.py`, `test_enterprise_extensibility.py` | AAL-1 gets session and no seal, browser-only seal at `aal >= 2` (client sessions never sealed), voided by password change or factor removal, passwordless 1-cred passkey seal with schema extension, step-up raises upward only via helper |
| 7 | **Triggers** | `server/tests/test_enterprise_pg_schema.py`, `test_enterprise_domain_cutover.py`, `test_enterprise_helper_pg.py` | `admin_class` derivation & direct-write refusal, SSO same-role no-op vs real role change/deactivation, all 7 device keys refuse admin-class, `admins_local_only_guard` + 5 Python policy refusals, credentials refused for every non-local source incl. LDAP |
| 8 | **Event chain** | `server/tests/test_enterprise_pg_events.py`, `test_enterprise_pg_siem.py`, `test_enterprise_store_core.py` | Parallel gapless IDs & verifiable chain, `audit.kind == event_kinds.KINDS` (80 kinds), security timeout rollback vs non-security savepoint -> spool via `api.kind_security`, unknown kind refused, DB vs Python `payload_v2` vectors, condition copy survives partition drop, SIEM target fields round-trip |
| 9 | **Event ID continuity** | `server/tests/test_enterprise_pg_events.py`, `test_enterprise_pg_backup_restore.py`, `android/.../alerts/EventsLoopTest.kt` | Enable file import, disable carry, DB-unreachable carry past `db-high.xml` + `audit.chain_merge`, restore never reuses ID, Android `isNewStore` never triggers across transitions |
| 10 | **Setup page before sign-in** | `server/tests/test_enterprise_pg_rls.py`, `test_enterprise_surfaces_api_hub.py`, `test_enterprise_helper_pg.py` | `public_policy().active_admin_exists` under both `admins_local_only` settings, service unlock gate matches `setup_code_fallback_effective`, 60 s `code_grant` issued on both explicit setup code and trusted-computer token and rejected in a second request |
| 11 | **Extensibility** | `server/tests/test_enterprise_extensibility.py` | Applies both schema extension worked examples (`webauthn` + passwordless AAL-2 seal, and `usage.spool_checkout` partitioned table); existing catalogue byte-identical; `usage` dumped, restored, drilled and pruned |
| 12 | **Restore & drill** | `server/tests/test_enterprise_pg_backup_restore.py`, `test_enterprise_pg_drill.py` | Crash injected after every step (0–4) leaves store closed via `restore_state.restore_pending`; `--resume`; `--abandon` (incl. disaster mode keeping store closed); seed deletion before load; strict never-wider order (policy -> roles -> accounts); `--allow-wider`; disaster mode; drill executes `restore.run` with zero SQL of its own |
| 13 | **Older release over newer schema** | `server/tests/test_enterprise_pg_migrations.py` | Additive-only render over newer compatible schema, never revokes, refuses incompatible `compatible_from` |
| 14 | **Retention** | `server/tests/test_enterprise_domain_cutover.py`, `test_enterprise_pg_health.py` | Monthly single-tx `DETACH PARTITION` + `DROP TABLE` with anchor, refused ahead of SIEM cursor, effective 365-day Enterprise floor (`0` -> `events.keep_days`, `< 365` raised, `1..364` refused in policy) |
| 15 | **Remote server** | `server/tests/test_enterprise_pg_remote.py`, `test_enterprise_store_core.py` | TLS cluster + DBA provisioning script + all start-up refusals (`verify-full`, `sslrootcert=system`, `password`/`md5`, privileged/shared/owning roles, PG < 16, non-UTF8) |
| 16 | **Static lint & catalogues** | `server/tests/test_enterprise_pg_migrations.py`, `server/tests/test_catalogue_keys.py`, `server/tests/test_enterprise_invariants.py`, `tests/test_design_tokens.py`, `tests/test_design_strings.py` | `psycopg`/SQL confined to `store/`, no formatted SQL, no non-transactional migration DDL, expand/contract checks, no `RAISE` with column values, sole Python mint AST check, zero provider IDs in auth core, token/string sync |
| 17 | **Module OFF & Fail closed** | `server/tests/test_enterprise_pg_apply.py`, `test_enterprise_pg_break_glass.py`, `test_enterprise_module_off_pg.py` | Subprocess with Enterprise off asserts `"psycopg" not in sys.modules`, zero PG connections, zero PG apply actions, base-install `store_reply_events` intact; stopped cluster -> `503`, ignored legacy files cannot relax sign-in, spool drains once |
| 18 | **Root tests & Characterisation** | `server/tests/test_enterprise_char_signin.py`, `test_enterprise_char_store.py`, `test_enterprise_totp_vectors.py`, `test_enterprise_pg_root_install.py`, `test_enterprise_pg_cli.py`, migrated legacy `test_enterprise_*.py` | Real `--root` installer, OS `peer`/`pg_ident`, setgid socket group/mode, idempotent apply, uninstall keep/purge, `db upgrade`, preserved rootfs node IDs, baseline HTTP golden parity & RFC 4226/6238 TOTP vectors |

### 3.2 Sign-in framework invariants

| Invariant | Tests |
|---|---|
| Single core sign-in engine across API, Hub, Web, Android, and desktop sync | `test_enterprise_auth_engine.py`, `test_enterprise_surfaces_api_hub.py`, `test_enterprise_surface_web.py`, `EnterpriseAuthTest.kt`, `pc-sync/tests/test_enterprise_login.py` |
| Single session mint (`signin.complete` -> `sessions._mint_session` -> `auth.session_mint`) | `test_enterprise_invariants.py`, `test_enterprise_pg_repos.py` |
| Pluggable `AuthenticatorProvider` registry with zero provider IDs in auth core | `test_enterprise_providers.py`, `test_enterprise_invariants.py`, `test_enterprise_dummy_provider.py` |
| Uniform security treatment across all registered providers | `test_enterprise_conformance.py` |
| Single second-factor policy decision (`auth.second_factor_required`) | `test_enterprise_policy_eval.py`, `test_enterprise_pg_rls.py` |
| PyJWT for OIDC ID & back-channel logout tokens, PHC scrypt (`ln=17,r=8,p=1`), RFC TOTP vectors | `test_enterprise_oidc_pyjwt.py`, `test_enterprise_oidc.py`, `test_enterprise_password_hash.py`, `test_enterprise_totp_vectors.py` |

---

## 4. Passkey (`webauthn`) provider checklist

The WebAuthn provider extends the sign-in framework and PostgreSQL storage manifest. The design requirement is to preserve existing tables, constraints, grants, views, RLS policies and authentication core files. The checklist below records the implementation requirements.

### 4.1 Schema & manifest addition (`0005_webauthn.sql`, kind `expand`)

- [x] Insert `('webauthn', ARRAY['first','second'], true, 'identity.credential_webauthn')` into `identity.credential_type`.
- [x] Create `identity.credential_webauthn` (`credential_id` PK, `type = 'webauthn'`, `cred_id` `bytea` 16..1023 bytes unique index, `public_key` `bytea` <= 2048 bytes, `sign_count >= 0`, `rp_id`, `aaguid`, `transports`, `uv`, `backup_eligible`, `backup_state`, FK `(credential_id, type)` -> `identity.credential (id, type) ON DELETE CASCADE`).
- [x] Create `auth.challenge` (`id_hash` `bytea(32)` PK, `purpose IN ('webauthn_get','webauthn_create','step_up')`, `pending_ref`, `user_id` FK ON DELETE CASCADE, `rp_id`, `uv_required`, `challenge` `bytea(32)`, `created_at`, `expires_at <= created_at + interval '120 seconds'`, indexes on `expires_at` and `user_id`).
- [x] Add both tables to `store/manifest.xml` with template `secret` (writer `helper_w`; readers `helper_r` and backup; `auth.challenge` marked `backup="schema-only"`).
- [x] Verify `auth.session_seal` (`factor_count BETWEEN 1 AND 8`, `aal >= 2`) and `ctx.begin_user`'s single-credential phishing-resistant seal rule work unchanged for passwordless UV passkeys.

### 4.2 Provider & helper implementation

- [x] Hash-pin `python-fido2` (BSD-2, depends only on pinned `cryptography`) in `server/spoolwarden/enterprise-requirements.txt` and import it lazily inside `enterprise/auth/providers/webauthn.py`.
- [x] Register `WebAuthnProvider` in `enterprise/auth/providers/__init__.py` implementing `AuthenticatorProvider` (`kind = Kind.POSSESSION`, `roles = frozenset({"first", "second"})`, `phishing_resistant = True`, `verifier = "helper"`, `credential_type = "webauthn"`).
- [x] Generate and store 32-byte challenges strictly inside the root helper (`auth.challenge`, 120 s max TTL, single-use `DELETE ... RETURNING` on first verify attempt).
- [x] Verify `clientDataJSON` (`type`, `challenge`, exact policy origin allow-list, `crossOrigin = false`), `authenticatorData` (`rpIdHash = SHA-256(policy rp_id)`, `UP`, `UV` when required), COSE signature against stored `public_key`, and per-user random `identity.app_user.webauthn_handle` for discoverable sign-ins.
- [x] Never trust public keys, origin, `rp_id`, verified flags, or arbitrary user IDs supplied by the Hub service to the helper.
- [x] Enforce signature-counter regression detection: accept `(0, 0)` for synced passkeys; refuse non-increasing nonzero counters and emit a high-severity possible-cloned-authenticator audit event.
- [x] Apply policy settings: `rp_id` (never derived from `Host` header), explicit allowed origins, user verification (`preferred`/`required`), authenticator attachment, per-role `backup_eligible` (device-bound only) control, attestation (`none` default), and `require_phishing_resistant_admins`.
- [x] Add `ent_passkey_*` UI strings to `strings/{en,de,ru}.json` and rebuild generated token outputs.

### 4.3 Security & client-surface checklist

- [x] **Enrolment guard:** first second-factor registration requires an administrator enrolment code; adding another passkey requires same-request step-up with an existing second factor. Removing the last second factor while required by policy returns `409 last_factor_required`.
- [x] **Downgrade prevention:** presence of any active `webauthn` credential triggers `NEED` after password sign-in; `require_phishing_resistant_admins` rejects TOTP for admin accounts.
- [x] **No user enumeration:** `allowCredentials` populated only after password verification; empty list for passwordless; constant shape/timing for unknown users.
- [x] **Recovery-code restrictions:** recovery-code sign-in under phishing-resistant policy produces a restricted session (`enrol_phr`) and a high-severity audit event.
- [x] **Non-local refusal:** `webauthn` enrolment and credential writes refused for `ldap`, `saml`, `oidc`, and `scim` accounts (enforced by `applicable()`, `credential_local_only`, and `webauthn_handle` CHECK).
- [x] **Origin & certificate constraints:** refuse IP addresses and warn on untrusted/self-signed certificates; protect `rp_id` changes while passkeys exist unless explicitly retiring existing passkeys.
- [x] **Client surfaces:** Hub setup page and phone web app run WebAuthn natively; Android uses Chrome Custom Tab (`/auth/client-login`, noting native Credential Manager requires a public RP ID with Digital Asset Links); desktop sync uses system browser + loopback PKCE; remote web unit keeps TOTP relay (gap documented); CLI provides `passkey list/remove` and break-glass management.
- [x] **Conformance & extensibility tests:** pass `test_enterprise_conformance.py`, `test_enterprise_extensibility.py` (catalogue byte-identical outside new objects), and all WebAuthn threat tests (wrong origin, iframe, challenge replay, counter regression, non-local refusal, helper-only sealing).
