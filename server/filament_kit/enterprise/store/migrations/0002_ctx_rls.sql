-- 0002_ctx_rls.sql
-- kind: expand
-- release: 0.6.12
--
-- Context HMAC key, per-transaction verified context functions, per-request
-- session validity (ctx.begin_user), role subset check, and second-factor rule.

CREATE TABLE ctx.key (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  ikey bytea NOT NULL CHECK (octet_length(ikey) = 64),
  okey bytea NOT NULL CHECK (octet_length(okey) = 64),
  created_at timestamptz NOT NULL DEFAULT now()
);

GRANT USAGE ON SCHEMA ctx, auth, policy, identity, ops TO sw_ctx;
GRANT CREATE ON SCHEMA ctx, auth TO sw_ctx;

SET ROLE sw_ctx;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

-- ---------------------------------------------------------------- internal MAC & context storage
-- Internal only: ctx._mac, ctx._set, and ctx._get are NEVER granted to any other role.

CREATE FUNCTION ctx._mac(p bytea) RETURNS bytea
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT sha256(k.okey || sha256(k.ikey || p))
    FROM ctx.key k
$$;

CREATE FUNCTION ctx._set(
  p_kind text,
  p_user text,
  p_role text,
  p_aal smallint,
  p_session text,
  p_task text,
  p_admin boolean,
  p_restricted boolean
) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  body text;
  mac bytea;
BEGIN
  -- bound to the login role, the backend and the transaction's start time; no transaction id, so contexts work on a
  -- hot standby
  body := array_to_string(ARRAY[
    'c1',
    p_kind,
    coalesce(p_user, ''),
    coalesce(p_role, ''),
    p_aal::text,
    coalesce(p_session, ''),
    coalesce(p_task, ''),
    CASE WHEN p_admin THEN '1' ELSE '0' END,
    CASE WHEN p_restricted THEN '1' ELSE '0' END,
    session_user::text,
    pg_backend_pid()::text,
    ((extract(epoch FROM transaction_timestamp()) * 1000000)::bigint)::text
  ], '|');
  mac := ctx._mac(convert_to(body, 'UTF8'));
  IF mac IS NULL THEN
    RAISE EXCEPTION 'context key not initialised' USING ERRCODE = '55000';
  END IF;
  PERFORM set_config('app.ctx', body || '|' || encode(mac, 'hex'), true);
END $$;

CREATE FUNCTION ctx._get() RETURNS text[]
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  raw text := current_setting('app.ctx', true);
  p text[];
  body text;
  mac bytea;
BEGIN
  IF raw IS NULL OR raw = '' THEN
    RETURN NULL;
  END IF;
  p := string_to_array(raw, '|');
  IF cardinality(p) <> 13 OR p[1] <> 'c1' THEN
    RETURN NULL;
  END IF;
  body := array_to_string(p[1:12], '|');
  mac := ctx._mac(convert_to(body, 'UTF8'));
  IF mac IS NULL
     OR sha256(convert_to(encode(mac, 'hex'), 'UTF8')) IS DISTINCT FROM sha256(convert_to(p[13], 'UTF8'))
     OR p[10] <> session_user::text
     OR p[11] <> pg_backend_pid()::text
     OR p[12] <> ((extract(epoch FROM transaction_timestamp()) * 1000000)::bigint)::text THEN
    RETURN NULL;
  END IF;
  RETURN p;
END $$;

-- ---------------------------------------------------------------- internal helpers on a verified context
-- Internal only, like ctx._get: they take the array ctx._get() returned, so a public function verifies the
-- context once and passes it down instead of each nested check calling ctx._get again. Never granted to any
-- role, so no caller can hand them an array of its own. Not SECURITY DEFINER: they only run inside the sw_ctx
-- functions below.

CREATE FUNCTION ctx._has_p(p text[], p_fn text, p_level smallint) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT coalesce(
    (SELECT g.level >= p_level
       FROM policy.role_grant g
      WHERE g.role_id = p[4]
        AND g.scope = 'function'
        AND g.name = p_fn),
    (SELECT g.level >= p_level
       FROM policy.role_grant g
      WHERE g.role_id = p[4]
        AND g.scope = 'section'
        AND g.name = split_part(p_fn, '.', 1)),
    false
  )
