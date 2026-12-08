"""The audit trail in SQL: a clear by another writer leaves a condition the root helper raised (RG-035), ids and storage
times advance together (RG-037), a user records its own revocation note (RG-052), the RLS gate compares policy
expressions (RG-053), and newest-first event reads walk the id index (RG-040)."""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden.enterprise.store import render
from spoolwarden.enterprise.store.errors import RoleCheckError

APPEND = "SELECT api.event_append(NULL, %s, %s, %s, %s, %s, NULL, '{}'::text[], '{}'::text[], NULL)"


@pytest.fixture(autouse=True)
def _lead_columns(pg_role_conn):
    """The two 0001_base.sql columns and the sw_api column grant this build relies on, added here when the database
    was made without them (they are listed for the lead; a database made with them is left as it is)."""
    with pg_role_conn("postgres", autocommit=True) as su:
        su.execute("ALTER TABLE audit.condition ADD COLUMN IF NOT EXISTS raised_by name NOT NULL DEFAULT session_user")
        su.execute("ALTER TABLE audit.chain_head ADD COLUMN IF NOT EXISTS last_stored_at timestamptz")
        su.execute("GRANT SELECT (key, raised_by) ON audit.condition TO sw_api")


def _append(conn, kind: str, *, cond: tuple[str, str] | None = None, severity: str = "warn") -> int:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(APPEND, (kind, severity, ["hub", "check", "check"], ["hub", "", ""],
                                 list(cond) if cond else None))
            return int(cur.fetchone()[0])


def _condition(su, key: str):
    with su.cursor() as cur:
        cur.execute("SELECT state, raised_by::text FROM audit.condition WHERE key = %s", (key,))
        return cur.fetchone()


def _event_state(su, event_id: int) -> str | None:
    with su.cursor() as cur:
        cur.execute("SELECT condition_state FROM audit.event WHERE id = %s", (event_id,))
        return cur.fetchone()[0]


# ---------------------------------------------------------------- RG-035

def test_a_service_clear_of_a_condition_the_helper_raised_is_refused_and_the_condition_stays(pg_role_conn):
    """B-103: check.ok has writer `any`, so the service cleared a check.failed root raised. The service's clear is
    now stored as clear_refused and the condition stays raised; the helper's own clear still clears it."""
    helper = pg_role_conn("sw_helper_w")
    svc = pg_role_conn("sw_service_w")
    su = pg_role_conn("postgres", autocommit=True)

    _append(helper, "check.failed", cond=("check:db", "raised"))
    assert _condition(su, "check:db") == ("raised", "sw_helper_w")

    refused = _append(svc, "check.ok", cond=("check:db", "cleared"), severity="info")
    assert _condition(su, "check:db") == ("raised", "sw_helper_w"), "the service cleared a condition root raised"
    assert _event_state(su, refused) == "clear_refused"

    # condition.cleared (any key, clearing only) is refused the same way
    _append(svc, "condition.cleared", cond=("check:db", "cleared"), severity="info")
    assert _condition(su, "check:db") == ("raised", "sw_helper_w")

    # a service raise of the same key keeps the helper as its raiser, so a later service clear is still refused
    _append(svc, "check.failed", cond=("check:db", "raised"))
    assert _condition(su, "check:db") == ("raised", "sw_helper_w")
    _append(svc, "check.ok", cond=("check:db", "cleared"), severity="info")
    assert _condition(su, "check:db") is not None

    cleared = _append(helper, "check.ok", cond=("check:db", "cleared"), severity="info")
    assert _condition(su, "check:db") is None
    assert _event_state(su, cleared) == "cleared"


def test_a_condition_the_service_raised_is_still_cleared_by_the_service(pg_role_conn):
    svc = pg_role_conn("sw_service_w")
    su = pg_role_conn("postgres", autocommit=True)
    _append(svc, "check.failed", cond=("check:disk", "raised"))
    assert _condition(su, "check:disk") == ("raised", "sw_service_w")
    cleared = _append(svc, "check.ok", cond=("check:disk", "cleared"), severity="info")
    assert _condition(su, "check:disk") is None
    assert _event_state(su, cleared) == "cleared"


# ---------------------------------------------------------------- RG-037

