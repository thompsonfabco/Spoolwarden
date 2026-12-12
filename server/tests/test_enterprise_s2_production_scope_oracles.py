"""Server wave 2, auth group: a due maintenance row out of the caller's scope is not told apart from an unknown one
(RTA-X0190). Runs on PostgreSQL against the migrated schema."""
from __future__ import annotations

import re

import pytest


def _definition(owner, signature: str) -> str:
    return owner.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()[0]


@pytest.mark.parametrize("name", ("production_maintenance_complete", "production_maintenance_override"))
def test_x0190_out_of_scope_due_is_not_found(pg_role_conn, name):
    sig = {"production_maintenance_complete": "uuid, jsonb, text",
           "production_maintenance_override": "uuid, text, timestamp with time zone"}[name]
    body = _definition(pg_role_conn("sw_owner", autocommit=True), f"api.{name}({sig})")
    scope_branch = re.search(r"production_scope_match\(v_p_owner[^\n]*\n\s*RETURN '\{\"outcome\":\"(\w+)\"\}'", body)
    assert scope_branch and scope_branch.group(1) == "not_found"
