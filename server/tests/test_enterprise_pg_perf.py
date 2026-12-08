"""Proving tests for PostgreSQL RLS index plans and 20% median overhead budget (§5.7 & §6.1)."""

from __future__ import annotations

import hashlib
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any


def _collect_plan_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    out = [node]
    for child in node.get("Plans") or ():
        out.extend(_collect_plan_nodes(child))
    return out


def _explain_json(cur, query: str, params: tuple[Any, ...] = (), *, analyze: bool = False) -> dict[str, Any]:
    from psycopg import sql

    prefix = sql.SQL("EXPLAIN (ANALYZE, FORMAT JSON) ") if analyze else sql.SQL("EXPLAIN (FORMAT JSON) ")
    cur.execute(prefix + sql.SQL(query), params)
    payload = cur.fetchone()[0]
    return payload[0]


def _seed_perf_dataset(owner_conn) -> dict[str, Any]:
    """Seed a deterministic multi-tenant dataset large enough for index plans and realistic timings."""
    now = datetime.now(timezone.utc)
    doc = "<enterprise version='1'/>"
    doc_sha = hashlib.sha256(doc.encode("utf-8")).digest()

    with owner_conn.transaction():
        with owner_conn.cursor() as cur:
            # Custom manager & auditor roles
            cur.execute(
                "INSERT INTO policy.role (id, name, builtin, device) VALUES "
                "  ('perf_mgr', 'Perf Manager', false, false), "
                "  ('perf_aud', 'Perf Auditor', false, false) "
                "ON CONFLICT (id) DO NOTHING"
            )
            cur.execute(
                "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES "
                "  ('perf_mgr', 'function', 'enterprise.users', 1), "
                "  ('perf_aud', 'function', 'enterprise.audit', 1) "
                "ON CONFLICT (role_id, scope, name) DO UPDATE SET level = EXCLUDED.level"
            )

            # Policy document
            cur.execute(
                "INSERT INTO policy.document ("
                "  actor_type, actor_id, actor_name, reason, document, document_sha256, "
                "  toggles_on, admins_local_only, password_max_age_days, "
                "  browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s, "
                "  sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user, "
                "  manager_min_aal, admin_min_aal, audit_keep_days"
                ") VALUES ("
                "  'cli', 'root', 'root', 'perf', %s, %s, "
                "  ARRAY['multiuser_login'], false, 0, "
                "  1800, 28800, 86400, 604800, "
                "  86400, 604800, 20, 1, 1, 400"
                ")",
                (doc, doc_sha),
            )

            # 200 users: 1 admin, 1 manager, 1 auditor, 197 operators
            cur.execute(
                "INSERT INTO identity.app_user (id, username, display_name, email, source, role_id, active) "
                "SELECT 'usr_perf' || lpad(i::text, 8, '0'), "
                "       'perf_user_' || i::text, "
                "       'Perf User ' || i::text, "
                "       'perf' || i::text || '@example.test', "
                "       'local', "
                "       CASE WHEN i = 1 THEN 'administrator' "
                "            WHEN i = 2 THEN 'perf_mgr' "
                "            WHEN i = 3 THEN 'perf_aud' "
                "            ELSE 'operator' END, "
                "       true "
                "  FROM generate_series(1, 200) AS g(i)"
            )

            # 400 credentials (2 per user)
            cur.execute(
                "INSERT INTO identity.credential (id, user_id, type, state) "
                "SELECT 'cr_pw' || lpad(i::text, 10, '0'), "
                "       'usr_perf' || lpad(i::text, 8, '0'), 'password', 'active' "
                "  FROM generate_series(1, 200) AS g(i)"
            )
            cur.execute(
                "INSERT INTO identity.credential (id, user_id, type, state) "
                "SELECT 'cr_tp' || lpad(i::text, 10, '0'), "
                "       'usr_perf' || lpad(i::text, 8, '0'), 'totp', 'active' "
                "  FROM generate_series(1, 200) AS g(i)"
            )

            # 1,000 sessions (5 per user)
            cur.execute(
                "INSERT INTO auth.session ("
                "  id, token_hash, user_id, kind, client_type, auth_method, amr, aal, "
                "  phishing_resistant, auth_time, created_at, last_seen_at, "
                "  expires_at, abs_expires_at, idle_s, sliding_s"
                ") "
                "SELECT 'ses_p' || lpad(((u - 1) * 5 + s)::text, 10, '0'), "
                "       sha256(sha256(convert_to('perf-tok-' || u::text || '-' || s::text, 'UTF8'))), "
                "       'usr_perf' || lpad(u::text, 8, '0'), "
                "       'browser', 'web', 'local', ARRAY['pwd','otp'], 2, false, "
                "       %s, %s, %s, %s, %s, 1800, 0 "
                "  FROM generate_series(1, 200) AS gu(u) "
                "  CROSS JOIN generate_series(1, 5) AS gs(s)",
                (now, now, now, now + timedelta(hours=4), now + timedelta(hours=8)),
            )

            # 50 service accounts
            cur.execute(
                "INSERT INTO identity.service_account ("
                "  id, name, token_hash, role_id, owner_id, created_by, expires_at, active"
                ") "
                "SELECT 'sa_perf' || lpad(i::text, 8, '0'), "
                "       'perf-sa-' || i::text, "
                "       sha256(sha256(convert_to('perf-sa-tok-' || i::text, 'UTF8'))), "
                "       'operator', 'usr_perf00000001', 'cli', %s, true "
                "  FROM generate_series(1, 50) AS g(i)",
                (now + timedelta(days=30),),
            )

            # 2,000 audit events in the current monthly partition
            cur.execute(
                "INSERT INTO audit.event ("
                "  id, stored_at, at, kind, severity, subject_type, subject_id, subject_name, "
                "  actor_type, actor_id, actor_name, actor_user_id, security, "
                "  chain_version, prev_hash, hash"
                ") "
                "SELECT i, %s, %s, "
                "       CASE WHEN i %% 4 = 0 THEN 'auth.login' ELSE 'spool.weighed' END, "
                "       'info', 'spool', 'sp_' || i::text, 'Spool ' || i::text, "
                "       'user', 'usr_perf' || lpad(((i %% 200) + 1)::text, 8, '0'), 'u', "
                "       'usr_perf' || lpad(((i %% 200) + 1)::text, 8, '0'), "
                "       (i %% 4 = 0), "
                "       2, "
                "       CASE WHEN i %% 4 = 0 THEN sha256(convert_to('prev-' || i::text, 'UTF8')) END, "
                "       CASE WHEN i %% 4 = 0 THEN sha256(convert_to('hash-' || i::text, 'UTF8')) END "
                "  FROM generate_series(1, 2000) AS g(i)",
                (now, now),
            )

            cur.execute("ANALYZE")

    def _tok(u: int, s: int = 1) -> bytes:
        return hashlib.sha256(f"perf-tok-{u}-{s}".encode("utf-8")).digest()

    return {
        "admin_uid": "usr_perf00000001",
        "admin_tok": _tok(1),
        "mgr_uid": "usr_perf00000002",
        "mgr_tok": _tok(2),
        "aud_uid": "usr_perf00000003",
        "aud_tok": _tok(3),
        "member_uid": "usr_perf00000010",
        "member_tok": _tok(10),
        "sa_tok": hashlib.sha256(b"perf-sa-tok-10").digest(),
    }


