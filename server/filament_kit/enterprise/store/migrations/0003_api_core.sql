-- 0003_api_core.sql
-- kind: expand
-- release: 0.6.12

-- =========================================================================
-- sw_mint: single session minting entry point
-- =========================================================================

GRANT USAGE ON SCHEMA auth, identity, ops, policy TO sw_mint;
GRANT CREATE ON SCHEMA auth TO sw_mint;
SET ROLE sw_mint;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE FUNCTION auth.session_mint(
  p_user_id text,
  p_token_hash bytea,
  p_kind text,
  p_client_type text,
  p_auth_method text,
  p_amr text[],
  p_aal smallint,
  p_phishing_resistant boolean,
  p_auth_time timestamptz,
  p_idp_acr text,
  p_client_ip inet,
  p_user_agent text,
  p_saml_name_id text,
  p_saml_session_index text,
  p_oidc_sid text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_user identity.app_user%ROWTYPE;
  v_role policy.role%ROWTYPE;
  v_pol policy.document%ROWTYPE;
  v_helper boolean := EXISTS (
    SELECT 1 FROM ops.process_role pr
     WHERE pr.process = 'helper_w' AND pr.role = session_user
  );
  v_now timestamptz := statement_timestamp();
  v_idle integer := 0;
  v_slide integer := 0;
  v_abs_s integer;
  v_exp timestamptz;
  v_sid text;
  v_tries integer := 0;
  v_cname text;
BEGIN
  IF p_user_id IS NULL OR p_token_hash IS NULL OR octet_length(p_token_hash) <> 32
     OR p_kind NOT IN ('browser', 'client')
     OR p_amr IS NULL OR cardinality(p_amr) NOT BETWEEN 1 AND 8
     OR p_aal IS NULL OR p_aal NOT BETWEEN 1 AND 3
     OR p_phishing_resistant IS NULL
     OR p_auth_time IS NULL THEN
    RAISE EXCEPTION 'bad session mint arguments' USING ERRCODE = '22023';
  END IF;

  -- Serialise concurrent mints for one account so the per-user cap holds; transaction-scoped.
  PERFORM pg_advisory_xact_lock(hashtextextended('sw.session_mint:' || p_user_id, 0));

  SELECT d.* INTO v_pol FROM policy.document d ORDER BY d.version DESC LIMIT 1;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no policy document' USING ERRCODE = '42501';
  END IF;

  SELECT u.* INTO v_user FROM identity.app_user u WHERE u.id = p_user_id AND u.active;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no such active account' USING ERRCODE = '42501';
  END IF;

  SELECT r.* INTO v_role FROM policy.role r WHERE r.id = v_user.role_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no such role' USING ERRCODE = '42501';
  END IF;

  IF v_user.source = 'local' THEN
    IF NOT v_helper OR p_auth_method <> 'local' THEN
      RAISE EXCEPTION 'local sessions are minted by the helper' USING ERRCODE = '42501';
    END IF;
  ELSE
    IF v_helper OR p_auth_method NOT IN ('ldap', 'saml', 'oidc') THEN
      RAISE EXCEPTION 'federated sessions come from the service' USING ERRCODE = '42501';
    END IF;
    IF v_role.admin_class AND v_pol.admins_local_only THEN
      RAISE EXCEPTION 'administrators must be local accounts' USING ERRCODE = '42501';
    END IF;
  END IF;

  IF p_kind = 'browser' THEN
    v_idle := v_pol.browser_idle_s;
    v_abs_s := v_pol.browser_abs_s;
    v_exp := v_now + make_interval(secs => v_abs_s);
  ELSIF v_user.source = 'local' THEN
    v_slide := v_pol.client_sliding_s;
    v_abs_s := v_pol.client_abs_s;
    v_exp := v_now + make_interval(secs => v_slide);
  ELSE
    v_slide := v_pol.sso_client_sliding_s;
    v_abs_s := v_pol.sso_client_abs_s;
    v_exp := v_now + make_interval(secs => v_slide);
  END IF;

  DELETE FROM auth.session s
   WHERE s.id IN (
     SELECT x.id
       FROM auth.session x
      WHERE x.user_id = v_user.id
      ORDER BY x.created_at DESC, x.id DESC
     OFFSET v_pol.max_sessions_per_user - 1
   );

  LOOP
    v_tries := v_tries + 1;
    BEGIN
      -- token_hash holds sha256 of the presented hash, which ctx.begin_user hashes again (0002_ctx_rls.sql)
      INSERT INTO auth.session (
        token_hash, user_id, kind, client_type, auth_method, amr, aal, phishing_resistant,
        auth_time, idp_acr, client_ip, user_agent, expires_at, abs_expires_at, idle_s, sliding_s,
        saml_name_id, saml_session_index, oidc_sid
      ) VALUES (
        sha256(p_token_hash), v_user.id, p_kind, left(coalesce(p_client_type, ''), 32), p_auth_method,
        p_amr, p_aal, p_phishing_resistant, p_auth_time, left(coalesce(p_idp_acr, ''), 256),
        p_client_ip, left(coalesce(p_user_agent, ''), 512),
        least(v_exp, v_now + make_interval(secs => v_abs_s)),
        v_now + make_interval(secs => v_abs_s),
        v_idle, v_slide,
        coalesce(p_saml_name_id, ''), coalesce(p_saml_session_index, ''), coalesce(p_oidc_sid, '')
      )
      RETURNING id INTO v_sid;
      RETURN v_sid;
    EXCEPTION WHEN unique_violation THEN
      GET STACKED DIAGNOSTICS v_cname = CONSTRAINT_NAME;
      IF v_cname IN ('session_pkey', 'session_id_pk') AND v_tries < 5 THEN
        CONTINUE;
      END IF;
      RAISE EXCEPTION 'session conflict' USING ERRCODE = '23505';
    END;
  END LOOP;
END
$$;

GRANT EXECUTE ON FUNCTION auth.session_mint(
  text, bytea, text, text, text, text[], smallint, boolean, timestamptz,
  text, inet, text, text, text, text
) TO sw_helper_w, sw_api;

RESET ROLE;
REVOKE CREATE ON SCHEMA auth FROM sw_mint;

-- =========================================================================
-- sw_api: federated role mapping and core service write API
-- =========================================================================

GRANT USAGE ON SCHEMA api, auth, ctx, federation, identity, ops, policy TO sw_api;
GRANT CREATE ON SCHEMA api, policy TO sw_api;
SET ROLE sw_api;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

-- -------------------------------------------------------------------------
-- policy.role_for_groups
-- -------------------------------------------------------------------------

CREATE FUNCTION policy.role_for_groups(p_source text, p_groups text[])
RETURNS text
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
  WITH d AS (
    SELECT version FROM policy.document ORDER BY version DESC LIMIT 1
  ),
  g AS (
    SELECT x AS grp, lower(x) AS lgrp, o
      FROM unnest(coalesce(p_groups, '{}')) WITH ORDINALITY AS t(x, o)
  )
  SELECT coalesce(
    (
      SELECT r.role_id
        FROM policy.group_rule r, d
       WHERE r.version = d.version
         AND r.source = p_source
         AND r.kind = 'rule'
         AND (r.group_exact IN (SELECT grp FROM g) OR r.group_lower IN (SELECT lgrp FROM g))
       ORDER BY r.ord
       LIMIT 1
    ),
    (
      SELECT r.role_id
        FROM g, policy.group_rule r, d
       WHERE r.version = d.version
         AND r.source = p_source
         AND r.kind = 'map'
         AND (r.group_exact = g.grp OR r.group_lower = g.lgrp)
       ORDER BY g.o, (r.group_exact = g.grp) DESC, r.ord DESC
       LIMIT 1
    ),
    (
      SELECT s.default_role
        FROM policy.source_setting s, d
       WHERE s.version = d.version
         AND s.source = p_source
    )
  )
$$;

-- -------------------------------------------------------------------------
-- Sessions & PKCE
-- -------------------------------------------------------------------------

-- -------------------------------------------------------------------------
-- policy.federated_aal: the assurance a federated sign-in carries. A SAML or OIDC sign-in is 2 only on an asserted
-- multi-factor sign-in: the amr (RFC 8176) holds mfa; or it holds methods from at least two distinct factor classes
-- (knowledge pwd, pin, kba; possession otp, hwk, swk, sms, tel, sc; inherence fpt, face, iris, retina, vbm); or the
-- acr / AuthnContextClassRef is one the current policy names in sso_mfa_contexts. Otherwise 1; a directory password
-- (ldap), or any other method, is always 1.
-- -------------------------------------------------------------------------

CREATE FUNCTION policy.federated_aal(p_auth_method text, p_amr text[], p_idp_acr text)
RETURNS smallint
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
  SELECT CASE
    WHEN p_auth_method IS NULL OR p_auth_method NOT IN ('saml', 'oidc') THEN 1::smallint
    WHEN 'mfa' = ANY (coalesce(p_amr, ARRAY[]::text[])) THEN 2::smallint
    WHEN (SELECT count(*)
            FROM (VALUES (ARRAY['pwd', 'pin', 'kba']::text[]),
                         (ARRAY['otp', 'hwk', 'swk', 'sms', 'tel', 'sc']::text[]),
                         (ARRAY['fpt', 'face', 'iris', 'retina', 'vbm']::text[])) AS factor_class (methods)
           WHERE factor_class.methods && coalesce(p_amr, ARRAY[]::text[])) >= 2 THEN 2::smallint
    WHEN coalesce(p_idp_acr, '') <> ''
         AND p_idp_acr = ANY (coalesce(
           (SELECT d.sso_mfa_contexts FROM policy.document d ORDER BY d.version DESC LIMIT 1),
           ARRAY[]::text[])) THEN 2::smallint
    ELSE 1::smallint
  END
$$;

CREATE FUNCTION api.session_from_federated(
  p_token_hash bytea,
  p_user_id text,
  p_kind text,
  p_client_type text,
  p_auth_method text,
  p_amr text[],
  p_idp_acr text,
  p_auth_time timestamptz,
  p_ip inet,
  p_ua text,
  p_saml_name_id text,
  p_saml_session_index text,
  p_oidc_sid text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_src text;
  v_now timestamptz := statement_timestamp();
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  SELECT u.source INTO v_src FROM identity.app_user u WHERE u.id = p_user_id;
  IF v_src IS NULL OR v_src = 'local'
     OR p_auth_method NOT IN ('ldap', 'saml', 'oidc')
     OR (v_src <> 'scim' AND v_src <> p_auth_method) THEN
    RAISE EXCEPTION 'not a federated sign-in for this account' USING ERRCODE = '42501';
  END IF;

  IF p_amr IS NULL OR cardinality(p_amr) NOT BETWEEN 1 AND 8 THEN
    RAISE EXCEPTION 'bad amr' USING ERRCODE = '22023';
  END IF;

  RETURN auth.session_mint(
    p_user_id,
    p_token_hash,
    p_kind,
    p_client_type,
    p_auth_method,
    p_amr,
    policy.federated_aal(p_auth_method, p_amr, p_idp_acr),
    false,
    least(v_now, greatest(coalesce(p_auth_time, v_now), v_now - interval '24 hours')),
    left(coalesce(p_idp_acr, ''), 256),
    p_ip,
    p_ua,
    p_saml_name_id,
    p_saml_session_index,
    p_oidc_sid
  );
END
$$;

CREATE FUNCTION api.pkce_put_federated(
  p_code_hash bytea,
  p_user_id text,
  p_client_type text,
  p_code_challenge text,
  p_redirect_uri text,
  p_auth_method text,
  p_amr text[],
  p_idp_acr text,
  p_auth_time timestamptz,
  p_saml_name_id text,
  p_saml_session_index text,
  p_oidc_sid text,
  p_ttl_s integer
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_src text;
  v_active boolean;
  v_now timestamptz := statement_timestamp();
  v_auth_time timestamptz;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_code_hash IS NULL OR octet_length(p_code_hash) <> 32
     OR p_code_challenge IS NULL OR p_code_challenge !~ '^[A-Za-z0-9_-]{43}$'
     OR p_redirect_uri IS NULL OR length(p_redirect_uri) NOT BETWEEN 1 AND 2048
     OR p_amr IS NULL OR cardinality(p_amr) NOT BETWEEN 1 AND 8
     OR p_ttl_s IS NULL OR p_ttl_s NOT BETWEEN 1 AND 120 THEN
    RAISE EXCEPTION 'bad pkce arguments' USING ERRCODE = '22023';
  END IF;

  SELECT u.source, u.active INTO v_src, v_active FROM identity.app_user u WHERE u.id = p_user_id;
  IF NOT FOUND OR NOT v_active OR v_src = 'local'
     OR p_auth_method NOT IN ('ldap', 'saml', 'oidc')
     OR (v_src <> 'scim' AND v_src <> p_auth_method) THEN
    RAISE EXCEPTION 'not a federated account for pkce' USING ERRCODE = '42501';
  END IF;

  v_auth_time := least(v_now, greatest(coalesce(p_auth_time, v_now), v_now - interval '24 hours'));

  DELETE FROM auth.pkce_code pc
   WHERE pc.code_hash IN (
     SELECT x.code_hash FROM auth.pkce_code x WHERE x.expires_at <= v_now LIMIT 1000
   );

  INSERT INTO auth.pkce_code (
    code_hash, user_id, client_type, code_challenge, redirect_uri,
    auth_method, amr, aal, phishing_resistant, auth_time, idp_acr,
    saml_name_id, saml_session_index, oidc_sid, expires_at
  ) VALUES (
    sha256(p_code_hash), p_user_id, coalesce(p_client_type, ''), p_code_challenge, p_redirect_uri,
    p_auth_method, p_amr, policy.federated_aal(p_auth_method, p_amr, p_idp_acr), false, v_auth_time, left(coalesce(p_idp_acr, ''), 256),
    coalesce(p_saml_name_id, ''), coalesce(p_saml_session_index, ''), coalesce(p_oidc_sid, ''),
    v_now + make_interval(secs => p_ttl_s)
  );
END
$$;

CREATE FUNCTION api.pkce_exchange(
  p_code_hash bytea,
  p_verifier_s256 text,
  p_redirect_uri text,
  p_token_hash bytea,
  p_ip inet,
  p_ua text
) RETURNS TABLE (
  status text,
  session_id text,
  user_id text,
  auth_method text,
  amr text[],
  aal smallint,
  phishing_resistant boolean,
  auth_time timestamptz,
  client_type text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_row auth.pkce_code%ROWTYPE;
  v_now timestamptz := statement_timestamp();
  v_auth_time timestamptz;
  v_sid text;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_code_hash IS NULL OR octet_length(p_code_hash) <> 32
     OR p_token_hash IS NULL OR octet_length(p_token_hash) <> 32 THEN
    RETURN QUERY SELECT 'invalid'::text, NULL::text, NULL::text, NULL::text,
                        NULL::text[], NULL::smallint, NULL::boolean, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;

  -- Check helper-minted rows first WITHOUT deleting them.
  SELECT pc.* INTO v_row FROM auth.pkce_code pc WHERE pc.code_hash = sha256(p_code_hash);
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'invalid'::text, NULL::text, NULL::text, NULL::text,
                        NULL::text[], NULL::smallint, NULL::boolean, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;

  IF EXISTS (
    SELECT 1 FROM ops.process_role pr
     WHERE pr.process = 'helper_w' AND pr.role = v_row.minted_by
  ) THEN
    RETURN QUERY SELECT 'helper_required'::text, NULL::text, NULL::text, NULL::text,
                        NULL::text[], NULL::smallint, NULL::boolean, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;

  DELETE FROM auth.pkce_code pc WHERE pc.code_hash = sha256(p_code_hash) RETURNING pc.* INTO v_row;
  IF NOT FOUND THEN
    RETURN QUERY SELECT 'invalid'::text, NULL::text, NULL::text, NULL::text,
                        NULL::text[], NULL::smallint, NULL::boolean, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;

  -- A revocation of the account's sessions (an administrator's, a password change's, '*') after the code was issued
  -- ends the code too, as the helper's exchange does for local codes. A code lives at most 120 s
  -- (pkce_put_federated), so it was issued no earlier than expires_at - 120 s. The exchange names the redirect the
  -- code was minted for (every code carries one); a missing one is a wrong one, and the code is spent either way.
  IF v_row.expires_at <= v_now
     OR EXISTS (
       SELECT 1 FROM auth.session_revocation v
        WHERE v.subject IN (v_row.user_id, '*')
          AND v.at >= v_row.expires_at - interval '120 seconds'
     )
     OR p_verifier_s256 IS NULL
     OR sha256(convert_to(v_row.code_challenge, 'UTF8')) <> sha256(convert_to(p_verifier_s256, 'UTF8'))
     OR p_redirect_uri IS NULL OR v_row.redirect_uri IS DISTINCT FROM p_redirect_uri THEN
    RETURN QUERY SELECT 'invalid'::text, NULL::text, NULL::text, NULL::text,
                        NULL::text[], NULL::smallint, NULL::boolean, NULL::timestamptz, NULL::text;
    RETURN;
  END IF;

  v_auth_time := least(v_now, greatest(coalesce(v_row.auth_time, v_now), v_now - interval '24 hours'));

  v_sid := auth.session_mint(
    v_row.user_id,
    p_token_hash,
    'client',
    v_row.client_type,
    v_row.auth_method,
    v_row.amr,
    v_row.aal,
    false,
    v_auth_time,
    v_row.idp_acr,
    p_ip,
    p_ua,
    v_row.saml_name_id,
    v_row.saml_session_index,
    v_row.oidc_sid
  );

  RETURN QUERY SELECT 'ok'::text, v_sid, v_row.user_id, v_row.auth_method,
                      v_row.amr, v_row.aal, false, v_auth_time, v_row.client_type;
END
$$;

CREATE FUNCTION api.session_touch(p_session_id text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_uid text := (SELECT ctx.user_id());
  v_rows integer;
BEGIN
  IF (SELECT ctx.kind()) IS DISTINCT FROM 'user' OR v_uid IS NULL THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  UPDATE auth.session s
     SET last_seen_at = v_now,
         expires_at = CASE
           WHEN s.kind = 'client' THEN least(s.abs_expires_at, v_now + make_interval(secs => s.sliding_s))
           ELSE s.expires_at
         END
   WHERE s.id = p_session_id
     AND s.id = (SELECT ctx.session_id())
     AND s.user_id = v_uid
     AND s.last_seen_at <= v_now - interval '60 seconds'
     AND v_now < s.expires_at
     AND v_now < s.abs_expires_at
     AND (s.kind <> 'browser' OR v_now < s.last_seen_at + make_interval(secs => s.idle_s));

  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows > 0;
END
$$;

CREATE FUNCTION api.session_revoke(p_session_id text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
BEGIN
  -- coalesce: with no task, ctx.task() = 'maintenance' is NULL, and NOT (false OR NULL) would skip the refusal
  IF NOT coalesce(
    (SELECT ctx.kind()) = 'user'
    OR (SELECT ctx.is_admin())
    OR (SELECT ctx.at_least('manager', 'enterprise.users'))
    OR (SELECT ctx.task()) = 'maintenance',
    false
  ) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  -- one session: the built-in administrator or maintenance any; otherwise the account's own, or one of an account
  -- the caller may manage (ctx.may_manage: enterprise.users RW and the subset rule), never on reading rights alone
  IF coalesce((SELECT ctx.is_builtin_admin()) OR (SELECT ctx.task()) = 'maintenance', false) THEN
    DELETE FROM auth.session s WHERE s.id = p_session_id;
  ELSE
    DELETE FROM auth.session s
     WHERE s.id = p_session_id
       AND (s.user_id = (SELECT ctx.user_id())
            OR ctx.may_manage(s.user_id, 'enterprise.users'));
  END IF;

  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows > 0;
END
$$;

CREATE FUNCTION api.session_revoke_user(p_user_id text, p_except_id text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
BEGIN
  -- per target account: the account itself, or a caller that may manage it (ctx.may_manage)
  IF NOT coalesce(
    (SELECT ctx.task()) = 'maintenance'
    OR (SELECT ctx.may_manage(p_user_id, 'enterprise.users'))
    OR ((SELECT ctx.kind()) = 'user' AND (SELECT ctx.user_id()) = p_user_id),
    false
  ) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF coalesce((SELECT ctx.task()) = 'maintenance' OR (SELECT ctx.may_manage(p_user_id, 'enterprise.users')), false) THEN
    DELETE FROM auth.session s
     WHERE s.user_id = p_user_id
       AND (p_except_id IS NULL OR s.id <> p_except_id);
  ELSE
    DELETE FROM auth.session s
     WHERE s.user_id = p_user_id
       AND s.user_id = (SELECT ctx.user_id())
       AND (p_except_id IS NULL OR s.id <> p_except_id);
  END IF;

  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$$;

CREATE FUNCTION api.session_revoke_by_sid(
  p_source text,
  p_name_id_or_sid text,
  p_session_index text
) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_iss text;
  v_rows integer;
BEGIN
  IF NOT coalesce((SELECT ctx.task()) IN ('signin', 'maintenance'), false) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_source NOT IN ('saml', 'oidc') OR p_name_id_or_sid IS NULL OR p_name_id_or_sid = '' THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  IF p_source = 'saml' THEN
    IF p_session_index IS NOT NULL AND p_session_index <> '' THEN
      DELETE FROM auth.session s
       WHERE s.auth_method = 'saml'
         AND s.saml_name_id = p_name_id_or_sid
         AND s.saml_session_index = p_session_index;
    ELSE
      DELETE FROM auth.session s
       WHERE s.auth_method = 'saml'
         AND s.saml_name_id = p_name_id_or_sid;
    END IF;
  ELSE
    -- An OIDC sid is only unique per provider: end only sessions of accounts at the current policy's OIDC issuer.
    SELECT rtrim(ss.issuer, '/') INTO v_iss
      FROM policy.source_setting ss
     WHERE ss.source = 'oidc'
       AND ss.version = (SELECT max(d.version) FROM policy.document d);
    IF v_iss IS NULL OR v_iss = '' THEN
      RETURN 0;
    END IF;
    DELETE FROM auth.session s
     WHERE s.auth_method = 'oidc'
       AND s.oidc_sid = p_name_id_or_sid
       AND s.user_id IN (
         SELECT u.id
           FROM identity.app_user u
          WHERE u.source = 'oidc'
            AND u.issuer IN (v_iss, v_iss || '/')
       );
  END IF;

  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$$;

-- OIDC back-channel logout: the kit verified the logout token with its pinned JWKS; this ends the sessions the token
-- names, only ever of source = 'oidc' accounts of the current policy's OIDC issuer (Back-Channel Logout 1.0 section 2.4).
-- sub alone: every session of that account. sid alone: the oidc sessions with that sid. Both: that account's sessions
-- with that sid, plus its sessions stored without a sid (they cannot be told apart, so they end too).
CREATE FUNCTION api.session_revoke_by_subject(p_issuer text, p_subject text, p_sid text DEFAULT '')
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_iss text;
  v_sub text := coalesce(p_subject, '');
  v_sid text := coalesce(p_sid, '');
  v_rows integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_issuer IS NULL OR p_issuer = '' OR (v_sub = '' AND v_sid = '') THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  SELECT rtrim(ss.issuer, '/') INTO v_iss
    FROM policy.source_setting ss
   WHERE ss.source = 'oidc'
     AND ss.version = (SELECT max(d.version) FROM policy.document d);
  IF v_iss IS NULL OR v_iss = '' OR rtrim(p_issuer, '/') <> v_iss THEN
    RETURN 0;
  END IF;

  IF v_sub = '' THEN
    DELETE FROM auth.session s
     WHERE s.auth_method = 'oidc'
       AND s.oidc_sid = v_sid
       AND s.user_id IN (
         SELECT u.id
           FROM identity.app_user u
          WHERE u.source = 'oidc'
            AND u.issuer IN (v_iss, v_iss || '/')
       );
    GET DIAGNOSTICS v_rows = ROW_COUNT;
    -- the hand-off codes that sign-in issued end with it: a code outlives no logout
    DELETE FROM auth.pkce_code pc
     WHERE pc.auth_method = 'oidc'
       AND pc.oidc_sid = v_sid
       AND pc.user_id IN (
         SELECT u.id
           FROM identity.app_user u
          WHERE u.source = 'oidc'
            AND u.issuer IN (v_iss, v_iss || '/')
       );
  ELSE
    DELETE FROM auth.session s
     WHERE s.user_id IN (
       SELECT u.id
         FROM identity.app_user u
        WHERE u.source = 'oidc'
          AND u.issuer IN (v_iss, v_iss || '/')
          AND u.subject = v_sub
     )
       AND (v_sid = '' OR s.oidc_sid IN (v_sid, ''));
    GET DIAGNOSTICS v_rows = ROW_COUNT;
    DELETE FROM auth.pkce_code pc
     WHERE pc.user_id IN (
       SELECT u.id
         FROM identity.app_user u
        WHERE u.source = 'oidc'
          AND u.issuer IN (v_iss, v_iss || '/')
          AND u.subject = v_sub
     )
       AND (v_sid = '' OR pc.oidc_sid IN (v_sid, ''));
  END IF;

  RETURN v_rows;
END
$$;

CREATE FUNCTION api.revocation_note(p_subject text)
RETURNS timestamptz
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_at timestamptz;
  v_is_admin_or_root boolean := coalesce((SELECT ctx.is_builtin_admin()) OR (SELECT ctx.is_root_task()), false);
BEGIN
  IF p_subject IS NULL OR (p_subject <> '*' AND p_subject !~ '^usr_[0-9a-z]{1,32}$') THEN
    RAISE EXCEPTION 'bad revocation subject' USING ERRCODE = '22023';
  END IF;

  -- all sessions ('*') stay the built-in administrator's (or the helper's maintenance, ctx.is_root_task); one account
  -- follows ctx.may_manage, or any maintenance task; a signed-in caller's own account is always allowed (it records
  -- the caller's own revoke-all)
  IF NOT v_is_admin_or_root
     AND NOT coalesce((SELECT ctx.kind()) = 'user' AND p_subject = (SELECT ctx.user_id()), false)
     AND (p_subject = '*'
          OR NOT coalesce((SELECT ctx.task()) = 'maintenance'
                          OR (SELECT ctx.may_manage(p_subject, 'enterprise.users')), false)) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  INSERT INTO auth.session_revocation (subject, at)
  VALUES (p_subject, v_now)
  ON CONFLICT (subject) DO UPDATE
     SET at = greatest(auth.session_revocation.at, EXCLUDED.at)
  RETURNING at INTO v_at;

  RETURN v_at;
END
$$;

CREATE FUNCTION api.revoked_at(p_subject text)
RETURNS timestamptz
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_at timestamptz;
BEGIN
  IF (SELECT ctx.kind()) IS NULL THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_subject IS NULL OR (p_subject <> '*' AND p_subject !~ '^usr_[0-9a-z]{1,32}$') THEN
    RAISE EXCEPTION 'bad revocation subject' USING ERRCODE = '22023';
  END IF;

  SELECT max(r.at) INTO v_at
    FROM auth.session_revocation r
   WHERE r.subject IN (p_subject, '*');

  RETURN v_at;
END
$$;

-- -------------------------------------------------------------------------
-- Pending sign-ins
-- -------------------------------------------------------------------------

CREATE FUNCTION api.pending_put(
  p_ref_hash bytea,
  p_user_id text,
  p_client_kind text,
  p_client_type text,
  p_client_ip inet,
  p_network text,
  p_pkce_challenge text,
  p_redirect_uri text,
  p_first_method text,
  p_amr text[],
  p_phishing_resistant boolean,
  p_satisfied text[],
  p_ttl_s integer,
  p_reauth_min_aal smallint
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_net text := coalesce(p_network, '');
  v_cnt integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_ref_hash IS NULL OR octet_length(p_ref_hash) <> 32
     OR p_client_kind NOT IN ('browser', 'client')
     OR p_ttl_s IS NULL OR p_ttl_s NOT BETWEEN 1 AND 600
     OR length(coalesce(p_redirect_uri, '')) > 2048
     OR (p_first_method IS NOT NULL AND p_first_method NOT IN ('local', 'ldap', 'saml', 'oidc'))
     OR (p_reauth_min_aal IS NOT NULL AND p_reauth_min_aal NOT BETWEEN 1 AND 2) THEN
    RAISE EXCEPTION 'bad pending arguments' USING ERRCODE = '22023';
  END IF;

  IF v_net <> '' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sw.pending_net:' || v_net, 0));
  END IF;
  IF p_client_ip IS NOT NULL THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sw.pending_cli:' || host(p_client_ip), 0));
  END IF;

  DELETE FROM auth.signin_pending sp
   WHERE sp.ref_hash IN (
     SELECT x.ref_hash FROM auth.signin_pending x WHERE x.expires_at <= v_now LIMIT 1000
   );

  IF p_client_ip IS NOT NULL THEN
    SELECT count(*)::integer INTO v_cnt
      FROM auth.signin_pending sp
     WHERE sp.client_ip = p_client_ip AND sp.expires_at > v_now;
    IF v_cnt >= 20 THEN
      RAISE EXCEPTION 'too many pending sign-ins for client' USING ERRCODE = '23514';
    END IF;
  END IF;

  IF v_net <> '' THEN
    SELECT count(*)::integer INTO v_cnt
      FROM auth.signin_pending sp
     WHERE sp.network = v_net AND sp.expires_at > v_now;
    IF v_cnt >= 100 THEN
      RAISE EXCEPTION 'too many pending sign-ins for network' USING ERRCODE = '23514';
    END IF;
  END IF;

  INSERT INTO auth.signin_pending (
    ref_hash, user_id, client_kind, client_type, client_ip, network,
    pkce_challenge, redirect_uri, first_method, amr, phishing_resistant,
    satisfied, reauth, reauth_min_aal, reauth_requested_at, created_at, expires_at
  ) VALUES (
    p_ref_hash, p_user_id, p_client_kind, coalesce(p_client_type, ''), p_client_ip, v_net,
    coalesce(p_pkce_challenge, ''), coalesce(p_redirect_uri, ''), p_first_method,
    coalesce(p_amr, '{}'), coalesce(p_phishing_resistant, false),
    coalesce(p_satisfied, '{}'),
    -- a reauthentication's required aal and request time live on its row, so a restart never turns its answer
    -- into an ordinary sign-in
    p_reauth_min_aal IS NOT NULL, p_reauth_min_aal,
    CASE WHEN p_reauth_min_aal IS NOT NULL THEN v_now END,
    v_now, v_now + make_interval(secs => p_ttl_s)
  );
END
$$;

CREATE FUNCTION api.pending_get(p_ref_hash bytea)
RETURNS TABLE (
  user_id text,
  client_kind text,
  client_type text,
  client_ip inet,
  network text,
  pkce_challenge text,
  redirect_uri text,
  first_method text,
  amr text[],
  phishing_resistant boolean,
  satisfied text[],
  fails smallint,
  reauth boolean,
  reauth_min_aal smallint,
  reauth_requested_at timestamptz,
  created_at timestamptz,
  expires_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_ref_hash IS NULL OR octet_length(p_ref_hash) <> 32 THEN
    RETURN;
  END IF;

  RETURN QUERY
    SELECT sp.user_id, sp.client_kind, sp.client_type, sp.client_ip, sp.network,
           sp.pkce_challenge, sp.redirect_uri, sp.first_method, sp.amr,
           sp.phishing_resistant, sp.satisfied, sp.fails, sp.reauth, sp.reauth_min_aal,
           sp.reauth_requested_at, sp.created_at, sp.expires_at
      FROM auth.signin_pending sp
     WHERE sp.ref_hash = p_ref_hash
       AND sp.expires_at > statement_timestamp();
END
$$;

CREATE FUNCTION api.pending_add_satisfied(
  p_ref_hash bytea,
  p_user_id text,
  p_provider text,
  p_first_method text,
  p_amr text[],
  p_phishing_resistant boolean
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_ref_hash IS NULL OR octet_length(p_ref_hash) <> 32
     OR p_provider IS NULL OR p_provider = ''
     OR (p_first_method IS NOT NULL AND p_first_method NOT IN ('local', 'ldap', 'saml', 'oidc')) THEN
    RAISE EXCEPTION 'bad pending arguments' USING ERRCODE = '22023';
  END IF;

  UPDATE auth.signin_pending sp
     SET user_id = coalesce(sp.user_id, p_user_id),
         first_method = coalesce(sp.first_method, p_first_method),
         satisfied = CASE
           WHEN p_provider = ANY (sp.satisfied) THEN sp.satisfied
           ELSE array_append(sp.satisfied, p_provider)
         END,
         amr = coalesce((
           SELECT array_agg(s.v ORDER BY s.ord)
             FROM (
               SELECT x.v, min(x.ord) AS ord
                 FROM unnest(sp.amr || coalesce(p_amr, '{}')) WITH ORDINALITY AS x(v, ord)
                GROUP BY x.v
             ) s
         ), '{}'),
         phishing_resistant = sp.phishing_resistant OR coalesce(p_phishing_resistant, false)
   WHERE sp.ref_hash = p_ref_hash
     AND sp.expires_at > statement_timestamp()
     AND (sp.user_id IS NULL OR p_user_id IS NULL OR sp.user_id = p_user_id);

  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows > 0;
END
$$;

CREATE FUNCTION api.pending_fail(p_ref_hash bytea)
RETURNS smallint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_fails smallint;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_ref_hash IS NULL OR octet_length(p_ref_hash) <> 32 THEN
    RETURN NULL;
  END IF;

  UPDATE auth.signin_pending sp
     SET fails = least(100, sp.fails + 1)::smallint
   WHERE sp.ref_hash = p_ref_hash
     AND sp.expires_at > statement_timestamp()
  RETURNING sp.fails INTO v_fails;

  RETURN v_fails;
END
$$;

CREATE FUNCTION api.pending_take(p_ref_hash bytea)
RETURNS TABLE (
  user_id text,
  client_kind text,
  client_type text,
  client_ip inet,
  network text,
  pkce_challenge text,
  redirect_uri text,
  first_method text,
  amr text[],
  phishing_resistant boolean,
  satisfied text[],
  fails smallint,
  reauth boolean,
  reauth_min_aal smallint,
  reauth_requested_at timestamptz,
  created_at timestamptz,
  expires_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_row auth.signin_pending%ROWTYPE;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_ref_hash IS NULL OR octet_length(p_ref_hash) <> 32 THEN
    RETURN;
  END IF;

  DELETE FROM auth.signin_pending sp WHERE sp.ref_hash = p_ref_hash RETURNING sp.* INTO v_row;
  IF FOUND AND v_row.expires_at > statement_timestamp() THEN
    RETURN QUERY SELECT v_row.user_id, v_row.client_kind, v_row.client_type, v_row.client_ip,
                        v_row.network, v_row.pkce_challenge, v_row.redirect_uri, v_row.first_method,
                        v_row.amr, v_row.phishing_resistant, v_row.satisfied, v_row.fails,
                        v_row.reauth, v_row.reauth_min_aal, v_row.reauth_requested_at,
                        v_row.created_at, v_row.expires_at;
  END IF;
END
$$;

-- -------------------------------------------------------------------------
-- Lockout counters and network markers
-- -------------------------------------------------------------------------

CREATE FUNCTION api.attempt_reserve(p_key text, p_window_s integer, p_max integer)
RETURNS TABLE (reservation uuid, recent integer)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_n integer;
  v_res uuid;
  v_inserted boolean;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_key IS NULL OR length(p_key) NOT BETWEEN 1 AND 300
     OR p_window_s IS NULL OR p_window_s NOT BETWEEN 1 AND 86400
     OR p_max IS NULL OR p_max NOT BETWEEN 1 AND 10000 THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  INSERT INTO auth.attempt_counter AS c (key, touched_at)
  VALUES (p_key, v_now)
  ON CONFLICT (key) DO UPDATE SET touched_at = v_now
  RETURNING (xmax::text = '0') INTO v_inserted;

  IF v_inserted AND EXISTS (SELECT 1 FROM auth.attempt_counter OFFSET 100000 LIMIT 1) THEN
    DELETE FROM auth.attempt_counter c
     WHERE c.key IN (
       SELECT x.key
         FROM auth.attempt_counter x
        WHERE x.key <> p_key
        ORDER BY x.touched_at ASC, x.key ASC
        LIMIT 100
     );
  END IF;

  DELETE FROM auth.attempt a
   WHERE a.key = p_key
     AND a.reservation IN (
       SELECT x.reservation
         FROM auth.attempt x
        WHERE x.key = p_key
        ORDER BY x.at DESC, x.reservation DESC
       OFFSET greatest(64, p_max)
     );

  SELECT count(*)::integer INTO v_n
    FROM auth.attempt a
   WHERE a.key = p_key
     AND a.at > v_now - make_interval(secs => p_window_s);

  IF v_n >= p_max THEN
    RETURN QUERY SELECT NULL::uuid, v_n;
    RETURN;
  END IF;

  INSERT INTO auth.attempt (key, at) VALUES (p_key, v_now) RETURNING attempt.reservation INTO v_res;
  RETURN QUERY SELECT v_res, v_n + 1;
END
$$;

CREATE FUNCTION api.attempt_count(p_key text, p_window_s integer)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_n integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_key IS NULL OR length(p_key) NOT BETWEEN 1 AND 300
     OR p_window_s IS NULL OR p_window_s NOT BETWEEN 1 AND 86400 THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  SELECT count(*)::integer INTO v_n
    FROM auth.attempt a
   WHERE a.key = p_key
     AND a.at >= statement_timestamp() - make_interval(secs => p_window_s);

  RETURN coalesce(v_n, 0);
END
$$;

CREATE FUNCTION api.attempt_refund(p_reservation uuid, p_clear boolean)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_key text;
  v_at timestamptz;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_reservation IS NULL THEN
    RETURN;
  END IF;

  -- the reservation itself always goes back; the key's other tries go only with a success of the key's account
  -- (api._signin_fresh: a session minted within 120 s, signed in at or after this reservation)
  DELETE FROM auth.attempt a WHERE a.reservation = p_reservation RETURNING a.key, a.at INTO v_key, v_at;
  IF coalesce(p_clear, false) AND v_key IS NOT NULL AND api._signin_fresh(v_key, v_at) THEN
    DELETE FROM auth.attempt_counter c WHERE c.key = v_key;
  END IF;
END
$$;

CREATE FUNCTION api.marker_set(p_key text, p_until timestamptz)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_key IS NULL OR length(p_key) NOT BETWEEN 1 AND 300 OR p_until IS NULL THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  -- no trust marker (`known:`, a known network, address or device) outlives the known-network lifetime
  -- (users.KNOWN_NETWORK_TTL_S, 30 days): trust a compromised service plants ends on its own once the service is clean
  -- again. A delay marker is no trust and keeps the deadline its caller set: capped on this clock, a deadline the
  -- caller's clock reads later would read as already passed, and the delay would let every try through
  INSERT INTO auth.network_marker (key, until)
  VALUES (p_key, CASE WHEN starts_with(p_key, 'known:')
                      THEN least(p_until, statement_timestamp() + interval '30 days')
                      ELSE p_until END)
  ON CONFLICT (key) DO UPDATE
     SET until = CASE WHEN starts_with(auth.network_marker.key, 'known:')
                      THEN least(greatest(auth.network_marker.until, EXCLUDED.until),
                                 statement_timestamp() + interval '30 days')
                      ELSE greatest(auth.network_marker.until, EXCLUDED.until) END;
END
$$;

CREATE FUNCTION api.marker_live(p_key text)
RETURNS timestamptz
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_until timestamptz;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_key IS NULL THEN
    RETURN NULL;
  END IF;

  SELECT m.until INTO v_until
    FROM auth.network_marker m
   WHERE m.key = p_key
     AND m.until > statement_timestamp();

  RETURN v_until;
END
$$;

CREATE FUNCTION api.marker_delete_prefix(p_prefix text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
  v_self text;
  v_own text[];
BEGIN
  -- any prefix: the helper's maintenance (ctx.is_root_task) or the built-in administrator only. Sign-in lifts its own
  -- account's delay through api.signin_admin_delay_clear; a manager, or the service's maintenance, clears one
  -- account's markers through api.account_markers_clear.
  IF NOT coalesce(
    (SELECT ctx.is_root_task())
    OR (SELECT ctx.is_builtin_admin()),
    false
  ) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_prefix IS NULL OR length(p_prefix) = 0 THEN
    RAISE EXCEPTION 'bad prefix' USING ERRCODE = '22023';
  END IF;

  -- never a prefix that reaches the caller's own account (ctx.own_account: a user's own, a service account key's
  -- owner): its known-network, administrator-delay and delay markers, whichever side is the longer
  v_self := (SELECT ctx.own_account());
  IF v_self IS NOT NULL THEN
    v_own := ARRAY['known:' || v_self || '|', 'adm_delay:' || v_self || ':']
             || ARRAY(SELECT 'delay:' || k || '|'
                        FROM unnest(coalesce(api._account_self_keys(v_self), ARRAY[v_self])) k);
    IF EXISTS (SELECT 1 FROM unnest(v_own) o WHERE starts_with(o, p_prefix) OR starts_with(p_prefix, o)) THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
  END IF;

  DELETE FROM auth.network_marker m WHERE starts_with(m.key, p_prefix);
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$$;

-- One account's own lockout counter keys (acct:, its bare id, the name key from username_key, and the directory-entry
-- key when no other directory account's subject folds to the same value); NULL for no such account. Internal: never
-- granted, used by api.attempt_clear and api.account_unlock.
CREATE FUNCTION api._account_own_keys(p_user_id text)
RETURNS text[]
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_own text[];
BEGIN
    SELECT ARRAY['acct:' || u.id, u.id,
                 'name:' || left(encode(sha256(convert_to(u.username_key, 'UTF8')), 'hex'), 32)]
           || CASE WHEN u.source = 'ldap' AND u.subject IS NOT NULL
                        AND NOT EXISTS (
                          SELECT 1 FROM identity.app_user o
                           WHERE o.id <> u.id AND o.source = 'ldap'
                             AND translate(o.subject, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
                               = translate(u.subject, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
                   THEN ARRAY['dn:' || left(encode(sha256(convert_to(
                          translate(u.subject, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'UTF8')),
                          'hex'), 32)]
                   ELSE '{}'::text[] END
      INTO v_own
      FROM identity.app_user u
     WHERE u.id = p_user_id;
  RETURN v_own;
END
$$;

-- The same keys as the caller's own (the own-account rule) or as a signed-in account's (a sign-in's success): the
-- directory-entry key always, even when another directory account's subject folds to the same value, since that key
-- counts this account's tries as well. Each key also stands for its tiers (<key>|...). NULL for no such account.
-- Internal: never granted, used by the own-account checks and api._signin_fresh.
CREATE FUNCTION api._account_self_keys(p_user_id text)
RETURNS text[]
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_own text[];
BEGIN
    SELECT ARRAY['acct:' || u.id, u.id,
                 'name:' || left(encode(sha256(convert_to(u.username_key, 'UTF8')), 'hex'), 32)]
           || CASE WHEN u.source = 'ldap' AND u.subject IS NOT NULL
                   THEN ARRAY['dn:' || left(encode(sha256(convert_to(
                          translate(u.subject, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'UTF8')),
                          'hex'), 32)]
                   ELSE '{}'::text[] END
      INTO v_own
      FROM identity.app_user u
     WHERE u.id = p_user_id;
  RETURN v_own;
END
$$;

-- Whether a sign-in of the account counter or marker key p_key belongs to succeeded just now: a session of that
-- account minted within the last 120 s, with an auth_time at or after p_since (NULL: any). p_key is a counter key
-- (an account key, a tier of one, <key>|..., or adm_fail:<id>:...). For local accounts only the helper mints
-- sessions, so a sign-in task cannot make one up. Internal: never granted.
CREATE FUNCTION api._signin_fresh(p_key text, p_since timestamptz)
RETURNS boolean
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF p_key IS NULL THEN
    RETURN false;
  END IF;
  RETURN EXISTS (
    SELECT 1
      FROM auth.session s
     WHERE s.created_at >= statement_timestamp() - interval '120 seconds'
       AND (p_since IS NULL OR s.auth_time >= p_since)
       AND (split_part(p_key, '|', 1) = ANY (coalesce(api._account_self_keys(s.user_id), '{}'::text[]))
            OR starts_with(p_key, 'adm_fail:' || s.user_id || ':')));
END
$$;

-- Attempt counters, named exactly or by an account-scoped prefix, go with their attempts (ON DELETE CASCADE). The
-- built-in administrator may name any; a signed-in caller that may manage one account (ctx.may_manage,
-- enterprise.users) may name that account's own keys and its adm_fail: prefix only: the one-account form, which names
-- its account by the acct: key. Never every counter: that stays the helper's.
CREATE FUNCTION api.attempt_clear(p_keys text[], p_prefixes text[])
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer := 0;
  v_n integer;
  v_p text;
  v_uid text[];
  v_own text[];
  v_self text := (SELECT ctx.own_account());
BEGIN
  IF coalesce(cardinality(p_keys), 0) > 16 OR coalesce(cardinality(p_prefixes), 0) > 16
     OR EXISTS (SELECT 1 FROM unnest(coalesce(p_keys, '{}'::text[])) k
                 WHERE k IS NULL OR length(k) NOT BETWEEN 1 AND 300)
     OR EXISTS (SELECT 1 FROM unnest(coalesce(p_prefixes, '{}'::text[])) p
                 WHERE p IS NULL OR length(p) NOT BETWEEN 8 AND 300) THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  -- never the caller's own account (ctx.own_account: a user's own, a service account key's owner), whatever its role
  -- (the built-in administrator included): no own key or tier of one (<key>|...), no adm_fail: counter of its own, and
  -- no prefix that reaches one of them. Root and the helper clear directly, with no account of their own.
  IF v_self IS NOT NULL THEN
    v_own := coalesce(api._account_self_keys(v_self), ARRAY[v_self]);
    IF EXISTS (SELECT 1 FROM unnest(coalesce(p_keys, '{}'::text[])) k
                WHERE starts_with(k, 'adm_fail:' || v_self || ':')
                   OR EXISTS (SELECT 1 FROM unnest(v_own) o WHERE k = o OR starts_with(k, o || '|')))
       OR EXISTS (SELECT 1 FROM unnest(coalesce(p_prefixes, '{}'::text[])) pr
                   WHERE starts_with('adm_fail:' || v_self || ':', pr)
                      OR starts_with(pr, 'adm_fail:' || v_self || ':')
                      OR EXISTS (SELECT 1 FROM unnest(v_own) o
                                  WHERE starts_with(o, pr) OR starts_with(pr, o || '|'))) THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
  END IF;

  IF NOT coalesce((SELECT ctx.is_builtin_admin()), false) THEN
    v_uid := ARRAY(SELECT DISTINCT substr(k, 6) FROM unnest(coalesce(p_keys, '{}'::text[])) k
                    WHERE starts_with(k, 'acct:'));
    IF cardinality(v_uid) <> 1 OR v_uid[1] !~ '^usr_[0-9a-z]{1,32}$'
       OR NOT coalesce((SELECT ctx.kind()) = 'user'
                       AND (SELECT ctx.may_manage(v_uid[1], 'enterprise.users')), false) THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
    v_own := api._account_own_keys(v_uid[1]);
    IF v_own IS NULL
       OR EXISTS (SELECT 1 FROM unnest(p_keys) k WHERE NOT (k = ANY (v_own)))
       OR EXISTS (SELECT 1 FROM unnest(coalesce(p_prefixes, '{}'::text[])) p
                   WHERE p <> 'adm_fail:' || v_uid[1] || ':') THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
  END IF;

  IF coalesce(cardinality(p_keys), 0) > 0 THEN
    DELETE FROM auth.attempt_counter c WHERE c.key = ANY (p_keys);
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_rows := v_rows + v_n;
  END IF;

  FOREACH v_p IN ARRAY coalesce(p_prefixes, '{}'::text[]) LOOP
    DELETE FROM auth.attempt_counter c WHERE starts_with(c.key, v_p);
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_rows := v_rows + v_n;
  END LOOP;

  RETURN v_rows;
END
$$;

-- One account's unlock in a signed-in caller's own transaction (the Setup Console password reset): the counters
-- named in p_keys, its administrator-tier counters, and its delay and known-network markers. The built-in
-- administrator may unlock any account. A caller that may manage the account (ctx.may_manage, enterprise.users) may
-- unlock it, and only that account's own keys (acct:, its bare id, and the name and directory-entry keys derived from
-- its row); any other key it names is left alone.
CREATE FUNCTION api.account_unlock(p_user_id text, p_keys text[])
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_admin boolean := coalesce((SELECT ctx.is_builtin_admin()), false);
  v_keys text[] := coalesce(p_keys, '{}'::text[]);
  v_own text[];
  v_self text;
  v_rows integer := 0;
  v_n integer;
BEGIN
  IF p_user_id IS NULL OR p_user_id !~ '^usr_[0-9a-z]{1,32}$'
     OR cardinality(v_keys) > 16
     OR EXISTS (SELECT 1 FROM unnest(v_keys) k WHERE k IS NULL OR length(k) NOT BETWEEN 1 AND 300) THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  -- never one's own account (ctx.own_account: a user's own, a service account key's owner), the built-in
  -- administrator's included (ctx.may_manage refuses it too)
  IF p_user_id = (SELECT ctx.own_account()) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;
  -- nor, on any branch, a key of the caller's own account or a tier of one (<key>|...), or its adm_fail: counters
  v_self := (SELECT ctx.own_account());
  IF v_self IS NOT NULL THEN
    v_own := coalesce(api._account_self_keys(v_self), ARRAY[v_self]);
    IF EXISTS (SELECT 1 FROM unnest(v_keys) k
                WHERE starts_with(k, 'adm_fail:' || v_self || ':')
                   OR EXISTS (SELECT 1 FROM unnest(v_own) o WHERE k = o OR starts_with(k, o || '|'))) THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
  END IF;

  IF NOT v_admin THEN
    IF NOT coalesce(
         (SELECT ctx.kind()) = 'user'
         AND (SELECT ctx.may_manage(p_user_id, 'enterprise.users')),
         false) THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
    -- the name key comes from username_key, the one username normalisation (ASCII letters lowered, nothing else),
    -- which is unique: no other account has it. The entry key is the target's only when no other directory account's
    -- subject folds to the same value (api._account_own_keys).
    v_own := api._account_own_keys(p_user_id);
    IF v_own IS NULL THEN
      RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
    END IF;
    v_keys := ARRAY(SELECT k FROM unnest(v_keys) k WHERE k = ANY (v_own));
  END IF;

  IF cardinality(v_keys) > 0 THEN
    DELETE FROM auth.attempt_counter c WHERE c.key = ANY (v_keys);
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_rows := v_rows + v_n;
  END IF;
  DELETE FROM auth.attempt_counter c WHERE starts_with(c.key, 'adm_fail:' || p_user_id || ':');
  GET DIAGNOSTICS v_n = ROW_COUNT;
  v_rows := v_rows + v_n;
  DELETE FROM auth.network_marker m
   WHERE starts_with(m.key, 'known:' || p_user_id || '|')
      OR starts_with(m.key, 'delay:' || p_user_id || '|')
      OR starts_with(m.key, 'adm_delay:' || p_user_id || ':');
  GET DIAGNOSTICS v_n = ROW_COUNT;
  v_rows := v_rows + v_n;

  RETURN v_rows;
END
$$;

-- One account's markers (known networks, delays, administrator delays), for a caller that may manage the account
-- (ctx.may_manage, enterprise.users: an administrator-level setup code included), or maintenance. Any other prefix
-- goes through api.marker_delete_prefix.
CREATE FUNCTION api.account_markers_clear(p_user_id text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
BEGIN
  IF p_user_id IS NULL OR p_user_id !~ '^usr_[0-9a-z]{1,32}$' THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;
  IF NOT coalesce(
    (SELECT ctx.task()) = 'maintenance'
    OR (SELECT ctx.may_manage(p_user_id, 'enterprise.users')),
    false
  ) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;
  DELETE FROM auth.network_marker m
   WHERE starts_with(m.key, 'known:' || p_user_id || '|')
      OR starts_with(m.key, 'delay:' || p_user_id || '|')
      OR starts_with(m.key, 'adm_delay:' || p_user_id || ':');
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$$;

-- A sign-in's success lifts the signing-in account's administrator delay on the address that succeeded (the marker
-- adm_delay:<id>:<address>|), and nothing else: task signin only, and only once that account's session was minted
-- (api._signin_fresh); otherwise it removes nothing.
CREATE FUNCTION api.signin_admin_delay_clear(p_user_id text, p_address text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;
  IF p_user_id IS NULL OR p_user_id !~ '^usr_[0-9a-z]{1,32}$'
     OR p_address IS NULL OR length(p_address) > 200 OR strpos(p_address, '|') > 0 THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;
  IF NOT api._signin_fresh(p_user_id, NULL) THEN
    RETURN 0;
  END IF;
  DELETE FROM auth.network_marker m
   WHERE starts_with(m.key, 'adm_delay:' || p_user_id || ':' || p_address || '|');
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$$;

-- A sign-in's success lifts the back-off delay of one name or account key on the address that succeeded: exactly one
-- marker, delay:<key>|net:a:<16 hex>, never a prefix. Task signin only, and only once a session of the key's account
-- was minted (api._signin_fresh); otherwise it removes nothing.
CREATE FUNCTION api.signin_address_delay_clear(p_key text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_rows integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;
  IF p_key IS NULL OR length(p_key) > 300 OR p_key !~ '^delay:[^|]+[|]net:a:[0-9a-f]{16}$' THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;
  IF NOT api._signin_fresh(substr(p_key, 7), NULL) THEN
    RETURN 0;
  END IF;
  DELETE FROM auth.network_marker m WHERE m.key = p_key;
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END
$$;

-- -------------------------------------------------------------------------
-- SAML & OIDC flows and replay claims
-- -------------------------------------------------------------------------

CREATE FUNCTION api.saml_request_put(
  p_id text,
  p_client text,
  p_network text,
  p_ttl_s integer
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_cli text := coalesce(p_client, '');
  v_net text := coalesce(p_network, '');
  v_cnt integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_id IS NULL OR length(p_id) NOT BETWEEN 16 AND 128
     OR p_ttl_s IS NULL OR p_ttl_s NOT BETWEEN 1 AND 600 THEN
    RAISE EXCEPTION 'bad saml request arguments' USING ERRCODE = '22023';
  END IF;

  IF v_net <> '' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sw.saml_net:' || v_net, 0));
  END IF;
  IF v_cli <> '' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sw.saml_cli:' || v_cli, 0));
  END IF;

  DELETE FROM federation.saml_request sr
   WHERE sr.id IN (
     SELECT x.id FROM federation.saml_request x WHERE x.expires_at <= v_now LIMIT 1000
   );

  IF v_cli <> '' THEN
    SELECT count(*)::integer INTO v_cnt
      FROM federation.saml_request sr
     WHERE sr.client = v_cli AND sr.expires_at > v_now;
    IF v_cnt >= 20 THEN
      RAISE EXCEPTION 'too many pending saml requests for client' USING ERRCODE = '23514';
    END IF;
  END IF;

  IF v_net <> '' THEN
    SELECT count(*)::integer INTO v_cnt
      FROM federation.saml_request sr
     WHERE sr.network = v_net AND sr.expires_at > v_now;
    IF v_cnt >= 100 THEN
      RAISE EXCEPTION 'too many pending saml requests for network' USING ERRCODE = '23514';
    END IF;
  END IF;

  INSERT INTO federation.saml_request (id, client, network, created_at, expires_at)
  VALUES (p_id, v_cli, v_net, v_now, v_now + make_interval(secs => p_ttl_s));
END
$$;

CREATE FUNCTION api.saml_request_take(p_id text)
RETURNS TABLE (
  client text,
  network text,
  created_at timestamptz,
  expires_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_row federation.saml_request%ROWTYPE;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_id IS NULL THEN
    RETURN;
  END IF;

  DELETE FROM federation.saml_request sr WHERE sr.id = p_id RETURNING sr.* INTO v_row;
  IF FOUND AND v_row.expires_at > statement_timestamp() THEN
    RETURN QUERY SELECT v_row.client, v_row.network, v_row.created_at, v_row.expires_at;
  END IF;
END
$$;

CREATE FUNCTION api.saml_assertion_claim(p_id text, p_expires timestamptz)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_got text;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_id IS NULL OR length(p_id) NOT BETWEEN 1 AND 256
     OR p_expires IS NULL OR p_expires > statement_timestamp() + interval '1 day' THEN
    RAISE EXCEPTION 'bad assertion id or lifetime' USING ERRCODE = '22023';
  END IF;

  DELETE FROM federation.saml_assertion_seen s WHERE s.expires_at < statement_timestamp();

  INSERT INTO federation.saml_assertion_seen (assertion_id, expires_at)
  VALUES (p_id, p_expires)
  ON CONFLICT (assertion_id) DO NOTHING
  RETURNING assertion_id INTO v_got;

  RETURN v_got IS NOT NULL;
END
$$;

CREATE FUNCTION api.oidc_flow_put(
  p_state_hash bytea,
  p_nonce text,
  p_code_verifier text,
  p_redirect_uri text,
  p_client text,
  p_network text,
  p_pending_ref bytea,
  p_ttl_s integer
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_cli text := coalesce(p_client, '');
  v_net text := coalesce(p_network, '');
  v_cnt integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_state_hash IS NULL OR octet_length(p_state_hash) <> 32
     OR p_nonce IS NULL OR p_code_verifier IS NULL OR p_redirect_uri IS NULL
     OR (p_pending_ref IS NOT NULL AND octet_length(p_pending_ref) <> 32)
     OR p_ttl_s IS NULL OR p_ttl_s NOT BETWEEN 1 AND 600 THEN
    RAISE EXCEPTION 'bad oidc flow arguments' USING ERRCODE = '22023';
  END IF;

  IF v_net <> '' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sw.oidc_net:' || v_net, 0));
  END IF;
  IF v_cli <> '' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('sw.oidc_cli:' || v_cli, 0));
  END IF;

  DELETE FROM federation.oidc_flow f
   WHERE f.state_hash IN (
     SELECT x.state_hash FROM federation.oidc_flow x WHERE x.expires_at <= v_now LIMIT 1000
   );

  IF v_cli <> '' THEN
    SELECT count(*)::integer INTO v_cnt
      FROM federation.oidc_flow f
     WHERE f.client = v_cli AND f.expires_at > v_now;
    IF v_cnt >= 20 THEN
      RAISE EXCEPTION 'too many pending oidc flows for client' USING ERRCODE = '23514';
    END IF;
  END IF;

  IF v_net <> '' THEN
    SELECT count(*)::integer INTO v_cnt
      FROM federation.oidc_flow f
     WHERE f.network = v_net AND f.expires_at > v_now;
    IF v_cnt >= 100 THEN
      RAISE EXCEPTION 'too many pending oidc flows for network' USING ERRCODE = '23514';
    END IF;
  END IF;

  INSERT INTO federation.oidc_flow (
    state_hash, nonce, code_verifier, redirect_uri, client, network,
    pending_ref, created_at, expires_at
  ) VALUES (
    p_state_hash, p_nonce, p_code_verifier, p_redirect_uri, v_cli, v_net,
    p_pending_ref, v_now, v_now + make_interval(secs => p_ttl_s)
  );
END
$$;

CREATE FUNCTION api.oidc_flow_take(p_state_hash bytea)
RETURNS TABLE (
  nonce text,
  code_verifier text,
  redirect_uri text,
  client text,
  network text,
  pending_ref bytea,
  created_at timestamptz,
  expires_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_row federation.oidc_flow%ROWTYPE;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_state_hash IS NULL OR octet_length(p_state_hash) <> 32 THEN
    RETURN;
  END IF;

  DELETE FROM federation.oidc_flow f WHERE f.state_hash = p_state_hash RETURNING f.* INTO v_row;
  IF FOUND AND v_row.expires_at > statement_timestamp() THEN
    RETURN QUERY SELECT v_row.nonce, v_row.code_verifier, v_row.redirect_uri, v_row.client,
                        v_row.network, v_row.pending_ref, v_row.created_at, v_row.expires_at;
  END IF;
END
$$;

CREATE FUNCTION api.oidc_jti_claim(p_jti_hash bytea, p_until timestamptz)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_got bytea;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_jti_hash IS NULL OR octet_length(p_jti_hash) <> 32
     OR p_until IS NULL OR p_until > statement_timestamp() + interval '7 days' THEN
    RAISE EXCEPTION 'bad oidc jti arguments' USING ERRCODE = '22023';
  END IF;

  DELETE FROM federation.oidc_logout_jti j WHERE j.until < statement_timestamp();

  INSERT INTO federation.oidc_logout_jti (jti_hash, until)
  VALUES (p_jti_hash, p_until)
  ON CONFLICT (jti_hash) DO NOTHING
  RETURNING jti_hash INTO v_got;

  RETURN v_got IS NOT NULL;
END
$$;

-- -------------------------------------------------------------------------
CREATE FUNCTION api.signin_account_lookup(
  p_user_id text DEFAULT NULL,
  p_username text DEFAULT NULL
)
RETURNS TABLE (
  id text,
  username text,
  source text,
  active boolean,
  role_id text,
  admin_class boolean,
  credential_types text[],
  second_factor_required boolean
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'forbidden' USING ERRCODE = '42501';
  END IF;

  -- Exactly one key, matched exactly (the id, or the username's unique lower-case key): at most one row, never a list.
  IF (p_user_id IS NULL) = (p_username IS NULL) OR coalesce(p_user_id, p_username) = '' THEN
    RETURN;
  END IF;

  RETURN QUERY
    SELECT u.id, u.username, u.source, u.active, u.role_id, r.admin_class,
           coalesce((
             SELECT array_agg(DISTINCT c.type ORDER BY c.type)
               FROM identity.credential c
              WHERE c.user_id = u.id
                AND c.state = 'active'
           ), ARRAY[]::text[]),
           auth.second_factor_required(u.id)
      FROM identity.app_user u
      JOIN policy.role r ON r.id = u.role_id
     WHERE (p_user_id IS NOT NULL AND u.id = p_user_id)
        OR (p_username IS NOT NULL
            AND u.username_key = translate(p_username, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))
     LIMIT 1;
END
$$;

-- A directory entry's account, found by the subject the account is keyed on (the entry's stable id, which the
-- service's own directory search returned). The subject is the input only: the answer never names it.
CREATE FUNCTION api.signin_account_by_subject(
  p_source text,
  p_issuer text,
  p_subject text
)
RETURNS TABLE (
  id text,
  source text,
  active boolean,
  role_id text,
  admin_class boolean,
  credential_types text[]
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'forbidden' USING ERRCODE = '42501';
  END IF;

  -- The whole key, matched exactly: at most one row, never a list.
  IF coalesce(p_source, '') = '' OR coalesce(p_issuer, '') = '' OR coalesce(p_subject, '') = '' THEN
    RETURN;
  END IF;

  RETURN QUERY
    SELECT u.id, u.source, u.active, u.role_id, r.admin_class,
           coalesce((
             SELECT array_agg(DISTINCT c.type ORDER BY c.type)
               FROM identity.credential c
              WHERE c.user_id = u.id
                AND c.state = 'active'
           ), ARRAY[]::text[])
      FROM identity.app_user u
      JOIN policy.role r ON r.id = u.role_id
     WHERE u.source = p_source
       AND u.issuer = p_issuer
       AND u.subject = p_subject
     LIMIT 1;
END
$$;

-- -------------------------------------------------------------------------
-- Federated user upsert & login touch
-- -------------------------------------------------------------------------

CREATE FUNCTION api.user_upsert_federated(
  p_source text,
  p_issuer text,
  p_subject text,
  p_username text,
  p_display_name text,
  p_email text,
  p_groups text[]
) RETURNS TABLE (
  user_id text,
  created boolean,
  role_id text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_ver bigint;
  v_ss policy.source_setting%ROWTYPE;
  v_mapped_role text;
  v_mapped_admin boolean;
  v_cur_admin boolean;
  v_final_role text;
  v_user identity.app_user%ROWTYPE;
  v_new_id text;
  v_now timestamptz := statement_timestamp();
  v_tries integer := 0;
  v_cname text;
BEGIN
  IF NOT coalesce((SELECT ctx.task()) IN ('signin', 'ldap_sync'), false) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_source NOT IN ('ldap', 'saml', 'oidc')
     OR p_issuer IS NULL OR length(p_issuer) NOT BETWEEN 1 AND 1024
     OR p_subject IS NULL OR length(p_subject) NOT BETWEEN 1 AND 1024
     OR p_username IS NULL OR length(p_username) NOT BETWEEN 1 AND 128
     OR p_username ~ '[[:cntrl:]]' THEN
    RAISE EXCEPTION 'bad federated user arguments' USING ERRCODE = '22023';
  END IF;

  SELECT d.version INTO v_ver FROM policy.document d ORDER BY d.version DESC LIMIT 1;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no policy document' USING ERRCODE = '42501';
  END IF;

  SELECT s.* INTO v_ss
    FROM policy.source_setting s
   WHERE s.version = v_ver AND s.source = p_source;
  IF NOT FOUND OR v_ss.issuer = '' OR v_ss.issuer <> p_issuer THEN
    RAISE EXCEPTION 'federated issuer mismatch' USING ERRCODE = '42501';
  END IF;

  v_mapped_role := policy.role_for_groups(p_source, p_groups);
  SELECT r.admin_class INTO v_mapped_admin FROM policy.role r WHERE r.id = v_mapped_role;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'mapped role not found' USING ERRCODE = '42501';
  END IF;
  IF v_mapped_admin THEN
    RAISE EXCEPTION 'SSO JIT cannot provision administrator accounts' USING ERRCODE = '42501';
  END IF;

  SELECT u.* INTO v_user
    FROM identity.app_user u
   WHERE u.source = p_source AND u.issuer = p_issuer AND u.subject = p_subject
     FOR UPDATE;

  IF FOUND THEN
    IF NOT v_user.active THEN
      RAISE EXCEPTION 'account is disabled' USING ERRCODE = '42501';
    END IF;
    SELECT r.admin_class INTO v_cur_admin FROM policy.role r WHERE r.id = v_user.role_id;
    -- an admin-class role given on the Hub stays; so does the role of an account SCIM manages (SCIM is its source)
    v_final_role := CASE WHEN coalesce(v_cur_admin, false) OR v_user.scim_managed
                         THEN v_user.role_id ELSE v_mapped_role END;

    UPDATE identity.app_user u
       SET username = p_username,
           role_id = v_final_role,
           display_name = CASE WHEN coalesce(p_display_name, '') <> '' THEN left(p_display_name, 200) ELSE u.display_name END,
           email = CASE WHEN coalesce(p_email, '') <> '' THEN left(p_email, 320) ELSE u.email END,
           updated_at = v_now
     WHERE u.id = v_user.id;

    RETURN QUERY SELECT v_user.id, false, v_final_role;
    RETURN;
  END IF;

  IF NOT v_ss.jit THEN
    RAISE EXCEPTION 'JIT provisioning disabled' USING ERRCODE = '42501';
  END IF;

  LOOP
    v_tries := v_tries + 1;
    BEGIN
      INSERT INTO identity.app_user (
        username, display_name, email, source, issuer, subject, role_id, active, must_change_password,
        created_at, updated_at
      ) VALUES (
        p_username, left(coalesce(p_display_name, ''), 200), left(coalesce(p_email, ''), 320),
        p_source, p_issuer, p_subject, v_mapped_role, true, false, v_now, v_now
      )
      RETURNING id INTO v_new_id;

      RETURN QUERY SELECT v_new_id, true, v_mapped_role;
      RETURN;
    EXCEPTION WHEN unique_violation THEN
      GET STACKED DIAGNOSTICS v_cname = CONSTRAINT_NAME;
      IF v_cname IN ('app_user_pkey', 'app_user_id_pk') AND v_tries < 5 THEN
        CONTINUE;
      END IF;
      IF v_cname = 'app_user_federated_uq' THEN
        SELECT u.* INTO v_user
          FROM identity.app_user u
         WHERE u.source = p_source AND u.issuer = p_issuer AND u.subject = p_subject
           FOR UPDATE;
        IF FOUND THEN
          IF NOT v_user.active THEN
            RAISE EXCEPTION 'account is disabled' USING ERRCODE = '42501';
          END IF;
          SELECT r.admin_class INTO v_cur_admin FROM policy.role r WHERE r.id = v_user.role_id;
          v_final_role := CASE WHEN coalesce(v_cur_admin, false) OR v_user.scim_managed
                               THEN v_user.role_id ELSE v_mapped_role END;
          UPDATE identity.app_user u
             SET username = p_username,
                 role_id = v_final_role,
                 display_name = CASE WHEN coalesce(p_display_name, '') <> '' THEN left(p_display_name, 200) ELSE u.display_name END,
                 email = CASE WHEN coalesce(p_email, '') <> '' THEN left(p_email, 320) ELSE u.email END,
                 updated_at = v_now
           WHERE u.id = v_user.id;
          RETURN QUERY SELECT v_user.id, false, v_final_role;
          RETURN;
        END IF;
      END IF;
      RAISE EXCEPTION 'account conflict' USING ERRCODE = '23505';
    END;
  END LOOP;
END
$$;

CREATE FUNCTION api.user_touch_login(p_user_id text)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  UPDATE identity.app_user u
     SET last_login_at = statement_timestamp()
   WHERE u.id = p_user_id;
END
$$;

-- -------------------------------------------------------------------------
-- Service accounts
-- -------------------------------------------------------------------------

CREATE FUNCTION api.sa_disable(p_id text, p_reason text)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  -- the helper's maintenance (ctx.is_root_task); the built-in administrator; the key's owner; or a user holding
  -- enterprise.users RW whose role covers the key's role, an ownerless command-line key excepted
  -- (ctx.may_disable_service_account); never a key, and never the service's maintenance task
  IF NOT coalesce((SELECT ctx.is_root_task()) OR (SELECT ctx.may_disable_service_account(p_id)), false) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_id IS NULL OR p_reason IS NULL OR length(p_reason) > 200 THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  INSERT INTO identity.service_account_disable (service_account_id, reason, at)
  VALUES (p_id, p_reason, statement_timestamp())
  ON CONFLICT (service_account_id) DO NOTHING;
END
$$;

CREATE FUNCTION api.sa_use_note(p_id text, p_ip inet)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'signin' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_id IS NULL OR p_id !~ '^sa_[0-9a-z]{1,32}$' THEN
    RAISE EXCEPTION 'bad arguments' USING ERRCODE = '22023';
  END IF;

  PERFORM pg_advisory_xact_lock(hashtextextended('sw.sa_use:' || p_id, 0));

  IF NOT EXISTS (
    SELECT 1
      FROM identity.service_account_use u
     WHERE u.service_account_id = p_id
       AND u.at > v_now - interval '60 seconds'
  ) THEN
    INSERT INTO identity.service_account_use (service_account_id, at, ip)
    VALUES (p_id, v_now, p_ip);
  END IF;
END
$$;

-- -------------------------------------------------------------------------
-- Configuration secrets, ACME account, ops notes & maintenance cleanup
-- -------------------------------------------------------------------------

CREATE FUNCTION api.config_secret_get(p_name text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_val text;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'directory' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  SELECT s.value_enc INTO v_val
    FROM policy.config_secret s
   WHERE s.name = p_name;

  RETURN v_val;
END
$$;

CREATE FUNCTION api.acme_account_get(p_directory text)
RETURNS TABLE (
  account_url text,
  key_enc text,
  created_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'acme' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  RETURN QUERY
    SELECT a.account_url, a.key_enc, a.created_at
      FROM ops.acme_account a
     WHERE a.directory_url = p_directory;
END
$$;

CREATE FUNCTION api.acme_account_put(
  p_directory text,
  p_account_url text,
  p_key_enc text,
  p_generation bigint DEFAULT NULL
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'acme' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_directory IS NULL OR length(p_directory) NOT BETWEEN 1 AND 2048
     OR p_key_enc IS NULL OR p_key_enc !~ '^enc:v1:' THEN
    RAISE EXCEPTION 'bad acme arguments' USING ERRCODE = '22023';
  END IF;

  -- p_generation is reserved for future multi-instance fencing leases.
  INSERT INTO ops.acme_account (directory_url, account_url, key_enc, created_at)
  VALUES (p_directory, coalesce(p_account_url, ''), p_key_enc, statement_timestamp())
  ON CONFLICT (directory_url) DO UPDATE
     SET account_url = EXCLUDED.account_url,
         key_enc = EXCLUDED.key_enc;
END
$$;

CREATE FUNCTION api.note_set(p_name text, p_value text)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.kind()) IS NULL OR (SELECT ctx.restricted()) THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_name IS NULL OR p_name !~ '^[a-z_]{1,40}$' OR length(coalesce(p_value, '')) > 200 THEN
    RAISE EXCEPTION 'bad note arguments' USING ERRCODE = '22023';
  END IF;

  -- Only the notes the service keeps itself: root maintenance trusts its own notes (db_last_drill, db_last_analyze,
  -- db_disk_percent, db_bloat_percent), so the service may neither set them nor any name root might read later.
  IF p_name NOT IN ('forwarded_loopback') THEN
    RAISE EXCEPTION 'note not permitted' USING ERRCODE = '42501';
  END IF;

  INSERT INTO ops.note (name, at, value)
  VALUES (p_name, statement_timestamp(), coalesce(p_value, ''))
  ON CONFLICT (name) DO UPDATE
     SET at = EXCLUDED.at,
         value = EXCLUDED.value;
END
$$;

-- -------------------------------------------------------------------------
-- LDAP sync: the stopped pass's gone-entry snapshot (ops.ldap_sync_snapshot), task ldap_sync only
-- -------------------------------------------------------------------------

CREATE FUNCTION api.ldap_snapshot_put(
  p_pass_id text,
  p_server text,
  p_checked_count integer,
  p_gone_user_ids text[],
  p_ttl_s integer
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'ldap_sync' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_pass_id IS NULL OR p_checked_count IS NULL OR p_gone_user_ids IS NULL
     OR p_ttl_s IS NULL OR p_ttl_s NOT BETWEEN 60 AND 86400 THEN
    RAISE EXCEPTION 'bad ldap snapshot arguments' USING ERRCODE = '22023';
  END IF;

  INSERT INTO ops.ldap_sync_snapshot (
    singleton, pass_id, server, checked_count, gone_user_ids, taken_at, expires_at
  ) VALUES (
    true, p_pass_id, coalesce(p_server, ''), p_checked_count, p_gone_user_ids,
    v_now, v_now + make_interval(secs => p_ttl_s)
  )
  ON CONFLICT (singleton) DO UPDATE SET
    pass_id = EXCLUDED.pass_id,
    server = EXCLUDED.server,
    checked_count = EXCLUDED.checked_count,
    gone_user_ids = EXCLUDED.gone_user_ids,
    taken_at = EXCLUDED.taken_at,
    expires_at = EXCLUDED.expires_at;
END
$$;

CREATE FUNCTION api.ldap_snapshot_get()
RETURNS TABLE (
  pass_id text,
  server text,
  checked_count integer,
  gone_user_ids text[],
  taken_at timestamptz,
  expires_at timestamptz
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'ldap_sync' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  RETURN QUERY
    SELECT x.pass_id, x.server, x.checked_count, x.gone_user_ids, x.taken_at, x.expires_at
      FROM ops.ldap_sync_snapshot x
     WHERE x.singleton
       AND x.expires_at > statement_timestamp();
END
$$;

CREATE FUNCTION api.ldap_snapshot_clear()
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'ldap_sync' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  DELETE FROM ops.ldap_sync_snapshot x WHERE x.singleton;
END
$$;

CREATE FUNCTION api.cleanup_expired_flows(p_limit integer DEFAULT 1000)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  v_now timestamptz := statement_timestamp();
  v_rem integer := p_limit;
  v_total integer := 0;
  v_n integer;
BEGIN
  IF (SELECT ctx.task()) IS DISTINCT FROM 'maintenance' THEN
    RAISE EXCEPTION 'not permitted' USING ERRCODE = '42501';
  END IF;

  IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 10000 THEN
    RAISE EXCEPTION 'bad limit' USING ERRCODE = '22023';
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM auth.session s
     WHERE s.id IN (
       SELECT x.id
         FROM auth.session x
        WHERE x.expires_at <= v_now
           OR x.abs_expires_at <= v_now
           OR (x.kind = 'browser' AND x.last_seen_at + make_interval(secs => x.idle_s) <= v_now)
        LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM auth.signin_pending sp
     WHERE sp.ref_hash IN (
       SELECT x.ref_hash FROM auth.signin_pending x WHERE x.expires_at <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM auth.pkce_code pc
     WHERE pc.code_hash IN (
       SELECT x.code_hash FROM auth.pkce_code x WHERE x.expires_at <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM auth.code_grant cg
     WHERE cg.ref_hash IN (
       SELECT x.ref_hash FROM auth.code_grant x WHERE x.expires_at <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM auth.network_marker m
     WHERE m.key IN (
       SELECT x.key FROM auth.network_marker x WHERE x.until <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM federation.saml_request sr
     WHERE sr.id IN (
       SELECT x.id FROM federation.saml_request x WHERE x.expires_at <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM federation.saml_assertion_seen sa
     WHERE sa.assertion_id IN (
       SELECT x.assertion_id FROM federation.saml_assertion_seen x WHERE x.expires_at <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM federation.oidc_flow f
     WHERE f.state_hash IN (
       SELECT x.state_hash FROM federation.oidc_flow x WHERE x.expires_at <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM federation.oidc_logout_jti j
     WHERE j.jti_hash IN (
       SELECT x.jti_hash FROM federation.oidc_logout_jti x WHERE x.until <= v_now LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
    v_rem := v_rem - v_n;
  END IF;

  IF v_rem > 0 THEN
    DELETE FROM auth.attempt_counter c
     WHERE c.key IN (
       SELECT x.key
         FROM auth.attempt_counter x
        WHERE x.touched_at < v_now - interval '7 days'
        LIMIT v_rem
     );
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_total := v_total + v_n;
  END IF;

  RETURN v_total;
END
$$;

-- All GRANT EXECUTE statements run under SET ROLE sw_api BEFORE RESET ROLE.
GRANT EXECUTE ON FUNCTION policy.role_for_groups(text, text[]) TO sw_api;
GRANT EXECUTE ON FUNCTION api._account_own_keys(text) TO sw_api;
GRANT EXECUTE ON FUNCTION api._account_self_keys(text) TO sw_api;
GRANT EXECUTE ON FUNCTION api._signin_fresh(text, timestamptz) TO sw_api;
GRANT EXECUTE ON FUNCTION policy.federated_aal(text, text[], text) TO sw_api;

GRANT EXECUTE ON FUNCTION
  api.session_from_federated(bytea, text, text, text, text, text[], text, timestamptz, inet, text, text, text, text),
  api.pkce_put_federated(bytea, text, text, text, text, text, text[], text, timestamptz, text, text, text, integer),
  api.pkce_exchange(bytea, text, text, bytea, inet, text),
  api.session_touch(text),
  api.session_revoke(text),
  api.session_revoke_user(text, text),
  api.session_revoke_by_sid(text, text, text),
  api.session_revoke_by_subject(text, text, text),
  api.revocation_note(text),
  api.revoked_at(text),
  api.pending_put(bytea, text, text, text, inet, text, text, text, text, text[], boolean, text[], integer, smallint),
  api.pending_get(bytea),
  api.pending_add_satisfied(bytea, text, text, text, text[], boolean),
  api.pending_fail(bytea),
  api.pending_take(bytea),
  api.attempt_reserve(text, integer, integer),
  api.attempt_count(text, integer),
  api.attempt_refund(uuid, boolean),
  api.marker_set(text, timestamptz),
  api.marker_live(text),
  api.marker_delete_prefix(text),
  api.attempt_clear(text[], text[]),
  api.account_unlock(text, text[]),
  api.account_markers_clear(text),
  api.signin_admin_delay_clear(text, text),
  api.signin_address_delay_clear(text),
  api.saml_request_put(text, text, text, integer),
  api.saml_request_take(text),
  api.saml_assertion_claim(text, timestamptz),
  api.oidc_flow_put(bytea, text, text, text, text, text, bytea, integer),
  api.oidc_flow_take(bytea),
  api.oidc_jti_claim(bytea, timestamptz),
  api.signin_account_lookup(text, text),
  api.signin_account_by_subject(text, text, text),
  api.user_upsert_federated(text, text, text, text, text, text, text[]),
  api.user_touch_login(text),
  api.sa_disable(text, text),
  api.sa_use_note(text, inet),
  api.config_secret_get(text),
  api.acme_account_get(text),
  api.acme_account_put(text, text, text, bigint),
  api.note_set(text, text),
  api.ldap_snapshot_put(text, text, integer, text[], integer),
  api.ldap_snapshot_get(),
  api.ldap_snapshot_clear()
TO sw_service_w;

REVOKE ALL ON FUNCTION api.signin_account_lookup(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.signin_account_lookup(text, text) TO sw_service_w;

REVOKE ALL ON FUNCTION api.signin_account_by_subject(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.signin_account_by_subject(text, text, text) TO sw_service_w;

REVOKE ALL ON FUNCTION api.attempt_count(text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION api.attempt_count(text, integer) TO sw_service_w;

GRANT EXECUTE ON FUNCTION api.cleanup_expired_flows(integer) TO sw_service_w, sw_helper_w;

RESET ROLE;
REVOKE CREATE ON SCHEMA api, policy FROM sw_api;
