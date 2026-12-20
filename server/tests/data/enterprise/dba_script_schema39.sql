-- Spoolwarden Enterprise remote PostgreSQL 16+ DBA setup script (spec §7.5)
-- Run with psql as a database superuser against the 'postgres' database (autocommit mode);
-- its last step connects to the Enterprise database.

CREATE ROLE hub_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 2;
CREATE ROLE hub_views NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE ROLE hub_ctx NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE ROLE hub_mint NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE ROLE hub_api NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
CREATE ROLE hub_service_r LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 12;
CREATE ROLE hub_service_w LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 8;
CREATE ROLE hub_web_r LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 4;
CREATE ROLE hub_helper_r LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 4;
CREATE ROLE hub_helper_w LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 8;
CREATE ROLE hub_backup LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 2;

-- Certificate auth: issue one client certificate per login role with CN = role name.

GRANT hub_views TO hub_owner WITH INHERIT FALSE, SET TRUE;
GRANT hub_ctx TO hub_owner WITH INHERIT FALSE, SET TRUE;
GRANT hub_mint TO hub_owner WITH INHERIT FALSE, SET TRUE;
GRANT hub_api TO hub_owner WITH INHERIT FALSE, SET TRUE;
GRANT pg_use_reserved_connections TO hub_helper_w, hub_owner WITH INHERIT TRUE;

CREATE DATABASE spoolwarden_hub OWNER hub_owner ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0;
ALTER DATABASE spoolwarden_hub SET timezone = 'UTC';
REVOKE ALL ON DATABASE spoolwarden_hub FROM PUBLIC;
GRANT CONNECT ON DATABASE spoolwarden_hub TO hub_service_r, hub_service_w, hub_web_r, hub_helper_r, hub_helper_w, hub_backup;

ALTER ROLE hub_service_r SET statement_timeout = '3s';
ALTER ROLE hub_service_r SET lock_timeout = '1s';
ALTER ROLE hub_service_r SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE hub_service_r SET default_transaction_read_only = on;
ALTER ROLE hub_service_r SET search_path = pg_catalog;
ALTER ROLE hub_service_w SET statement_timeout = '5s';
ALTER ROLE hub_service_w SET lock_timeout = '2s';
ALTER ROLE hub_service_w SET idle_in_transaction_session_timeout = '15s';
ALTER ROLE hub_service_w SET search_path = pg_catalog;
ALTER ROLE hub_web_r SET statement_timeout = '3s';
ALTER ROLE hub_web_r SET lock_timeout = '1s';
ALTER ROLE hub_web_r SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE hub_web_r SET default_transaction_read_only = on;
ALTER ROLE hub_web_r SET search_path = pg_catalog;
ALTER ROLE hub_helper_r SET statement_timeout = '10s';
ALTER ROLE hub_helper_r SET lock_timeout = '3s';
ALTER ROLE hub_helper_r SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE hub_helper_r SET default_transaction_read_only = on;
ALTER ROLE hub_helper_r SET search_path = pg_catalog;
ALTER ROLE hub_helper_w SET statement_timeout = '10s';
ALTER ROLE hub_helper_w SET lock_timeout = '3s';
ALTER ROLE hub_helper_w SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE hub_helper_w SET search_path = pg_catalog;
ALTER ROLE hub_owner SET lock_timeout = '10s';
ALTER ROLE hub_owner SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE hub_backup SET default_transaction_read_only = on;
ALTER ROLE hub_backup SET search_path = pg_catalog;

-- In the Enterprise database itself (psql): no login role may take advisory locks or write large objects.
\connect spoolwarden_hub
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
GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_xact_lock(bigint) TO hub_mint, hub_api, hub_helper_w, hub_owner;

-- Add this TLS-only entry to pg_hba.conf (one Hub source address) and reload PostgreSQL:
-- hostssl  spoolwarden_hub  hub_service_r,hub_service_w,hub_web_r,hub_helper_r,hub_helper_w,hub_owner,hub_backup  127.0.0.1/32  cert
