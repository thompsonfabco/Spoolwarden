"""O01: an imported event of a security kind without a hash stays hidden from readers below auditor level."""
from __future__ import annotations

from datetime import datetime, timezone

from spoolwarden.enterprise.store import event_import
from test_enterprise_pg_rls import _seed_policy, _seed_role, _seed_session, _seed_user

WHEN = datetime(2021, 3, 4, 5, 6, 7, tzinfo=timezone.utc)  # time of the imported events


def _file_event(n, kind, hashed=False):
    event = {"id": n, "kind": kind, "severity": "info", "subject": {"type": "user", "id": "u", "name": "Someone"},
             "actor": {"type": "user", "id": "u", "name": "Someone"}, "data": {"ip": "192.0.2.7"}}
    return {**event, "entry_hash": "ab" * 32, "prev_hash": "cd" * 32} if hashed else event


def _seen(conn, token, view):
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (token,))
        assert cur.fetchone()[0]
        cur.execute(f"SELECT id FROM {view} WHERE id < 4 ORDER BY id")
        return [row[0] for row in cur.fetchall()]


def test_pg_an_imported_security_event_without_a_hash_is_for_auditors_only(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    with owner.transaction(), owner.cursor() as cur:  # a plain event, a security one without a hash, one with it
        event_import._ensure_event_month_partition(cur, WHEN, "sw_backup")
        for event in (_file_event(1, "hub.started"), _file_event(2, "auth.login"), _file_event(3, "auth.login", True)):
            event_import._insert_file_event(cur, event, WHEN)
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, "auditor_ro", "Auditor RO", functions={"enterprise.audit": 1})
        _seed_policy(cur, manager_min_aal=1, admin_min_aal=1)
        member, auditor = (_seed_session(cur, _seed_user(cur, username=name, role_id=role), aal=2)[1]
                           for name, role in (("viewer", "viewer"), ("auditor", "auditor_ro")))
    reader = pg_role_conn("sw_service_r")
    assert _seen(reader, member, "v_self.event") == [1]
    assert _seen(reader, member, "v_auditor.event") == []
    assert _seen(reader, auditor, "v_auditor.event") == [1, 2, 3]
