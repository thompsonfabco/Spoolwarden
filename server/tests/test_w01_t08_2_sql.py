"""T08-2 and the restore drill on a real PostgreSQL: the statements that are composed or chosen at run time, which the
stand-in cursors of the other T08-2 files cannot prove."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from test_enterprise_pg_backup_restore import _conninfo, _release, _seed_local_user, _seed_policy

from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.errors import RoleCheckError
from spoolwarden.enterprise.store.restore import journal, key_check, pg_dump_restore, steps, target

_EMPTIED = ("delivery.push_subscription", "policy.config_secret", "ops.acme_account", "ops.sealed_secret")  # by the restore


def _rows(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_a_restore_without_the_sealed_secrets_empties_each_of_their_tables(pg_db, pg_role_conn):
    conn = pg_role_conn("postgres")
    _seed_policy(conn, toggles_on=["multiuser_login", "local_accounts"])
    conn.execute("INSERT INTO delivery.push_subscription (endpoint_sha256) VALUES (%s)", ("a" * 64,))
    conn.execute("INSERT INTO policy.config_secret (name, value_enc, updated_by) "
                 "VALUES ('ca_bundle', 'enc:v1:QUJD', 'test')")
    conn.execute("INSERT INTO ops.acme_account (directory_url, key_enc) VALUES ('https://ca.example', 'enc:v1:QUJD')")
    conn.execute("INSERT INTO ops.sealed_secret (store, value_enc, updated_by) VALUES ('O16', 'enc:v1:QUJD', 'test')")
    conn.commit()
    assert [_rows(conn, table) for table in _EMPTIED] == [1, 1, 1, 1]
    conn.commit()

    with key_check.without_sealed_secrets():
        key_check.check_key_opens(conn, SimpleNamespace())

    assert [_rows(conn, table) for table in _EMPTIED] == [0, 0, 0, 0]


def test_a_loaded_database_is_proved_by_the_count_of_each_table(pg_db, pg_role_conn):
    conn = pg_role_conn("postgres")
    _seed_policy(conn, toggles_on=["multiuser_login", "local_accounts"])
    for number in (1, 2, 3):
        _seed_local_user(conn, user_id=f"usr_{number}", username=f"user{number}")
    loaded = {"identity.app_user", "ops.sealed_secret"}
    with conn.transaction(), conn.cursor() as cur:
        migrations = pg_dump_restore._query_dump_origin(cur)[0]
        digests = {name: pg_dump_restore.table_digest(cur, *name.split(".")) for name in sorted(loaded)}
    conn.commit()
    counts = {"identity.app_user": 3, "ops.sealed_secret": 0}   # rows of each loaded table
    manifest = SimpleNamespace(row_counts=counts, table_digests=digests, migrations=migrations)

    target.prove(conn, manifest, loaded)

    manifest.row_counts = {**counts, "identity.app_user": 2}
    with pytest.raises(journal.Refused, match="identity.app_user") as refused:
        target.prove(conn, manifest, loaded)
    assert refused.value.code == "contents"


def test_a_drill_without_a_restore_run_accepts_any_audit_event(pg_cluster, pg_db, pg_role_conn):
    conn = pg_role_conn("sw_owner")
    _seed_policy(conn, toggles_on=["multiuser_login", "local_accounts"])
    assert _rows(conn, "audit.event") == 0
    conn.commit()
    ci = _conninfo(pg_cluster, pg_db)
    with pytest.raises(RoleCheckError, match="missing events"):
        restore.verify_drill_rls_samples(ci, restore_event=False)
    with conn.transaction(), conn.cursor() as cur:
        steps._append_owner_security_event(cur, kind="enterprise.sso_changed", severity="high",
                                           subject=("database", "drill", "enterprise"),
                                           actor=("cli", "restore", "restore"), values={"change": "test"})
    _release(conn)

    assert restore.verify_drill_rls_samples(ci, restore_event=False) == 5
    with pytest.raises(RoleCheckError, match="missing audit.restored"):
        restore.verify_drill_rls_samples(ci)