def test_explain_index_plans_below_security_barrier(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    data = _seed_perf_dataset(owner)

    # Verify Q1, Q6, Q20 direct indexed lookups as sw_owner
    with owner.transaction():
        with owner.cursor() as cur:
            # The named indexes must be usable for these lookups; on a 50-row table the planner may rightly
            # prefer a one-page sequential scan, so it is asked for the index path.
            cur.execute("SET LOCAL enable_seqscan = off")
            plan_q1 = _explain_json(cur, "SELECT id FROM auth.session WHERE token_hash = %s", (data["member_tok"],))
            nodes_q1 = _collect_plan_nodes(plan_q1["Plan"])
            assert any(n.get("Index Name") == "session_token_hash_uq" for n in nodes_q1)

            plan_q6 = _explain_json(cur, "SELECT id FROM identity.app_user WHERE username_key = %s", ("perf_user_10",))
            nodes_q6 = _collect_plan_nodes(plan_q6["Plan"])
            assert any(n.get("Index Name") == "app_user_username_key_uq" for n in nodes_q6)

            plan_q20 = _explain_json(cur, "SELECT id FROM identity.service_account WHERE token_hash = %s", (data["sa_tok"],))
            nodes_q20 = _collect_plan_nodes(plan_q20["Plan"])
            assert any(n.get("Index Name") == "service_account_token_hash_uq" for n in nodes_q20)

    # Verify view queries under sw_service_r keep indexes usable below security_barrier (§5.7)
    svc_r = pg_role_conn("sw_service_r")
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (data["member_tok"],))
            assert cur.fetchone() == (data["member_uid"],)

            # Q2: v_self.session must use index on auth.session (no Seq Scan)
            plan_self_ses = _explain_json(cur, "SELECT id FROM v_self.session")
            nodes = _collect_plan_nodes(plan_self_ses["Plan"])
            assert not any(
                n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == "session"
                for n in nodes
            ), f"Unexpected Seq Scan on auth.session in v_self.session: {nodes}"

            # Q9: v_self.credential must use index on identity.credential (no Seq Scan)
            plan_self_cred = _explain_json(cur, "SELECT id FROM v_self.credential")
            nodes = _collect_plan_nodes(plan_self_cred["Plan"])
            assert not any(
                n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == "credential"
                for n in nodes
            ), f"Unexpected Seq Scan on identity.credential in v_self.credential: {nodes}"

            # Q25: v_auditor.event range scan uses event_id_ix under auditor context
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (data["aud_tok"],))
            assert cur.fetchone() == (data["aud_uid"],)
            plan_aud_ev = _explain_json(cur, "SELECT id FROM v_auditor.event WHERE id > %s ORDER BY id LIMIT 50", (1900,))
            nodes = _collect_plan_nodes(plan_aud_ev["Plan"])
            assert any(
                n.get("Node Type") in ("Index Scan", "Index Only Scan", "Bitmap Index Scan")
                for n in nodes
            ), f"Expected index scan on v_auditor.event: {nodes}"

            # v_self.event (WHERE NOT security) pages by id on an index below the barrier, no Seq Scan
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (data["member_tok"],))
            assert cur.fetchone() == (data["member_uid"],)
            plan_self_ev = _explain_json(cur, "SELECT id FROM v_self.event WHERE id > %s ORDER BY id LIMIT 500", (500,))
            nodes = _collect_plan_nodes(plan_self_ev["Plan"])
            assert any(
                n.get("Node Type") in ("Index Scan", "Index Only Scan", "Bitmap Index Scan")
                for n in nodes
            ), f"Expected index scan on v_self.event: {nodes}"
            assert not any(
                n.get("Node Type") == "Seq Scan" and str(n.get("Relation Name") or "").startswith("event")
                for n in nodes
            ), f"Unexpected Seq Scan on audit.event in v_self.event: {nodes}"

            # A feed page stops at its limit in both event views: the partitions' id indexes are merged in order below
            # the barrier, never every event past the cursor read and sorted (at 300,000 events that sort took 200 ms
            # a page)
            for tok, view in ((data["member_tok"], "v_self.event"), (data["aud_tok"], "v_auditor.event")):
                cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok,))
                assert cur.fetchone() is not None
                plan = _explain_json(cur, f"SELECT id FROM {view} WHERE id > %s ORDER BY id LIMIT 500", (500,),
                                     analyze=True)
                nodes = _collect_plan_nodes(plan["Plan"])
                assert not any(n.get("Node Type") in ("Sort", "Incremental Sort") for n in nodes),                     f"{view} sorts the whole feed for one page: {nodes}"
                scans = [n for n in nodes if str(n.get("Relation Name") or "").startswith("event_")]
                read = sum(int(n.get("Actual Rows") or 0) * int(n.get("Actual Loops") or 1) for n in scans)
                assert read <= 500 + len(scans), f"{view}: {read} events read for a 500-event page: {nodes}"

            # Manager query evaluates ctx.visible_users once via InitPlan / Hash Semi Join
            cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (data["mgr_tok"],))
            assert cur.fetchone() == (data["mgr_uid"],)
            plan_mgr = _explain_json(cur, "SELECT id FROM v_manager.session")
            nodes = _collect_plan_nodes(plan_mgr["Plan"])
            assert any(
                n.get("Parent Relationship") == "InitPlan"
                or n.get("Join Type") == "Semi"
                or n.get("Node Type") in ("Hash Join", "Hash")
                for n in nodes
            ), f"Expected InitPlan or hashed semi-join in v_manager.session: {nodes}"