def test_a_later_id_is_never_stored_before_an_earlier_one(pg_role_conn):
    """B-166: stored_at was the transaction's start and the id was taken later, so a transaction that began before
    another one's append got the higher id with the older time (across a month end: the older partition), and an
    honest prune then broke verify_chain. The append now stores max(clock_timestamp(), the head's last stored_at)."""
    slow = pg_role_conn("sw_service_w")
    fast = pg_role_conn("sw_service_w")
    su = pg_role_conn("postgres", autocommit=True)
    with slow.transaction():
        with slow.cursor() as cur:
            cur.execute("SELECT now()")                                  # the slow transaction has begun
            first = _append(fast, "spool.moved", severity="info")       # another one appends and commits meanwhile
            cur.execute(APPEND, ("spool.moved", "info", ["spool", "1", ""], ["device", "d1", ""], None))
            second = int(cur.fetchone()[0])
    assert second > first
    with su.cursor() as cur:
        cur.execute("SELECT id, stored_at FROM audit.event WHERE id IN (%s, %s) ORDER BY id", (first, second))
        (_, t_first), (_, t_second) = cur.fetchall()
        assert t_second >= t_first, "the higher id was stored with the older time"
        cur.execute("SELECT last_stored_at FROM audit.chain_head")
        assert cur.fetchone()[0] == t_second


# ---------------------------------------------------------------- RG-052

def _sha256(val: bytes) -> bytes:
    return hashlib.sha256(val).digest()


def _member_with_session(su) -> tuple[str, bytes, str]:
    """A member account (an everyday role, nothing administrator-class) with a live browser session, and a peer."""
    now = datetime.now(timezone.utc)
    with su.cursor() as cur:
        cur.execute("INSERT INTO policy.role (id, name, builtin, device) VALUES ('member_c2r', 'member_c2r', false, false)")
        cur.execute("INSERT INTO policy.role_grant (role_id, scope, name, level) "
                    "VALUES ('member_c2r', 'function', 'spools.inventory', 2)")
        ids = []
        for name in ("mem_c2r", "peer_c2r"):
            cur.execute("INSERT INTO identity.app_user (username, display_name, email, source, role_id, active) "
                        "VALUES (%s, %s, %s, 'local', 'member_c2r', true) RETURNING id",
                        (name, name, f"{name}@example.test"))
            ids.append(str(cur.fetchone()[0]))
        presented = secrets.token_bytes(32)
        cur.execute(
            "INSERT INTO auth.session (token_hash, user_id, kind, client_type, auth_method, amr, aal, "
            "  phishing_resistant, auth_time, expires_at, abs_expires_at, idle_s, sliding_s) "
            "VALUES (%s, %s, 'browser', 'web', 'local', %s, 1, false, %s, %s, %s, 1800, 0)",
            (_sha256(presented), ids[0], ["pwd"], now, now + timedelta(hours=1), now + timedelta(hours=8)),
        )
    return ids[0], presented, ids[1]


def _as_user(conn, tok: bytes, stmt: str, params=()) -> str:
    """'' when `stmt` runs in `tok`'s user context on `conn`, else its SQLSTATE."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok,))
            assert cur.fetchone() is not None
            try:
                with conn.transaction():
                    cur.execute(stmt, params)
                    return ""
            except Exception as exc:  # noqa: BLE001
                return str(getattr(exc, "sqlstate", "") or "?")


def test_a_member_records_the_revocation_note_of_its_own_account(pg_role_conn):
    """B-175: api.revocation_note allows the caller's own account, but the table's insert policy wanted manager level
    on enterprise.users, so a member's own revoke-all note was refused (42501). The policy now allows the own account."""
    su = pg_role_conn("postgres", autocommit=True)
    me, tok, peer = _member_with_session(su)
    with su.cursor() as cur:            # an older note of its own: the new one takes the ON CONFLICT update
        cur.execute("INSERT INTO auth.session_revocation (subject, at) VALUES (%s, now() - interval '2 hours')", (me,))
    svc = pg_role_conn("sw_service_w")
    note = "SELECT api.revocation_note(%s)"
    assert _as_user(svc, tok, note, (peer,)) == "42501"                 # another account stays refused
    assert _as_user(svc, tok, note, (me,)) == ""                        # last: the note ends its own sessions
    with su.cursor() as cur:
        cur.execute("SELECT subject, at > now() - interval '1 minute' FROM auth.session_revocation")
        assert dict(cur.fetchall()) == {me: True}


