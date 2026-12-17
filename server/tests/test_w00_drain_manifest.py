"""The drain predicate is available only to the service and helper readers."""
from dataclasses import replace

import pytest

from spoolwarden.enterprise.store import migrate, render
from test_enterprise_pg_migrations import _fresh_owner_db


_ROLES = tuple(migrate.DEFAULT_ROLES[key] for key in migrate.PROCESS_ROLE_KEYS)  # All process logins.
_READERS = {"sw_service_r", "sw_helper_r"}  # Only these processes need the drain predicate.


def assert_drain_acl(owner_conn):
    """Check the restored or migrated database's effective function privileges."""
    rows = owner_conn.execute(
        "SELECT p.pronargs, p.prorettype = 'boolean'::regtype, p.prosecdef, pg_get_userbyid(p.proowner), "
        "p.proconfig, p.prokind, p.proretset "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'ctx' AND p.proname = 'production_drain_clear'"
    ).fetchall()
    assert rows == [(0, True, True, "sw_ctx", ["search_path=pg_catalog, pg_temp"], "f", False)]
    for role in _ROLES:
        allowed, grantable = owner_conn.execute(
            "SELECT has_function_privilege(%s, 'ctx.production_drain_clear()', 'EXECUTE'), "
            "has_function_privilege(%s, 'ctx.production_drain_clear()', 'EXECUTE WITH GRANT OPTION')",
            (role, role),
        ).fetchone()
        assert (allowed, grantable) == (role in _READERS, False), role


def _exercise_roles(cluster, database, allowed):
    import psycopg

    for role in _ROLES:
        with psycopg.connect(host=cluster.connect_host, port=cluster.port, dbname=database,
                             user=role, autocommit=True) as conn:
            if role in allowed:
                assert isinstance(conn.execute("SELECT ctx.production_drain_clear()").fetchone()[0], bool)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege) as denied:
                    conn.execute("SELECT ctx.production_drain_clear()")
                assert denied.value.sqlstate == "42501"


def _snapshot(conn):
    history = conn.execute("SELECT * FROM ops.schema_migration ORDER BY version").fetchall()
    state = conn.execute("SELECT * FROM ops.schema_state").fetchall()
    other = conn.execute(
        "SELECT p.oid, r.role, has_function_privilege(r.role::name, p.oid, 'EXECUTE') "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace CROSS JOIN ops.process_role r "
        "WHERE n.nspname IN ('ctx', 'api') AND p.oid <> 'ctx.production_drain_clear()'::regprocedure "
        "ORDER BY p.oid, r.role"
    ).fetchall()
    assert history and state and other
    return history, state, other


def test_fresh_drain_manifest(pg_cluster, pg_template_db):
    with _fresh_owner_db(pg_cluster) as (database, owner):
        assert migrate.run_migrations(owner, pre_dump=False) == migrate.schema_requirement()[0]
        _exercise_roles(pg_cluster, database, _READERS)
        assert_drain_acl(owner)


def test_existing_service_only_drain_manifest_and_repeat(pg_cluster, pg_template_db, monkeypatch):
    manifest = render._load_manifest()
    functions = tuple(
        replace(fn, grantees=("sw_service_r",))
        if (fn.schema, fn.name) == ("ctx", "production_drain_clear") else fn
        for fn in manifest.functions
    )
    baseline = replace(manifest, functions=functions)
    with _fresh_owner_db(pg_cluster) as (database, owner):
        with monkeypatch.context() as patch:
            patch.setattr(render, "_load_manifest", lambda: baseline)
            version = migrate.run_migrations(owner, pre_dump=False)
        assert version == migrate.schema_requirement()[0]
        _exercise_roles(pg_cluster, database, {"sw_service_r"})
        before = _snapshot(owner)
        owner.commit()
        for _ in range(2):
            assert migrate.run_migrations(owner, pre_dump=False) == version
            _exercise_roles(pg_cluster, database, _READERS)
            assert_drain_acl(owner)
            assert _snapshot(owner) == before
            owner.commit()
