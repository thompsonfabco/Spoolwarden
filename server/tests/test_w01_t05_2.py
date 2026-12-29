"""T05-2: the role matrix is checked against the database's table and column rights (AT05-2)."""
from __future__ import annotations

import dataclasses

import pytest

from spoolwarden.enterprise.store import render
from spoolwarden.enterprise.store.render.manifests import RoleCheckError, _load_manifest, _parse_ops
from spoolwarden.enterprise.store.render.rls_policies import _PolicyRecorder, _render_direct_access_policies
from spoolwarden.enterprise.store.render.roles import _resolve_roles

# one change made behind the manifest's back, and the only line the matrix must then report
CHANGES = {
    "extra_table_right": ("GRANT DELETE ON devices.reader_token_counter TO sw_web_r",
                          "extra right: sw_web_r DELETE on devices.reader_token_counter"),
    "extra_public_right": ("GRANT SELECT ON ops.sealed_secret TO PUBLIC",
                           "extra right: PUBLIC SELECT on ops.sealed_secret"),
    "removed_table_right": ("REVOKE INSERT ON intake.history_record FROM sw_service_w",
                            "missing right: sw_service_w INSERT on intake.history_record"),
    "extra_column_right": ("GRANT UPDATE (token) ON inventory.write_gate TO sw_inventory_w",
                           "extra right: sw_inventory_w UPDATE (token) on inventory.write_gate"),
    "removed_column_right": ("REVOKE UPDATE (state) ON inventory.write_gate FROM sw_inventory_w",
                             "missing right: sw_inventory_w UPDATE (state) on inventory.write_gate"),
    "bypass_rls": ("ALTER ROLE sw_web_r BYPASSRLS", "role sw_web_r is superuser or bypasses RLS"),
}


def _mismatches_after(pg_role_conn, statement: str) -> list[str]:
    """The matrix's report, as the owner, after `statement` by the superuser; both are rolled back."""
    conn = pg_role_conn("postgres", autocommit=True)
    with conn.transaction(force_rollback=True):
        conn.execute(statement)
        conn.execute("SET LOCAL ROLE sw_owner")
        return render.privilege_mismatches(conn)


def test_pg_a_rendered_database_matches_the_matrix(pg_role_conn):
    assert render.privilege_mismatches(pg_role_conn("sw_owner")) == []


@pytest.mark.parametrize("change", CHANGES)
def test_pg_a_right_changed_behind_the_manifest_is_reported(pg_role_conn, change):
    statement, line = CHANGES[change]
    assert _mismatches_after(pg_role_conn, statement) == [line]


def test_pg_a_changed_table_owner_is_reported(pg_role_conn):
    found = _mismatches_after(pg_role_conn, "ALTER TABLE ops.sealed_secret OWNER TO postgres")
    assert "table ops.sealed_secret is owned by postgres, not sw_owner" in found


def test_pg_the_migration_gate_refuses_an_extra_right(pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(force_rollback=True):
        owner.execute("GRANT DELETE ON devices.reader_token_counter TO sw_web_r")
        with pytest.raises(RoleCheckError, match="extra right: sw_web_r DELETE on devices.reader_token_counter"):
            render.check_rls_gate(owner)


def test_pg_a_write_without_a_declared_select_is_refused(pg_role_conn):
    from psycopg import sql

    manifest = _load_manifest()
    tbl = manifest.tables[("inventory", "write_gate")]
    writes = tuple(dataclasses.replace(w, ops=_parse_ops("update")) if w.role == "helper_w" else w for w in tbl.writes)
    with pg_role_conn("sw_owner").cursor() as cur:
        roles = _resolve_roles(cur, manifest)
        with pytest.raises(RoleCheckError, match="declares no select"):
            _render_direct_access_policies(
                _PolicyRecorder(cur), sql, dataclasses.replace(tbl, writes=writes), roles, {}, sql.SQL("true"), set(),
                additive=False,
            )


def test_pg_the_web_unit_has_no_right_on_what_it_asks_the_hub_for(pg_role_conn):
    with pg_role_conn("sw_owner").cursor() as cur:
        for table in ("delivery.push_subscription", "devices.connector_client", "devices.connector_token",
                      "intake.failed_read", "intake.failed_read_photo"):
            cur.execute("SELECT has_table_privilege('sw_web_r', %s, 'SELECT')", (table,))
            assert cur.fetchone()[0] is False, table
        cur.execute("SELECT qual FROM pg_catalog.pg_policies WHERE policyname = 'sealed_secret_web'")
        qual = cur.fetchone()[0]
    assert "O17" in qual and "O16" not in qual and "C29" not in qual
