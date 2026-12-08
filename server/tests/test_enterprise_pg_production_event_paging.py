"""Bounded work and private continuation across sparse production event histories."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.repos import production
from test_enterprise_pg_production import _record
from test_print_management_ownership import _login


def test_sparse_poll_restarts_after_empty_pages_with_index_bounded_work(pg_role_conn, pg_store):
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, raw = _login(cur, "event-page-reader", "operator")
    token = hashlib.sha256(raw.encode()).digest()
    reader = pg_role_conn("postgres", autocommit=True)
    reader.execute("LOAD 'auto_explain'")
    for setting in ("log_analyze=on", "log_nested_statements=on", "log_format=json", "log_level=notice"):
        reader.execute("SET auto_explain." + setting)
    reader.execute("SET SESSION AUTHORIZATION sw_service_r")
    plans = []

    def notice(diag):
        message = diag.message_primary or ""
        if "plan:" in message:
            plan = json.loads(message.split("plan:", 1)[1].strip())
            if "FROM production.private_event e" in plan.get("Query Text", ""):
                plans.append(plan["Plan"])

    reader.add_notice_handler(notice)

    def poll(cursor):
        with reader.transaction(), reader.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (token,))
            return production.event_page(SimpleNamespace(cur=cur), cursor, 1)

    stationary = poll(None)
    another = poll(stationary["cursor"])
    assert stationary["events"] == another["events"] == []
    assert stationary["cursor"] != another["cursor"]
    # The test-only superuser enables logging in this connection; every measured page runs as service_r.
    reader.execute("RESET SESSION AUTHORIZATION")
    reader.execute("SET auto_explain.log_min_duration=0")
    reader.execute("SET SESSION AUTHORIZATION sw_service_r")
    owner.execute("INSERT INTO production.private_event(kind,owner_id,occurred_at,source,source_key,payload) "
                  "SELECT 'job.held','other',now(),'fixture',n::text,'{}'::jsonb FROM generate_series(1,769) n")
    _, _, target = _record(owner, "visible", uid)
    owner.execute("INSERT INTO production.private_event(kind,owner_id,occurred_at,source,source_key,payload) "
                  "SELECT 'job.held','other',now(),'tail',n::text,'{}'::jsonb FROM generate_series(1,8192) n")
    owner.execute("ANALYZE production.private_event")
    visible = poll(another["cursor"])
    assert [item["id"] for item in visible["events"]] == [str(target)]
    assert visible["cursor"].startswith("1.")
    empty = poll(visible["cursor"])
    assert empty["events"] == [] and empty["cursor"].startswith("1.")
    _, _, immediate = _record(owner, "no-intervening-foreign-events", uid)
    regular = poll(empty["cursor"])
    assert [item["id"] for item in regular["events"]] == [str(immediate)]
    assert regular["cursor"].startswith("2.")
    with pytest.raises(production.EventCursorResetRequired):
        poll("0." + "0" * 64)

    def walk(node):
        yield node
        for child in node.get("Plans", ()):
            yield from walk(child)

    assert plans
    for plan in plans:
        scans = [node for node in walk(plan) if node.get("Relation Name") == "private_event" and node["Actual Loops"]]
        assert len(scans) == 1, plan
        scan = scans[0]
        assert scan["Node Type"] in ("Index Scan", "Index Only Scan"), scan
        condition = scan["Index Cond"]
        assert "event_epoch =" in condition and "stream_sequence >" in condition and "owner_id =" in condition
        assert scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0) <= 1, scan


# Parametrized principal roles covered by the scoped (mode=1) pagination test.
_SCOPED_ROLES = ("operator", "administrator")


@pytest.mark.parametrize("principal_role", _SCOPED_ROLES)
def test_scoped_poll_returns_visible_event_on_page_one_with_index_bounded_work(
    pg_role_conn, pg_store, principal_role
):
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, raw = _login(cur, f"scoped-reader-{principal_role}", principal_role)
        peer_uid, _ = _login(cur, f"scoped-peer-{principal_role}", "operator")
        other_uid, _ = _login(cur, f"scoped-other-{principal_role}", "operator")
    target_owner = uid if principal_role == "operator" else peer_uid
    token = hashlib.sha256(raw.encode()).digest()

    owner.execute("INSERT INTO production.scope_domain VALUES('dept-a','site-1','proj-scope-a'),('dept-b','site-1','proj-scope-b')")
    owner.execute(
        "INSERT INTO production.scope_project_map(owner_id,project_key,department_key,site_key,project_scope) VALUES"
        "(%s,'proj-a','dept-a','site-1','proj-scope-a'),"
        "(%s,'foreign-proj','dept-b','site-1','proj-scope-b'),"
        "(%s,'proj-a','dept-b','site-1','proj-scope-b')",
        (target_owner, target_owner, other_uid),
    )
    owner.execute(
        "INSERT INTO production.scope_pool_map(owner_id,project_key,pool_id,pool_scope) VALUES"
        "(%s,'proj-a','pool-a','pool-scope-a'),"
        "(%s,'proj-a','foreign-pool','pool-scope-b')",
        (target_owner, target_owner),
    )
    owner.execute(
        "INSERT INTO production.scope_membership(user_id,department_key,site_key,project_scope,pool_scope) VALUES"
        "(%s,'dept-a','site-1','proj-scope-a',''),"
        "(%s,'dept-a','site-1','proj-scope-a','pool-scope-a')",
        (uid, uid),
    )
    owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")

    reader = pg_role_conn("postgres", autocommit=True)
    reader.execute("LOAD 'auto_explain'")
    for setting in ("log_analyze=on", "log_nested_statements=on", "log_format=json", "log_level=notice"):
        reader.execute("SET auto_explain." + setting)
    reader.execute("SET SESSION AUTHORIZATION sw_service_r")
    plans = []

    def notice(diag):
        message = diag.message_primary or ""
        if "plan:" in message:
            plan = json.loads(message.split("plan:", 1)[1].strip())
            if "FROM production.private_event p" in plan.get("Query Text", ""):
                plans.append(plan["Plan"])

    reader.add_notice_handler(notice)

    def poll(cursor):
        with reader.transaction(), reader.cursor() as cur:
            cur.execute("SELECT ctx.begin_user(%s)", (token,))
            return production.event_page(SimpleNamespace(cur=cur), cursor, 1)

    stationary = poll(None)
    another = poll(stationary["cursor"])
    assert stationary["events"] == another["events"] == []
    assert stationary["cursor"].startswith("0.") and another["cursor"].startswith("0.")
    assert stationary["cursor"] != another["cursor"]

    reader.execute("RESET SESSION AUTHORIZATION")
    reader.execute("SET auto_explain.log_min_duration=0")
    reader.execute("SET SESSION AUTHORIZATION sw_service_r")

    owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,occurred_at,source,source_key,payload) "
        "SELECT 'job.held',"
        "CASE n %% 3 WHEN 0 THEN %s ELSE %s END,"
        "CASE n %% 3 WHEN 1 THEN 'foreign-proj' ELSE 'proj-a' END,"
        "CASE n %% 3 WHEN 2 THEN 'foreign-pool' ELSE 'pool-a' END,"
        "now(),'fixture','ahead-'||n::text,'{}'::jsonb FROM generate_series(1,769) n",
        (other_uid, target_owner),
    )
    owner.execute("ANALYZE production.private_event")
    empty_after_foreign = poll(another["cursor"])
    assert empty_after_foreign["events"] == []
    assert empty_after_foreign["cursor"].startswith("0.")

    # Real producers omit pool_id; sequence_event must stamp pool_id / scope_pool_key before storage.
    foreign_artifact = owner.execute(
        "INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) "
        "VALUES(%s,'proj-a',1,%s) RETURNING artifact_id",
        (target_owner, "a" * 64),
    ).fetchone()[0]
    foreign_job = owner.execute(
        "INSERT INTO production.job(owner_id,project_key,artifact_id,destination) "
        "VALUES(%s,'proj-a',%s,'foreign-pool') RETURNING job_id",
        (target_owner, foreign_artifact),
    ).fetchone()[0]
    foreign_printer = f"foreign-printer-{principal_role}"
    owner.execute(
        "INSERT INTO production.printer_profile(printer_id,owner_id,project_id,pool_id,"
        "registry_generation,revision,config_digest) VALUES(%s,%s,'proj-a','foreign-pool',1,1,%s)",
        (foreign_printer, target_owner, "b" * 64),
    )
    job_pool, job_scope_pool = owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,occurred_at,source,source_key,payload) "
        "VALUES('job.held',%s,'proj-a',now(),'job_admission','real-foreign-job',jsonb_build_object('job_id',%s)) "
        "RETURNING pool_id,scope_pool_key",
        (target_owner, foreign_job),
    ).fetchone()
    assert (job_pool, job_scope_pool) == ("foreign-pool", "foreign-pool")
    prep_pool, prep_scope_pool = owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,printer_id,occurred_at,source,source_key,payload) "
        "VALUES('attempt.state_changed',%s,'proj-a',%s,now(),'manual_prepare','real-foreign-prepare','{}'::jsonb) "
        "RETURNING pool_id,scope_pool_key",
        (target_owner, foreign_printer),
    ).fetchone()
    assert (prep_pool, prep_scope_pool) == ("foreign-pool", "foreign-pool")
    owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,occurred_at,source,source_key,payload) "
        "SELECT 'job.held',%s,'proj-a',now(),'job_admission','real-foreign-job-'||n::text,"
        "jsonb_build_object('job_id',%s) FROM generate_series(1,200) n",
        (target_owner, foreign_job),
    )

    target = owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,occurred_at,source,source_key,payload) "
        "VALUES('job.held',%s,'proj-a','pool-a',now(),'fixture','visible-target','{}'::jsonb) "
        "RETURNING event_id",
        (target_owner,),
    ).fetchone()[0]
    owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,occurred_at,source,source_key,payload) "
        "SELECT 'job.held',"
        "CASE n %% 3 WHEN 0 THEN %s ELSE %s END,"
        "CASE n %% 3 WHEN 1 THEN 'foreign-proj' ELSE 'proj-a' END,"
        "CASE n %% 3 WHEN 2 THEN 'foreign-pool' ELSE 'pool-a' END,"
        "now(),'tail','behind-'||n::text,'{}'::jsonb FROM generate_series(1,8192) n",
        (other_uid, target_owner),
    )
    owner.execute("ANALYZE production.private_event")
    owner.execute("ANALYZE production.scope_project_map")
    owner.execute("ANALYZE production.scope_pool_map")
    owner.execute("ANALYZE production.scope_membership")

    visible = poll(empty_after_foreign["cursor"])
    assert [item["id"] for item in visible["events"]] == [str(target)]
    assert visible["cursor"].startswith("1.")
    empty = poll(visible["cursor"])
    assert empty["events"] == [] and empty["cursor"].startswith("1.")

    immediate = owner.execute(
        "INSERT INTO production.private_event(kind,owner_id,project_id,pool_id,occurred_at,source,source_key,payload) "
        "VALUES('job.held',%s,'proj-a','pool-a',now(),'fixture','visible-immediate','{}'::jsonb) "
        "RETURNING event_id",
        (target_owner,),
    ).fetchone()[0]
    regular = poll(empty["cursor"])
    assert [item["id"] for item in regular["events"]] == [str(immediate)]
    assert regular["cursor"].startswith("2.")

    with pytest.raises(production.EventCursorResetRequired):
        poll("0." + "0" * 64)

    owner.execute("INSERT INTO production.scope_domain VALUES('dept-c','site-1','proj-scope-c')")
    with pytest.raises(production.EventCursorResetRequired):
        poll(regular["cursor"])

    def walk(node):
        yield node
        for child in node.get("Plans", ()):
            yield from walk(child)

    assert plans
    for plan in plans:
        scans = [node for node in walk(plan) if node.get("Relation Name") == "private_event" and node["Actual Loops"]]
        assert len(scans) == 1, plan
        scan = scans[0]
        assert scan["Node Type"] in ("Index Scan", "Index Only Scan"), scan
        assert scan.get("Index Name") == "private_event_scope_cursor", scan
        condition = scan["Index Cond"]
        assert (
            "owner_id =" in condition
            and "scope_project_key =" in condition
            and "scope_pool_key =" in condition
            and "event_epoch =" in condition
            and "stream_sequence >" in condition
        ), scan
        assert scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0) <= 1, scan
