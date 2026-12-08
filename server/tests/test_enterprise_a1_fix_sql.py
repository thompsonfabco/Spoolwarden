"""A user may always disable its own keys, restricted or not (A1-5): narrowing one's own access is never refused. A
restricted user context (here: must change its password) may disable a key it owns through `api.sa_disable`, and
nothing else: not another account's key, and no key by enterprise.users RW.

Each test names in its docstring what it saw before the change."""
from __future__ import annotations

from test_enterprise_a1_floors_sql import _DISABLE, _USER, _run, _seed_key, _seed_role, _seed_session, _seed_user, _world


def test_a1_5_a_restricted_user_disables_its_own_key_and_nothing_else(pg_role_conn):
    """Before: `ctx.may_disable_service_account` refused every restricted context first, so a user who must change
    its password could not disable its own key."""
    owner, w = _world(pg_role_conn)
    with owner.transaction():
        with owner.cursor() as cur:
            # a restricted holder of enterprise.users RW, with its own key; and the plain owner, now restricted
            _seed_role(cur, "deleg2", {"spools.inventory": 2, "enterprise.users": 2})
            w["rdeleg"] = _seed_user(cur, "rdeleg", "deleg2")
            w["r3"] = _seed_session(cur, w["rdeleg"], aal=3)
            w["k_rdeleg"], _tok = _seed_key(cur, "k-rdeleg", "peer_role", w["rdeleg"])
            cur.execute("UPDATE identity.app_user SET must_change_password = true WHERE id IN (%s, %s)",
                        (w["plain"], w["rdeleg"]))
    svc = pg_role_conn("sw_service_w")
    assert _run(svc, _USER, w["p1"], "SELECT ctx.restricted()") == ("", True)
    assert _run(svc, _USER, w["r3"], "SELECT ctx.restricted()") == ("", True)
    assert _run(svc, _USER, w["p1"], _DISABLE, (w["k_plain"],))[0] == ""            # its own key
    assert _run(svc, _USER, w["p1"], _DISABLE, (w["k_peer"],))[0] == "42501"        # another account's key
    assert _run(svc, _USER, w["r3"], _DISABLE, (w["k_peer"],))[0] == "42501"        # RW does not count, restricted
    assert _run(svc, _USER, w["r3"], _DISABLE, (w["k_rdeleg"],))[0] == ""           # its own key
    with owner.transaction():
        with owner.cursor() as cur:
            cur.execute("SELECT service_account_id FROM identity.service_account_disable")
            assert {r[0] for r in cur.fetchall()} == {w["k_plain"], w["k_rdeleg"]}
