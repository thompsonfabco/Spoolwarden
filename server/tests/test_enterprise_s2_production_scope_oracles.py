"""Server wave 2, auth group: production rows do not tell a caller outside their scope that they exist
(RTA-X0187, RTA-X0190). Runs on PostgreSQL against the migrated schema."""
from __future__ import annotations

import re

import pytest

GATEWAY_ENQUEUE = "api.production_gateway_enqueue_command"
GATEWAY_ARGS = (   # the two overloads, by argument types
    "uuid, uuid, text, bigint, uuid, uuid, uuid, uuid, bigint, bigint",
    "uuid, uuid, text, bigint, uuid, uuid, uuid, uuid, bigint, bigint, uuid, boolean",
)


def _definition(owner, signature: str) -> str:
    return owner.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()[0]


@pytest.mark.parametrize("args", GATEWAY_ARGS)
def test_x0187_scope_answers_not_found_before_owner_and_enabled(pg_role_conn, args):
    """The scope check comes first, so a caller out of scope never gets the denied or conflict answer of another
    owner's endpoint or attempt."""
    body = _definition(pg_role_conn("sw_owner", autocommit=True), f"{GATEWAY_ENQUEUE}({args})")
    scope = body.index("production_gateway_scope_match(a.owner_id")
    assert scope < body.index("NOT ep.enabled")
    assert scope < body.index("ep.owner_id IS DISTINCT FROM a.owner_id")
    assert "NOT ctx.production_visible(a.owner_id)" in body   # an attempt of an owner the caller cannot see


@pytest.mark.parametrize("name", ("production_maintenance_complete", "production_maintenance_override"))
def test_x0190_out_of_scope_due_is_not_found(pg_role_conn, name):
    sig = {"production_maintenance_complete": "uuid, jsonb, text",
           "production_maintenance_override": "uuid, text, timestamp with time zone"}[name]
    body = _definition(pg_role_conn("sw_owner", autocommit=True), f"api.{name}({sig})")
    scope_branch = re.search(r"production_scope_match\(v_p_owner[^\n]*\n\s*RETURN '\{\"outcome\":\"(\w+)\"\}'", body)
    assert scope_branch and scope_branch.group(1) == "not_found"
