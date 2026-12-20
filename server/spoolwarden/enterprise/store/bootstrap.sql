-- bootstrap.sql: idempotent role and database bootstrap (runs as postgres superuser)
\set ON_ERROR_STOP on

DO $$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT * FROM (VALUES
      ('sw_owner',     true),
      ('sw_views',     false),
      ('sw_ctx',       false),
      ('sw_mint',      false),
      ('sw_api',       false),
      ('sw_service_r', true),
      ('sw_service_w', true),
      ('sw_web_r',     true),
      ('sw_helper_r',  true),
      ('sw_helper_w',  true),
      ('sw_backup',    true),
      ('sw_inventory_r', true),
      ('sw_inventory_w', true)
    ) AS t(name, login)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r.name) THEN
      EXECUTE format('CREATE ROLE %I', r.name);
    END IF;
    EXECUTE format(
      'ALTER ROLE %I %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT',
      r.name,
      CASE WHEN r.login THEN 'LOGIN' ELSE 'NOLOGIN' END
    );
  END LOOP;
END $$;

ALTER ROLE sw_service_r CONNECTION LIMIT 12;
ALTER ROLE sw_service_w CONNECTION LIMIT 8;
ALTER ROLE sw_web_r     CONNECTION LIMIT 4;
ALTER ROLE sw_helper_r  CONNECTION LIMIT 4;
ALTER ROLE sw_helper_w  CONNECTION LIMIT 8;
ALTER ROLE sw_owner     CONNECTION LIMIT 2;
ALTER ROLE sw_backup    CONNECTION LIMIT 2;
ALTER ROLE sw_inventory_r CONNECTION LIMIT 4;
ALTER ROLE sw_inventory_w CONNECTION LIMIT 4;

ALTER ROLE sw_service_r SET statement_timeout = '3s';
ALTER ROLE sw_service_r SET lock_timeout = '1s';
ALTER ROLE sw_service_r SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE sw_service_r SET default_transaction_read_only = on;

ALTER ROLE sw_service_w SET statement_timeout = '5s';
ALTER ROLE sw_service_w SET lock_timeout = '2s';
ALTER ROLE sw_service_w SET idle_in_transaction_session_timeout = '15s';

ALTER ROLE sw_web_r     SET statement_timeout = '3s';
ALTER ROLE sw_web_r     SET lock_timeout = '1s';
ALTER ROLE sw_web_r     SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE sw_web_r     SET default_transaction_read_only = on;

ALTER ROLE sw_helper_r  SET statement_timeout = '10s';
ALTER ROLE sw_helper_r  SET lock_timeout = '3s';
ALTER ROLE sw_helper_r  SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE sw_helper_r  SET default_transaction_read_only = on;

ALTER ROLE sw_helper_w  SET statement_timeout = '10s';
ALTER ROLE sw_helper_w  SET lock_timeout = '3s';
ALTER ROLE sw_helper_w  SET idle_in_transaction_session_timeout = '30s';

ALTER ROLE sw_owner     SET lock_timeout = '10s';
ALTER ROLE sw_owner     SET idle_in_transaction_session_timeout = '60s';

ALTER ROLE sw_backup    SET default_transaction_read_only = on;

ALTER ROLE sw_inventory_r SET statement_timeout = '3s';
ALTER ROLE sw_inventory_r SET lock_timeout = '1s';
ALTER ROLE sw_inventory_r SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE sw_inventory_r SET default_transaction_read_only = on;

ALTER ROLE sw_inventory_w SET statement_timeout = '5s';
ALTER ROLE sw_inventory_w SET lock_timeout = '2s';
ALTER ROLE sw_inventory_w SET idle_in_transaction_session_timeout = '15s';

ALTER ROLE sw_service_r SET search_path = pg_catalog;
ALTER ROLE sw_service_w SET search_path = pg_catalog;
ALTER ROLE sw_web_r     SET search_path = pg_catalog;
ALTER ROLE sw_helper_r  SET search_path = pg_catalog;
ALTER ROLE sw_helper_w  SET search_path = pg_catalog;
ALTER ROLE sw_backup    SET search_path = pg_catalog;
ALTER ROLE sw_inventory_r SET search_path = pg_catalog;
ALTER ROLE sw_inventory_w SET search_path = pg_catalog;

GRANT pg_use_reserved_connections TO sw_helper_w, sw_owner WITH INHERIT TRUE;

GRANT sw_views TO sw_owner WITH INHERIT FALSE, SET TRUE;
GRANT sw_ctx   TO sw_owner WITH INHERIT FALSE, SET TRUE;
GRANT sw_mint  TO sw_owner WITH INHERIT FALSE, SET TRUE;
GRANT sw_api   TO sw_owner WITH INHERIT FALSE, SET TRUE;

SELECT 'CREATE DATABASE spoolwarden OWNER sw_owner ENCODING ''UTF8'' LC_COLLATE ''C'' LC_CTYPE ''C'' TEMPLATE template0'
 WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_database WHERE datname = 'spoolwarden') \gexec

ALTER DATABASE spoolwarden SET timezone = 'UTC';
REVOKE ALL ON DATABASE spoolwarden FROM PUBLIC;
GRANT CONNECT ON DATABASE spoolwarden TO sw_service_r, sw_service_w, sw_web_r, sw_helper_r, sw_helper_w, sw_backup,
  sw_inventory_r, sw_inventory_w;

-- In the spoolwarden database itself: no login role may take advisory locks or write large objects
-- (remote.render_catalog_acl, which renders these same lines into the DBA script).
\connect spoolwarden
DO $$
DECLARE
  f regprocedure;
BEGIN
  FOR f IN
    SELECT p.oid::regprocedure
      FROM pg_catalog.pg_proc p
     WHERE p.pronamespace = 'pg_catalog'::regnamespace
       AND p.proname IN (
         'pg_advisory_lock', 'pg_advisory_lock_shared', 'pg_advisory_unlock', 'pg_advisory_unlock_shared',
         'pg_advisory_unlock_all', 'pg_advisory_xact_lock', 'pg_advisory_xact_lock_shared', 'pg_try_advisory_lock',
         'pg_try_advisory_lock_shared', 'pg_try_advisory_xact_lock', 'pg_try_advisory_xact_lock_shared', 'lo_open',
         'lo_close', 'loread', 'lowrite', 'lo_lseek',
         'lo_lseek64', 'lo_tell', 'lo_tell64', 'lo_truncate',
         'lo_truncate64', 'lo_creat', 'lo_create', 'lo_unlink',
         'lo_import', 'lo_export', 'lo_from_bytea', 'lo_get',
         'lo_put', 'pg_notify', 'pg_logical_emit_message'
       )
  LOOP
    EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f);
  END LOOP;
END $$;
GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_xact_lock(bigint) TO sw_mint, sw_api, sw_helper_w, sw_owner;