$$;

-- The one assurance floor rule, and the only place SQL decides a floor. p_floor names what the caller asks for:
--   'none'            self and member reads and writes: always met;
--   'manager'         manager-level reads of other accounts' rows: manager_min_aal;
--   'auditor'         auditor-level reads: auditor_min_aal;
--   'admin'           administrator-level reads: admin_min_aal;
--   'manage'          writes that change another account: admin_min_aal whatever p_target_admin says, as every
--                     such write needs RW on enterprise.users, an administrator-class function;
--   'admin_function'  writes that need RW on an administrator-class function: admin_min_aal.
-- Who is measured: a user by its session's aal, except an LDAP session while step_up.directory_exempt is on, which
-- meets every floor (an LDAP password session is aal 1 and cannot step up). A service account is exempt while
-- step_up.service_accounts_exempt is on and counts as aal 1 when it is off. A device meets no floor but 'none'. A
-- setup-code context with admin level meets every floor, one without meets none. A task is not subject. Any other
-- floor or context kind fails closed.
CREATE FUNCTION ctx._floor_ok_p(p text[], p_floor text, p_target_admin boolean) RETURNS boolean
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  d record;
  need smallint;
BEGIN
  IF p IS NULL OR p_floor IS NULL THEN
    RETURN false;
  END IF;
  IF p_floor = 'none' THEN
    RETURN true;
  END IF;
  IF p_floor NOT IN ('manager', 'auditor', 'admin', 'manage', 'admin_function') THEN
    RETURN false;
  END IF;
  CASE p[2]
    WHEN 'task' THEN
      RETURN true;
    WHEN 'setup_code' THEN
      RETURN p[8] = '1';
    WHEN 'user', 'service_account' THEN
      NULL;
    ELSE
      RETURN false;
  END CASE;

  SELECT x.manager_min_aal, x.auditor_min_aal, x.admin_min_aal,
         x.step_up_directory_exempt, x.step_up_service_accounts_exempt
    INTO d
    FROM policy.document x
   ORDER BY x.version DESC
   LIMIT 1;
  need := coalesce(CASE p_floor
    WHEN 'manager' THEN d.manager_min_aal
    WHEN 'auditor' THEN d.auditor_min_aal
    WHEN 'admin' THEN d.admin_min_aal
    WHEN 'admin_function' THEN d.admin_min_aal
    WHEN 'manage' THEN d.admin_min_aal
  END, 1::smallint);

  IF p[2] = 'service_account' THEN
    RETURN coalesce(d.step_up_service_accounts_exempt, true) OR need <= 1;
  END IF;
  IF coalesce(d.step_up_directory_exempt, false)
     AND p[6] <> ''
     AND EXISTS (SELECT 1 FROM auth.session s WHERE s.id = p[6] AND s.auth_method = 'ldap') THEN
    RETURN true;
  END IF;
  RETURN coalesce(p[5]::smallint >= need, false);
END $$;

-- The account a context acts for under the own-account rule: a user session's own account, or the owner of a service
-- account's key (none for an ownerless command-line key); none for every other kind.
CREATE FUNCTION ctx._own_account_p(p text[]) RETURNS text
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN p IS NULL THEN NULL
    WHEN p[2] = 'user' THEN nullif(p[3], '')
    WHEN p[2] = 'service_account' THEN
      (SELECT s.owner_id FROM identity.service_account s WHERE s.id = p[6])
    ELSE NULL
  END
$$;

CREATE FUNCTION ctx._is_admin_p(p text[]) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN p IS NULL OR p[9] = '1' THEN false
    WHEN p[2] = 'setup_code' THEN p[8] = '1'
    -- the built-in administrator role, never admin-class alone: a custom role reads through its manager scopes. A
    -- service account is never administrator level, whatever role it holds.
    WHEN p[2] = 'user' THEN
      p[4] = 'administrator'
      AND EXISTS (SELECT 1 FROM policy.role r WHERE r.id = p[4] AND r.builtin)
      AND ctx._floor_ok_p(p, 'admin', false)
    ELSE false
  END
