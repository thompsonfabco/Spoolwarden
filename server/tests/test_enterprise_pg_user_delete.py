"""A user can be deleted in every database mode (F114), by the setup page's op, the root function and SCIM.

`identity.app_user`'s foreign keys cascade into `production`, whose statement triggers fire (PostgreSQL 16 and 17) as
the helper even when no row goes; it has no right on that schema, so every delete was refused. PostgreSQL 18 runs them
as the tables' owner, so these tests show the fault on 16 or 17 only; the catalogue check shows it on every version.
"""
import pytest

from moved_store_fixtures import moved_pg  # noqa: F401 - the fixture
from spoolwarden import config, datastore_mode as dm, modules
from spoolwarden.enterprise import scim, service_accounts, users
from spoolwarden.enterprise.store import repos
from test_enterprise_helper_pg import (ADMIN_PW, _call, _mint_sealed_browser, _seed_local_user, _seed_totp,
                                       _set_policy_toggles, pg_helper_env)  # noqa: F401 - the fixture


@pytest.fixture(params=[dm.LEGACY_SPLIT, dm.ENTERPRISE_PG])
def mode(request):
    """The test under each mode that has the database; yields the mode."""
    if request.param == dm.ENTERPRISE_PG:
        request.getfixturevalue("moved_pg")
    assert dm.read_mode().mode == request.param
    return request.param


@pytest.fixture(params=["off", "on"])
def switched(request, pg_helper_env):
    """Every optional module off, or every one on (Enterprise always on)."""
    on = request.param == "on"  # the state of the other modules
    config.save({"modules": {name: on or name == "enterprise" for name in modules.MODULES}})
    return request.param


def _rows(conn, table, column, value):
    return conn.execute(f"SELECT count(*) FROM {table} WHERE {column}=%s", (value,)).fetchone()[0]


def _give_scope(owner, user_id):
    """One project, pool and membership mapping of the user's."""
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(false) ON CONFLICT DO NOTHING")
    owner.execute("INSERT INTO production.scope_domain VALUES('metal','north','project') ON CONFLICT DO NOTHING")
    owner.execute("INSERT INTO production.scope_project_map VALUES(%s,'p','metal','north','project')", (user_id,))
    owner.execute("INSERT INTO production.scope_pool_map VALUES(%s,'p','pool','floor')", (user_id,))
    owner.execute("INSERT INTO production.scope_membership VALUES(%s,'metal','north','project','')", (user_id,))


def _by_page(pg_store, user_id):
    boss = _seed_local_user(pg_store, "boss", ADMIN_PW)
    _, secret, _ = _seed_totp(pg_store, boss)
    _set_policy_toggles(pg_store, multiuser_login=True, rbac=True, local_accounts=True)
    token = _mint_sealed_browser("boss", ADMIN_PW, secret)["token"]
    reply = _call("enterprise_user_op", tok=token, action="delete", user_id=user_id)
    assert reply["ok"], reply


def _by_root(pg_store, user_id):
    users.delete_user(user_id)


def _by_scim(pg_store, user_id):
    assert scim.delete_user_from_scim(user_id)


@pytest.mark.parametrize("delete", [_by_page, _by_root, _by_scim])
@pytest.mark.parametrize("mapped", [False, True], ids=["no-scope-rows", "scope-rows"])
def test_a_user_is_deleted(mode, switched, delete, mapped, pg_helper_env, pg_role_conn):
    with pg_helper_env["helper"].write.helper() as tx:
        if delete is _by_scim:
            gone = repos.users.create_external(
                tx, source="scim", issuer="scim", subject="gone", username="gone", display_name="Gone",
                email="", role_id="operator").id
        else:
            gone = None
    gone = gone or _seed_local_user(pg_helper_env, "gone", ADMIN_PW, "operator")
    owner = pg_role_conn("sw_owner", autocommit=True)
    if mapped:
        _give_scope(owner, gone)
    delete(pg_helper_env, gone)
    assert _rows(owner, "identity.app_user", "id", gone) == 0
    for table, column in (("production.scope_membership", "user_id"), ("production.scope_project_map", "owner_id"),
                          ("production.scope_pool_map", "owner_id"), ("identity.credential", "user_id")):
        assert _rows(owner, table, column, gone) == 0, table


def test_a_delete_advances_the_scope_revision(mode, pg_helper_env, pg_role_conn):
    gone = _seed_local_user(pg_helper_env, "gone", ADMIN_PW, "operator")
    owner = pg_role_conn("sw_owner", autocommit=True)
    _give_scope(owner, gone)
    before = owner.execute("SELECT revision FROM production.scope_deployment").fetchone()[0]
    users.delete_user(gone)
    assert owner.execute("SELECT revision FROM production.scope_deployment").fetchone()[0] > before


def test_the_helper_still_has_no_right_on_the_production_schema(pg_role_conn):
    conn = pg_role_conn("sw_helper_w", autocommit=True)
    assert conn.execute("SELECT has_schema_privilege('production','USAGE')").fetchone() == (False,)