# ---------------------------------------------------------------- RG-053

def test_the_rls_gate_refuses_a_policy_whose_expression_was_changed_under_its_own_name(pg_role_conn):
    """B-176: the gate compared policy names only, so a policy widened by hand under its own name passed."""
    owner = pg_role_conn("sw_owner")
    render.check_rls_gate(owner)                                        # the rendered database passes
    owner.rollback()
    su = pg_role_conn("postgres", autocommit=True)
    su.execute("ALTER POLICY session_revocation_api_insert ON auth.session_revocation WITH CHECK (true)")
    with pytest.raises(RoleCheckError, match="session_revocation_api_insert on auth.session_revocation differs"):
        render.check_rls_gate(owner)
    owner.rollback()
    su.execute("ALTER POLICY session_revocation_api_insert ON auth.session_revocation TO public")
    with pytest.raises(RoleCheckError, match="session_revocation_api_insert on auth.session_revocation differs"):
        render.check_rls_gate(owner)
    owner.rollback()
    # nothing of the gate's probe stays behind
    with su.cursor() as cur:
        cur.execute("SELECT count(*) FROM pg_policies WHERE policyname = 'sw_rls_gate_probe'")
        assert cur.fetchone()[0] == 0


# ---------------------------------------------------------------- RG-040

NEWEST = "event_newest"                 # render.EVENT_NEWEST_VIEW
_SORT_NODE = re.compile(r"^\s*(->\s+)?(Incremental )?Sort\s+\(", re.M)     # a Sort node, not a Merge Append's Sort Key


@pytest.mark.parametrize("schema", ["v_auditor", "v_self"])
@pytest.mark.parametrize("order", ["ASC", "DESC"])
def test_event_pages_walk_the_id_index_in_either_direction(pg_role_conn, schema, order):
    """B-169: the event views carry ORDER BY id (a security-barrier view is planned on its own), so a newest-first page
    (ORDER BY id DESC LIMIT n) sorted every visible event. A newest-first page now reads the companion view ordered
    newest first; a page in either direction walks the partitions' id indexes and stops at n rows."""
    reader = pg_role_conn("sw_service_r")
    with reader.transaction():
        with reader.cursor() as cur:
            view = f"{schema}.event"
            if order == "DESC":             # the newest-first relation, where there is one
                cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{schema}.{NEWEST}",))
                view = f"{schema}.{NEWEST}" if cur.fetchone()[0] else view
            cur.execute("SET LOCAL enable_sort = off")          # a sort only where no index order exists
            cur.execute(f"EXPLAIN SELECT id FROM {view} WHERE id < 1000000 ORDER BY id {order} LIMIT 5")
            plan = "\n".join(r[0] for r in cur.fetchall())
    assert not _SORT_NODE.search(plan), plan


def test_the_newest_first_view_has_the_event_views_rows_columns_and_readers(pg_role_conn):
    su = pg_role_conn("postgres", autocommit=True)
    with su.cursor() as cur:
        for schema in ("v_auditor", "v_self"):
            newest = f"{schema}.{NEWEST}"
            cur.execute("SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                        "ORDER BY attnum", (f"{schema}.event",))
            cols = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
                        "ORDER BY attnum", (newest,))
            assert [r[0] for r in cur.fetchall()] == cols
            for role in ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r"):
                cur.execute("SELECT has_table_privilege(%s, %s, 'SELECT'), has_table_privilege(%s, %s, 'SELECT')",
                            (role, f"{schema}.event", role, newest))
                plain, desc = cur.fetchone()
                assert plain == desc, (schema, role)
            cur.execute("SELECT pg_get_viewdef(%s::regclass)", (newest,))
            newest_def = cur.fetchone()[0]
            cur.execute("SELECT pg_get_viewdef(%s::regclass)", (f"{schema}.event",))
            assert newest_def.replace("ORDER BY id DESC", "ORDER BY id") == cur.fetchone()[0]
