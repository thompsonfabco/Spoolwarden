-- kind: expand
-- D926: whether a sign-in succeeded since a try was reserved is read on the database's clock on both sides:
-- session.created_at, not auth_time, which the Hub stamps with its own clock (behind a remote database's, a good
-- sign-in left the failed tries counted).

GRANT CREATE ON SCHEMA api TO sw_api;
SET ROLE sw_api;

CREATE OR REPLACE FUNCTION api._signin_fresh(p_key text, p_since timestamptz)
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
       AND (p_since IS NULL OR s.created_at >= p_since)
       AND (split_part(p_key, '|', 1) = ANY (coalesce(api._account_self_keys(s.user_id), '{}'::text[]))
            OR starts_with(p_key, 'adm_fail:' || s.user_id || ':')));
END
$$;

RESET ROLE;
REVOKE CREATE ON SCHEMA api FROM sw_api;
