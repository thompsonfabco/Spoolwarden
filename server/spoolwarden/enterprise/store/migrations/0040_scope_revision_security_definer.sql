-- kind: expand
-- The statement trigger production.advance_scope_revision() bumps production.scope_deployment, but it ran with the rights of
-- whoever fired it. A write that reaches the scope tables through a foreign-key cascade (deleting or changing a user)
-- fires it as the helper role, which has no USAGE on schema production: "permission denied for schema production" on
-- PostgreSQL 16, the version of Ubuntu 24.04. It now runs as its owner, like the other production trigger functions,
-- with a fixed search_path. Execute rights are unchanged (revoked from PUBLIC, only the triggers call it).
ALTER FUNCTION production.advance_scope_revision() SECURITY DEFINER;