# the partitioned event-feed reads (500-row pages of audit.event) and their floor; the other reads keep 0.5 ms
EVENT_FEED_READS = frozenset({"v_auditor.event_feed", "v_auditor.event_feed_as_admin", "v_self.event_feed"})
EVENT_FEED_FLOOR_MS = 1.0
OTHER_READ_FLOOR_MS = 0.5


def test_rls_overhead_within_20_percent_median_on_hottest_reads(pg_role_conn):
    owner = pg_role_conn("sw_owner")
    data = _seed_perf_dataset(owner)
    svc_r = pg_role_conn("sw_service_r")

    # The 10 hottest reads paired as: (name, context_tok, baseline_sql, rls_sql, params)
    # Larger result scans keep execution time well above timer granularity so overhead is measured accurately.
    hot_reads: list[tuple[str, bytes, str, str, tuple[Any, ...]]] = [
        (
            "v_admin.session_all",
            data["admin_tok"],
            "SELECT id, user_id, kind, auth_method, aal FROM auth.session",
            "SELECT id, user_id, kind, auth_method, aal FROM v_admin.session",
            (),
        ),
        (
            "v_manager.session_all",
            data["mgr_tok"],
            "SELECT s.id, s.user_id FROM auth.session s "
            "JOIN identity.app_user u ON u.id = s.user_id "
            "JOIN policy.role r ON r.id = u.role_id WHERE NOT r.admin_class",
            "SELECT id, user_id FROM v_manager.session",
            (),
        ),
        (
            "v_admin.app_user_all",
            data["admin_tok"],
            "SELECT id, username, role_id, active FROM identity.app_user",
            "SELECT id, username, role_id, active FROM v_admin.app_user",
            (),
        ),
        (
            "v_manager.app_user_all",
            data["mgr_tok"],
            "SELECT u.id, u.username FROM identity.app_user u "
            "JOIN policy.role r ON r.id = u.role_id WHERE NOT r.admin_class",
            "SELECT id, username FROM v_manager.app_user",
            (),
        ),
        (
            "v_admin.credential_all",
            data["admin_tok"],
            "SELECT id, user_id, type, state FROM identity.credential",
            "SELECT id, user_id, type, state FROM v_admin.credential",
            (),
        ),
        (
            "v_auditor.event_feed",
            data["aud_tok"],
            "SELECT id, kind, severity, actor_user_id FROM audit.event WHERE id > %s ORDER BY id LIMIT 500",
            "SELECT id, kind, severity, actor_user_id FROM v_auditor.event WHERE id > %s ORDER BY id LIMIT 500",
            (500,),
        ),
        (
            # Revision 5 section 5.4: events have self and auditor views only; an administrator reads them there.
            "v_auditor.event_feed_as_admin",
            data["admin_tok"],
            "SELECT id, kind, severity, actor_user_id FROM audit.event WHERE id > %s ORDER BY id LIMIT 500",
            "SELECT id, kind, severity, actor_user_id FROM v_auditor.event WHERE id > %s ORDER BY id LIMIT 500",
            (500,),
        ),
        (
            "v_self.event_feed",
            data["member_tok"],
            "SELECT id, kind, severity FROM audit.event WHERE NOT security AND id > 500 ORDER BY id LIMIT 500",
            "SELECT id, kind, severity FROM v_self.event WHERE id > 500 ORDER BY id LIMIT 500",
            (),
        ),
        (
            "v_admin.service_account_all",
            data["admin_tok"],
            "SELECT id, name, role_id, active FROM identity.service_account",
            "SELECT id, name, role_id, active FROM v_admin.service_account",
            (),
        ),
        (
            "v_self.session_own",
            data["member_tok"],
            "SELECT id, kind, aal FROM auth.session WHERE user_id = %s",
            "SELECT id, kind, aal FROM v_self.session",
            (data["member_uid"],),
        ),
    ]

    overhead_ratios: list[float] = []
    warmup = 3
    samples = 11

    for name, tok, base_sql, rls_sql, base_params in hot_reads:
        rls_params = base_params if "%s" in rls_sql else ()

        base_times: list[float] = []
        with owner.transaction():
            with owner.cursor() as cur:
                for i in range(warmup + samples):
                    plan = _explain_json(cur, base_sql, base_params, analyze=True)
                    if i >= warmup:
                        base_times.append(float(plan["Execution Time"]))

        rls_times: list[float] = []
        with svc_r.transaction():
            with svc_r.cursor() as cur:
                cur.execute("SELECT user_id FROM ctx.begin_user(%s)", (tok,))
                assert cur.fetchone() is not None
                for i in range(warmup + samples):
                    plan = _explain_json(cur, rls_sql, rls_params, analyze=True)
                    if i >= warmup:
                        rls_times.append(float(plan["Execution Time"]))

        base_med = statistics.median(base_times)
        rls_med = statistics.median(rls_times)
        # Revision 5 section 5.7: a partitioned event-feed read may take 20% or 1 ms per 500-row page, whichever is
        # larger; every other read 20% or 0.5 ms. The ratio is the overhead over that limit (1.0 = at the limit).
        floor_ms = EVENT_FEED_FLOOR_MS if name in EVENT_FEED_READS else OTHER_READ_FLOOR_MS
        allowed_ms = max(0.20 * base_med, floor_ms)
        overhead_ratios.append((rls_med - base_med) / allowed_ms)

    median_overhead = statistics.median(overhead_ratios)
    assert median_overhead <= 1.0, (
        f"Median RLS overhead {median_overhead:.3f} of its limit exceeded the budget (20%, or 1 ms per 500-row "
        f"event-feed page / 0.5 ms); per-query ratios: "
        f"{list(zip([h[0] for h in hot_reads], [round(r, 3) for r in overhead_ratios]))}"
    )

    # Also prove ctx.begin_user itself stays fast (< 5 ms median server execution time)
    begin_times: list[float] = []
    with svc_r.transaction():
        with svc_r.cursor() as cur:
            for i in range(warmup + samples):
                plan = _explain_json(cur, "SELECT * FROM ctx.begin_user(%s)", (data["member_tok"],), analyze=True)
                if i >= warmup:
                    begin_times.append(float(plan["Execution Time"]))
    assert statistics.median(begin_times) < 5.0