$$;

CREATE FUNCTION ctx._at_least_p(p text[], p_tier text, p_fn text) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN p IS NULL THEN false
    WHEN p_tier = 'member' THEN true
    -- the auditor floor holds for administrators too, as step-up asks it of every account reading the audit
    WHEN p_tier = 'auditor' AND NOT ctx._floor_ok_p(p, 'auditor', false) THEN false
    WHEN ctx._is_admin_p(p) THEN true
    WHEN p[9] = '1' THEN false
    WHEN p_tier = 'manager' THEN
      p[2] IN ('user', 'service_account')
      AND p_fn IS NOT NULL
      AND EXISTS (SELECT 1 FROM policy.function f WHERE f.name = p_fn AND f.manager_scope)
      AND ctx._has_p(p, p_fn, 1::smallint)
      AND ctx._floor_ok_p(p, 'manager', false)
    WHEN p_tier = 'auditor' THEN
      (p[2] = 'task' AND p[7] = 'siem')
      OR (p[2] IN ('user', 'service_account')
          AND ctx._has_p(p, 'enterprise.audit', 1::smallint))
    ELSE false
  END
$$;

CREATE FUNCTION ctx._visible_users_p(c text[], p_fn text) RETURNS SETOF text
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF c IS NULL THEN
    RETURN;
  END IF;
  IF c[2] = 'user' THEN
    RETURN NEXT c[3];
  END IF;
  IF ctx._at_least_p(c, 'manager', p_fn) THEN
    RETURN QUERY
      SELECT u.id
        FROM identity.app_user u
        JOIN policy.role r ON r.id = u.role_id
       WHERE NOT r.admin_class
         AND (c[2] <> 'user' OR u.id <> c[3]);
  END IF;
  -- a holder of p_fn RW (a declared manager scope) also sees every account it may manage, administrator-class peers
  -- included (ctx._may_manage_p, below)
  IF c[9] <> '1'
     AND c[2] IN ('user', 'service_account')
     AND EXISTS (SELECT 1 FROM policy.function f WHERE f.name = p_fn AND f.manager_scope)
     AND ctx._has_p(c, p_fn, 2::smallint) THEN
    RETURN QUERY
      SELECT u.id
        FROM identity.app_user u
        JOIN policy.role r ON r.id = u.role_id
       WHERE r.admin_class
         AND (c[2] <> 'user' OR u.id <> c[3])
         AND ctx._may_manage_p(c, u.id, p_fn);
  END IF;
END $$;

-- ---------------------------------------------------------------- context accessors

CREATE FUNCTION ctx.kind() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT (ctx._get())[2]
$$;

CREATE FUNCTION ctx.user_id() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT nullif((ctx._get())[3], '')
$$;

CREATE FUNCTION ctx.role_id() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT nullif((ctx._get())[4], '')
$$;

CREATE FUNCTION ctx.aal() RETURNS smallint
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ((ctx._get())[5])::smallint
$$;

-- a user's session; a service account's context keeps its key's id in the same slot, which this never returns
CREATE FUNCTION ctx.session_id() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  WITH c AS (SELECT ctx._get() AS p)
  SELECT CASE WHEN c.p[2] = 'user' THEN nullif(c.p[6], '') END
    FROM c
$$;

CREATE FUNCTION ctx.task() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT nullif((ctx._get())[7], '')
$$;

CREATE FUNCTION ctx.restricted() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT coalesce((ctx._get())[9] = '1', true)
$$;

-- The public checks verify the context once (ctx._get) and pass it to the internal helpers above.

