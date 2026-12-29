"""The Enterprise policy save can raise the retention of audit records above `events.keep_days`, up to the product's
limit (F104), through the root helper the page and the API use."""
from __future__ import annotations

import pytest

from spoolwarden import config
from spoolwarden.enterprise import policy, users
from spoolwarden.enterprise.store.health import pg_checks
from test_enterprise_c2_b_helper import ADMIN_PW, CODE, _call, _multiuser, _sealed, enterprise_env  # noqa: F401


@pytest.fixture
def admin():
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    return _sealed("boss", ADMIN_PW)


def _save(admin, days):
    return _call("enterprise_policy_set", admin, code=CODE, siem={"retention_days": days})


def _kept(pg_role_conn) -> int:
    with pg_role_conn("sw_owner") as conn, conn.cursor() as cur:
        return pg_checks._effective_db_audit_keep_days(cur)


def test_a_saved_retention_can_be_raised_and_lowered_again(admin, pg_role_conn):
    assert config.keep_days(config.load()) == 400
    for days, kept in ((365, 365), (1000, 1000), (3650, 3650), (500, 500), (0, 400)):
        reply = _save(admin, days)
        assert reply.get("ok") is True, reply
        assert _kept(pg_role_conn) == kept, days
        assert policy.load_policy()["siem"]["retention_days"] == days


@pytest.mark.parametrize("days", [364, 3651])
def test_outside_the_limit_is_refused_and_nothing_is_saved(admin, pg_role_conn, days):
    assert _save(admin, 1000).get("ok") is True
    reply = _save(admin, days)
    assert reply.get("ok") is False and "between 365 and 3650" in reply["error"], reply
    assert _kept(pg_role_conn) == 1000