-- A restricted context holds no function; p_fn must name a row of policy.function (a section is not a function); a
-- write (level 2) on an administrator-class function (enterprise.*, system.*, devices.paired, and their sections)
-- needs the administrator floor (ctx._floor_ok_p); other functions have none.
CREATE FUNCTION ctx.has(p_fn text, p_level smallint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  WITH c AS (SELECT ctx._get() AS p)
  SELECT coalesce(
    c.p IS NOT NULL
    AND c.p[9] <> '1'
    AND EXISTS (SELECT 1 FROM policy.function f WHERE f.name = p_fn)
    AND ctx._has_p(c.p, p_fn, p_level)
    AND (p_level < 2
         OR NOT (split_part(p_fn, '.', 1) IN ('enterprise', 'system') OR p_fn IN ('devices', 'devices.paired'))
         OR ctx._floor_ok_p(c.p, 'admin_function', false)),
    false)
  FROM c
$$;

-- The account this context acts for under the own-account rule (ctx._own_account_p): the writers that clear one
-- account's counters and markers refuse it.
CREATE FUNCTION ctx.own_account() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx._own_account_p(ctx._get())
$$;

CREATE FUNCTION ctx.is_admin() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx._is_admin_p(ctx._get())
$$;

CREATE FUNCTION ctx.at_least(p_tier text, p_fn text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx._at_least_p(ctx._get(), p_tier, p_fn)
$$;

CREATE FUNCTION ctx.visible_users(p_fn text) RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx._visible_users_p(ctx._get(), p_fn)
$$;

-- ---------------------------------------------------------------- pre-sign-in policy & RBAC subset

-- active_admin_exists: an active built-in administrator exists, that is at least one active account holds the role
-- administrator, a local one while admins_local_only is on. An administrator-class custom role never counts.
CREATE FUNCTION ctx.public_policy()
RETURNS TABLE (
  version bigint,
  toggles_on text[],
  admins_local_only boolean,
  active_admin_exists boolean
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  WITH d AS (
    SELECT doc.version, doc.toggles_on, doc.admins_local_only
      FROM policy.document doc
     ORDER BY doc.version DESC
     LIMIT 1
  )
  SELECT d.version,
         d.toggles_on,
         d.admins_local_only,
         EXISTS (
           SELECT 1
             FROM identity.app_user u
            WHERE u.active
              AND u.role_id = 'administrator'
              AND (NOT d.admins_local_only OR u.source = 'local')
         )
    FROM d
$$;

CREATE FUNCTION ctx.role_is_subset(p_sub text, p_sup text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT
    p_sub IS NOT NULL
    AND p_sup IS NOT NULL
    AND EXISTS (SELECT 1 FROM policy.role WHERE id = p_sub)
    AND EXISTS (SELECT 1 FROM policy.role WHERE id = p_sup)
    AND NOT EXISTS (
      SELECT 1
        FROM policy.function f
        LEFT JOIN policy.role_grant sub_fn
          ON sub_fn.role_id = p_sub AND sub_fn.scope = 'function' AND sub_fn.name = f.name
        LEFT JOIN policy.role_grant sub_sec
          ON sub_sec.role_id = p_sub AND sub_sec.scope = 'section' AND sub_sec.name = f.section
        LEFT JOIN policy.role_grant sup_fn
          ON sup_fn.role_id = p_sup AND sup_fn.scope = 'function' AND sup_fn.name = f.name
        LEFT JOIN policy.role_grant sup_sec
          ON sup_sec.role_id = p_sup AND sup_sec.scope = 'section' AND sup_sec.name = f.section
       WHERE coalesce(sub_fn.level, sub_sec.level, 0::smallint)
           > coalesce(sup_fn.level, sup_sec.level, 0::smallint)
    )
$$;

-- ---------------------------------------------------------------- delegated administration (per target account)
-- ctx._may_manage_p is internal like the other ctx._*_p helpers: never granted.

-- Never for the caller's own account (ctx._own_account_p: a user's own, a service account key's owner; whatever its
-- role, the built-in administrator included) nor for a restricted context. Otherwise true for the built-in
-- administrator (ctx._is_admin_p), or when a user context (never a service account's key or a device) holds p_fn RW at
-- the floor for writes on another account (ctx._floor_ok_p 'manage': admin_min_aal), the target's role is a subset of
-- the caller's, and the target does not hold the built-in administrator role. A key is exempt from the floors, so it
-- never administers accounts; its manager-level reads stay.
CREATE FUNCTION ctx._may_manage_p(p text[], p_user_id text, p_fn text) RETURNS boolean
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE
    WHEN p IS NULL OR p[9] = '1' OR p_user_id IS NULL THEN false
    WHEN p_user_id = ctx._own_account_p(p) THEN false
    WHEN ctx._is_admin_p(p) THEN true
    WHEN p[2] <> 'user' OR p_fn IS NULL THEN false
    ELSE coalesce((
      SELECT u.role_id <> 'administrator'
             AND ctx._has_p(p, p_fn, 2::smallint)
             AND ctx._floor_ok_p(p, 'manage', tr.admin_class)
             AND ctx.role_is_subset(u.role_id, p[4])
        FROM identity.app_user u
        JOIN policy.role tr ON tr.id = u.role_id
       WHERE u.id = p_user_id), false)
  END
$$;

-- The built-in administrator role at admin_min_aal, or a setup-code context with admin level (the same predicate
-- as ctx.is_admin, named for the writes that stay the built-in administrator's). A service account's key context is
-- never the built-in administrator, whatever role its row holds (ctx._is_admin_p).
CREATE FUNCTION ctx.is_builtin_admin() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx._is_admin_p(ctx._get())
$$;

-- Task maintenance opened by the root helper's own process (helper_w or helper_r, ops.process_role): the maintenance
-- powers that stay root's (revoking every session, deleting markers by prefix, disabling an ownerless key). The
-- service's maintenance task is not this.
CREATE FUNCTION ctx.is_root_task() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  WITH c AS (SELECT ctx._get() AS p)
  SELECT coalesce(c.p[2] = 'task' AND c.p[7] = 'maintenance', false)
         AND EXISTS (SELECT 1 FROM ops.process_role pr
                      WHERE pr.process IN ('helper_w', 'helper_r') AND pr.role = session_user)
    FROM c
$$;

CREATE FUNCTION ctx.may_manage(p_user_id text, p_fn text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT ctx._may_manage_p(ctx._get(), p_user_id, p_fn)
$$;

-- Whether this context may disable service account p_id: the built-in administrator; a user context disabling a key
-- it owns, restricted or not (narrowing one's own access is never refused); or an unrestricted user context holding enterprise.users RW whose role
-- covers the key's role, at the floor for writes on another account (ctx._floor_ok_p 'manage', as ctx.may_manage),
-- unless the key is an ownerless command-line key or holds the built-in administrator role (both the built-in
-- administrator's alone). A key never disables a key.
CREATE FUNCTION ctx.may_disable_service_account(p_id text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  WITH c AS (SELECT ctx._get() AS p)
  SELECT CASE
    WHEN c.p IS NULL THEN false
    WHEN c.p[9] = '1' THEN c.p[2] = 'user' AND coalesce((
      SELECT s.owner_id IS NOT NULL AND s.owner_id = nullif(c.p[3], '')
        FROM identity.service_account s
       WHERE s.id = p_id), false)
    WHEN ctx._is_admin_p(c.p) THEN true
    WHEN c.p[2] <> 'user' THEN false
    ELSE coalesce((
      SELECT (s.owner_id IS NOT NULL AND s.owner_id = nullif(c.p[3], ''))
             OR (NOT (s.owner_id IS NULL AND s.created_by = 'cli')
                 AND s.role_id <> 'administrator'
                 AND ctx._has_p(c.p, 'enterprise.users', 2::smallint)
                 AND ctx._floor_ok_p(c.p, 'manage', r.admin_class)
                 AND ctx.role_is_subset(s.role_id, c.p[4]))
        FROM identity.service_account s
        JOIN policy.role r ON r.id = s.role_id
       WHERE s.id = p_id), false)
  END
  FROM c
$$;

-- ---------------------------------------------------------------- second-factor rule & context openers
-- A token, or a setup-code grant reference, is stored as sha256 of the hash the kit presents (itself sha256 of the
-- raw token): each opener hashes the presented value once more, so a stored value (from a dump) opens nothing.

CREATE FUNCTION auth.second_factor_required(p_user_id text) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
  SELECT coalesce((
    SELECT u.source = 'local' AND (
             'mfa_enabled' = ANY (d.toggles_on)
             OR 'mfa_require_all_local' = ANY (d.toggles_on)
             OR ('mfa_require_admins' = ANY (d.toggles_on) AND r.admin_class)
           )
      FROM identity.app_user u
      JOIN policy.role r ON r.id = u.role_id,
      LATERAL (
        SELECT toggles_on FROM policy.document ORDER BY version DESC LIMIT 1
      ) d
     WHERE u.id = p_user_id
  ), false)
$$;

CREATE FUNCTION ctx.begin_service_account(p_token_hash bytea, p_ip inet)
RETURNS TABLE (service_account_id text, role_id text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  s identity.service_account%ROWTYPE;
  t timestamptz := statement_timestamp();
BEGIN
  PERFORM set_config('app.ctx', '', true);
  IF p_token_hash IS NULL OR octet_length(p_token_hash) <> 32 THEN
    RETURN;
  END IF;
  SELECT * INTO s
    FROM identity.service_account x
   WHERE x.token_hash = sha256(p_token_hash)
     AND x.active
     AND x.expires_at IS NOT NULL
     AND x.expires_at > t
     AND NOT EXISTS (
       SELECT 1 FROM identity.service_account_disable d
        WHERE d.service_account_id = x.id
     )
     AND (
       (x.owner_id IS NULL AND x.created_by = 'cli')
       OR EXISTS (
         SELECT 1 FROM identity.app_user u
          WHERE u.id = x.owner_id
            AND u.active
            AND ctx.role_is_subset(x.role_id, u.role_id)
       )
     )
     AND (
       NOT EXISTS (
         SELECT 1 FROM identity.service_account_cidr c
          WHERE c.service_account_id = x.id
       )
       OR (
         p_ip IS NOT NULL
         AND EXISTS (
           SELECT 1 FROM identity.service_account_cidr c
            WHERE c.service_account_id = x.id
              AND p_ip <<= c.cidr
         )
       )
     );
  IF NOT FOUND THEN
    RETURN;
  END IF;
  -- the key's id rides in the session slot: the own-account rule reads its owner (ctx._own_account_p)
  PERFORM ctx._set('service_account', NULL, s.role_id, 1::smallint, s.id, NULL, false, false);
  RETURN QUERY SELECT s.id, s.role_id;
END $$;

-- A grant opens only for the client the helper issued it to (auth.code_grant.client: the page's client key).
CREATE FUNCTION ctx.begin_setup_code(p_grant_hash bytea, p_client text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  g auth.code_grant%ROWTYPE;
BEGIN
  PERFORM set_config('app.ctx', '', true);
  IF p_grant_hash IS NULL OR octet_length(p_grant_hash) <> 32 OR p_client IS NULL THEN
    RETURN false;
  END IF;
  SELECT * INTO g
    FROM auth.code_grant
   WHERE ref_hash = sha256(p_grant_hash)
     AND client = p_client
     AND expires_at > statement_timestamp();
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  PERFORM ctx._set('setup_code', NULL, NULL, 1::smallint, NULL, NULL, g.admin_level, false);
  RETURN true;
END $$;

CREATE FUNCTION ctx.begin_device(p_kind text) RETURNS text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  rid text;
BEGIN
  PERFORM set_config('app.ctx', '', true);
  IF p_kind IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT dr.role_id INTO rid
    FROM policy.device_role dr
    JOIN policy.role r ON r.id = dr.role_id
   WHERE dr.version = (SELECT max(version) FROM policy.document)
     AND dr.kind = p_kind
     AND NOT r.admin_class;
  IF rid IS NULL THEN
    RETURN NULL;
  END IF;
  PERFORM ctx._set('device', NULL, rid, 1::smallint, NULL, NULL, false, false);
  RETURN rid;
END $$;

CREATE FUNCTION ctx.begin_task(p_task text) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  PERFORM set_config('app.ctx', '', true);
  IF p_task IS NULL THEN
    RETURN false;
  END IF;
  IF NOT EXISTS (
    SELECT 1
      FROM ops.task_grant g
      JOIN ops.process_role pr ON pr.process = g.process
     WHERE g.task = p_task
       AND pr.role = session_user
  ) THEN
    RETURN false;
  END IF;
  PERFORM ctx._set('task', NULL, NULL, 1::smallint, NULL, p_task, false, false);
  RETURN true;
END $$;

CREATE FUNCTION ctx.begin_user(p_token_hash bytea)
RETURNS TABLE (
  session_id text,
  user_id text,
  username text,
  source text,
  role_id text,
  role_admin_class boolean,
  kind text,
  client_type text,
  auth_method text,
  amr text[],
  aal smallint,
  phishing_resistant boolean,
  auth_time timestamptz,
  expires_at timestamptz,
  abs_expires_at timestamptz,
  has_second_factor boolean,
  sealed boolean,
  restrictions text[],
  policy_version bigint
)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
  s auth.session%ROWTYPE;
  u identity.app_user%ROWTYPE;
  r policy.role%ROWTYPE;
  d policy.document%ROWTYPE;
  z auth.session_seal%ROWTYPE;
  t timestamptz := statement_timestamp();
  two boolean;
  is_sealed boolean := false;
  pw_at timestamptz;
  res text[] := '{}';
BEGIN
  PERFORM set_config('app.ctx', '', true);
  IF p_token_hash IS NULL OR octet_length(p_token_hash) <> 32 THEN
    RETURN;
  END IF;

  SELECT * INTO s FROM auth.session x WHERE x.token_hash = sha256(p_token_hash);
  IF NOT FOUND
     OR t >= s.expires_at
     OR t >= s.abs_expires_at
     OR (s.kind = 'browser' AND t >= s.last_seen_at + make_interval(secs => s.idle_s)) THEN
    RETURN;
  END IF;

  SELECT * INTO u FROM identity.app_user x WHERE x.id = s.user_id AND x.active;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  IF EXISTS (
    SELECT 1
      FROM auth.session_revocation v
     WHERE v.subject IN (s.user_id, '*')
       AND v.at >= s.created_at
  ) THEN
    RETURN;
  END IF;

  SELECT * INTO r FROM policy.role WHERE id = u.role_id;
  SELECT * INTO d FROM policy.document ORDER BY version DESC LIMIT 1;

  IF d.admins_local_only AND r.admin_class AND u.source <> 'local' THEN
    RETURN;
  END IF;

  two := u.source = 'local' AND EXISTS (
    SELECT 1
      FROM identity.credential c
      JOIN identity.credential_type ct ON ct.id = c.type
     WHERE c.user_id = u.id
       AND c.state = 'active'
       AND 'second' = ANY (ct.roles)
  );
  IF two AND s.aal < 2 THEN
    RETURN;
  END IF;

  IF u.source = 'local' THEN
    SELECT c.changed_at INTO pw_at
      FROM identity.credential c
     WHERE c.user_id = u.id
       AND c.type = 'password'
       AND c.state = 'active';
    IF u.must_change_password
       OR (coalesce(d.password_max_age_days, 0) > 0
           AND pw_at IS NOT NULL
           AND t >= pw_at + make_interval(days => d.password_max_age_days)) THEN
      res := array_append(res, 'change_password'::text);
    END IF;
    IF NOT two AND auth.second_factor_required(u.id) THEN
      res := array_append(res, 'enrol_factor'::text);
    END IF;
    IF NOT s.phishing_resistant
       AND (
         'require_phishing_resistant_all_local' = ANY (d.toggles_on)
         OR (r.admin_class AND 'require_phishing_resistant_admins' = ANY (d.toggles_on))
       ) THEN
      res := array_append(res, 'enrol_phr'::text);
    END IF;
  END IF;

  SELECT * INTO z
    FROM auth.session_seal y
   WHERE y.session_id = s.id
     AND y.token_hash = s.token_hash;
  IF FOUND
     AND s.kind = 'browser'
     AND z.user_id = u.id
     AND z.aal >= 2
     AND t < z.expires_at
     AND t < z.last_used_at + make_interval(secs => z.idle_s) THEN
    IF z.factor_count = 1 THEN
      IF (
        SELECT count(*)
          FROM auth.seal_credential sc
          JOIN identity.credential c ON c.id = sc.credential_id
          JOIN identity.credential_type ct ON ct.id = c.type
         WHERE sc.session_id = s.id
           AND c.user_id = u.id
           AND c.state = 'active'
           AND 'first' = ANY (ct.roles)
           AND 'second' = ANY (ct.roles)
           AND ct.phishing_resistant
      ) = 1 THEN
        is_sealed := true;
      END IF;
    ELSIF z.factor_count >= 2 THEN
      IF (
        SELECT count(*)
          FROM auth.seal_credential sc
          JOIN identity.credential c ON c.id = sc.credential_id
         WHERE sc.session_id = s.id
           AND c.user_id = u.id
           AND c.state = 'active'
      ) = z.factor_count THEN
        is_sealed := true;
      END IF;
    END IF;
  END IF;

  PERFORM ctx._set('user', u.id, u.role_id, s.aal, s.id, NULL, false, cardinality(res) > 0);
  RETURN QUERY SELECT
    s.id, u.id, u.username, u.source, u.role_id, r.admin_class,
    s.kind, s.client_type, s.auth_method, s.amr, s.aal, s.phishing_resistant,
    s.auth_time, s.expires_at, s.abs_expires_at,
    two, is_sealed, res, d.version;
END $$;

-- ---------------------------------------------------------------- function grants (under SET ROLE sw_ctx)
-- ctx._mac, ctx._set, ctx._get and the ctx._*_p helpers receive NO grants to any role.

REVOKE ALL ON FUNCTION
  ctx._mac(bytea),
  ctx._set(text, text, text, smallint, text, text, boolean, boolean),
  ctx._get(),
  ctx._has_p(text[], text, smallint),
  ctx._floor_ok_p(text[], text, boolean),
  ctx._own_account_p(text[]),
  ctx._is_admin_p(text[]),
  ctx._at_least_p(text[], text, text),
  ctx._visible_users_p(text[], text),
  ctx._may_manage_p(text[], text, text)
  FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
  ctx.public_policy()
  TO sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w;

GRANT EXECUTE ON FUNCTION
  ctx.kind(),
  ctx.user_id(),
  ctx.role_id(),
  ctx.aal(),
  ctx.session_id(),
  ctx.task(),
  ctx.restricted(),
  ctx.has(text, smallint),
  ctx.is_admin(),
  ctx.at_least(text, text),
  ctx.visible_users(text),
  ctx.is_builtin_admin(),
  ctx.is_root_task()
  TO sw_views, sw_api, sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w;

-- only the writers that decide per target account call it; views and policies use ctx.visible_users
GRANT EXECUTE ON FUNCTION
  ctx.may_manage(text, text)
  TO sw_api, sw_helper_r, sw_helper_w;

GRANT EXECUTE ON FUNCTION
  ctx.may_disable_service_account(text),
  ctx.own_account()
  TO sw_api;

GRANT EXECUTE ON FUNCTION
  ctx.role_is_subset(text, text)
  TO sw_ctx, sw_helper_r, sw_helper_w;

GRANT EXECUTE ON FUNCTION
  auth.second_factor_required(text)
  TO sw_ctx, sw_api, sw_helper_r, sw_helper_w;

GRANT EXECUTE ON FUNCTION
  ctx.begin_user(bytea)
  TO sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w;

GRANT EXECUTE ON FUNCTION
  ctx.begin_service_account(bytea, inet),
  ctx.begin_setup_code(bytea, text),
  ctx.begin_device(text)
  TO sw_service_r, sw_service_w;

GRANT EXECUTE ON FUNCTION
  ctx.begin_task(text)
  TO sw_service_r, sw_service_w, sw_helper_r, sw_helper_w;

RESET ROLE;
REVOKE CREATE ON SCHEMA ctx, auth FROM sw_ctx;
