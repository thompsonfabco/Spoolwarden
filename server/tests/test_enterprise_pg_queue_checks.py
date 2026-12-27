"""The queue page asks who the caller is once per statement, not once per job (migration 0082), and shows the same jobs.

PostgreSQL 16 prepares an SQL function's body anew at each call from another, so a check per job ran the page into the
statement limit; the counted calls show the fault on every version.
"""
import secrets
from pathlib import Path

import pytest

from spoolwarden.enterprise.store import migrate
from test_enterprise_a1_floors_sql import _seed_key, _seed_policy
from test_enterprise_pg_ctx_catalog_grants import _seed_session, _seed_user, _sha256
from test_enterprise_pg_migrations import _fresh_owner_db

_USER = "SELECT user_id FROM ctx.begin_user(%s)"  # opens a person's session
_KEY = "SELECT service_account_id FROM ctx.begin_service_account(%s, NULL)"  # opens a service account
_CODE = "SELECT ctx.begin_setup_code(%s, 'hub')"  # opens a setup code
_STATUSES = ("all", "held", "queued", "accepted", "recovery_held", "uncertain")  # the page's filters
_DOWN = Path(migrate.__file__).parent / "migrations_down" / "0082_w01_queue_caller_once.sql"  # holds the old function


def _jobs(owner, user_id: str, project: str, states: tuple[str, ...]) -> None:
    """One job with one plate per state, all of one owner and project."""
    art = owner.execute("INSERT INTO production.artifact(owner_id,project_key,byte_length,digest) VALUES (%s,%s,1,%s) "
                        "RETURNING artifact_id", (user_id, project, secrets.token_hex(32))).fetchone()[0]
    for state in states:
        job = owner.execute("INSERT INTO production.job(owner_id,project_key,artifact_id,recovery_held) "
                            "VALUES (%s,%s,%s,%s) RETURNING job_id",
                            (user_id, project, art, state == "held")).fetchone()[0]
        owner.execute("INSERT INTO production.plate(job_id,artifact_id,owner_id,project_key,ordinal,state) "
                      "VALUES (%s,%s,%s,%s,0,%s)", (job, art, user_id, project, state))


def _world(owner) -> dict:
    """Three people with jobs, and every kind of caller."""
    w: dict = {}
    with owner.transaction(), owner.cursor() as cur:
        _seed_policy(cur, admin_min_aal=2, manager_min_aal=2)
        w["admin_id"] = _seed_user(cur, "boss", "administrator")
        w["member_id"] = _seed_user(cur, "member", "operator")
        w["other_id"] = _seed_user(cur, "other", "operator")
        restricted = _seed_user(cur, "restricted", "administrator", must_change_password=True)
        w["callers"] = {
            "administrator": (_USER, _seed_session(cur, w["admin_id"], aal=2)),
            "member": (_USER, _seed_session(cur, w["member_id"], aal=2)),
            "restricted": (_USER, _seed_session(cur, restricted, aal=2)),
            "low assurance": (_USER, _seed_session(cur, w["admin_id"], aal=1)),
            "service account": (_KEY, _seed_key(cur, "key", "administrator", w["admin_id"])[1]),
        }
        grant = secrets.token_bytes(32)
        cur.execute("INSERT INTO auth.code_grant (ref_hash, client, admin_level, created_at, expires_at) "
                    "VALUES (%s, 'hub', true, now(), now() + interval '45 seconds')", (_sha256(grant),))
        w["callers"]["setup code"] = (_CODE, grant)
    with owner.transaction():
        for who in ("admin_id", "member_id", "other_id"):
            _jobs(owner, w[who], "p", ("queued", "held", "accepted"))
            _jobs(owner, w[who], "", ("queued",))
    return w


def _uncertain(su, w: dict) -> None:
    """An uncertain attempt on one queued job and an uncertain command on another, without the rows around them."""
    plates = su.execute("SELECT plate_id,artifact_id,owner_id,project_key FROM production.plate "
                        "WHERE state='queued' AND owner_id=%s ORDER BY project_key", (w["member_id"],)).fetchall()
    with su.transaction():
        su.execute("SET LOCAL session_replication_role = replica")  # no approval, qualification or claim is needed
        su.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,registry_generation,revision) "
                   "VALUES ('prn',%s,'p',0,1)", (w["member_id"],))  # scope on shows the attempts of a mapped printer
        for (plate, art, user, project), state in zip(plates, ("uncertain", "running")):
            attempt = su.execute(
                "INSERT INTO production.attempt(attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,"
                "printer_id,qualification_id,configuration_digest,configuration_revision,state) VALUES "
                "(gen_random_uuid(),%s,%s,gen_random_uuid(),%s,%s,'prn',gen_random_uuid(),'d',1,%s) RETURNING attempt_id",
                (plate, art, user, project, state)).fetchone()[0]
            if state == "running":
                su.execute("INSERT INTO production.command_intent(attempt_id,owner_id,project_key,actor_id,claim_id,"
                           "claim_generation,operation_key,action,state,event_id) VALUES (%s,%s,%s,%s,"
                           "gen_random_uuid(),1,gen_random_uuid(),'start','uncertain',gen_random_uuid())",
                           (attempt, user, project, user))


def _scope_on(owner, w: dict) -> None:
    """Project 'p' of the member and the other person, mapped; the administrator and the member belong to it."""
    with owner.transaction():
        owner.execute("INSERT INTO production.scope_domain VALUES('metal','north','project')")
        for who in ("member_id", "other_id"):
            owner.execute("INSERT INTO production.scope_project_map VALUES(%s,'p','metal','north','project')", (w[who],))
        for who in ("admin_id", "member_id"):
            owner.execute("INSERT INTO production.scope_membership VALUES(%s,'metal','north','project','')", (w[who],))
        owner.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")


def _page(conn, opener: str, tok, function: str, status, offset: int = 0, limit: int = 200):
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(opener, (tok,))
        assert cur.fetchone() is not None
        cur.execute(f"SELECT ctx.{function}(%s,%s,%s)", (status, offset, limit))
        return cur.fetchone()[0]


def _keep_old_function(su) -> None:
    """The function as it was, beside the new one, with the same owner and caller."""
    text = _DOWN.read_text(encoding="utf-8")
    body = text[text.index("CREATE OR REPLACE FUNCTION"):text.index("END $$;") + len("END $$;")]
    su.execute(body.replace("ctx.production_jobs_queue", "ctx.queue_before").encode())
    su.execute("ALTER FUNCTION ctx.queue_before(text,integer,integer) OWNER TO sw_ctx")
    su.execute("REVOKE ALL ON FUNCTION ctx.queue_before(text,integer,integer) FROM PUBLIC")
    su.execute("GRANT EXECUTE ON FUNCTION ctx.queue_before(text,integer,integer) TO sw_service_r")


@pytest.mark.parametrize("scoped", [False, True], ids=["scope-off", "scope-on"])
def test_every_caller_sees_the_same_jobs_as_before(scoped, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    w = _world(owner)
    if scoped:
        _scope_on(owner, w)
    su = pg_role_conn("postgres", autocommit=True)
    _uncertain(su, w)
    _keep_old_function(su)
    svc = pg_role_conn("sw_service_r", autocommit=True)
    totals = {}
    for name, (opener, tok) in w["callers"].items():
        for status in (None, *_STATUSES):
            for offset, limit in ((0, 200), (1, 2)):
                before = _page(svc, opener, tok, "queue_before", status, offset, limit)
                assert _page(svc, opener, tok, "production_jobs_queue", status, offset, limit) == before, (name, status)
        page = _page(svc, opener, tok, "production_jobs_queue", "all")
        totals[name] = page and page["total"]
        uncertain = _page(svc, opener, tok, "production_jobs_queue", "uncertain")
        if name == "member":
            assert uncertain["total"] == (1 if scoped else 2)  # only one of the two is in project 'p'
    # One transaction, the caller changed between statements: nothing is kept from the caller before.
    with svc.transaction(), svc.cursor() as cur:
        for name in ("administrator", "member", "administrator"):
            opener, tok = w["callers"][name]
            cur.execute(opener, (tok,))
            cur.execute("SELECT ctx.queue_before('all',0,200), ctx.production_jobs_queue('all',0,200)")
            before, after = cur.fetchone()
            assert after == before, name
    # The comparison is of real lists: with scope on only the mapped project 'p' shows, to its members; the
    # administrator at low assurance sees only their own jobs, which are in no mapped project.
    assert totals == {"administrator": 6 if scoped else 12, "member": 3 if scoped else 4, "restricted": None,
                      "low assurance": 0 if scoped else 4, "service account": None, "setup code": None}


def test_the_caller_is_checked_once_for_the_whole_page(pg_db, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    w = _world(owner)
    su = pg_role_conn("postgres", autocommit=True)
    su.execute(f'ALTER DATABASE "{pg_db}" SET track_functions = \'all\'')
    for who in ("administrator", "member"):
        opener, tok = w["callers"][who]
        svc = pg_role_conn("sw_service_r")  # one per caller: a session's counts stay pending past its transaction
        with svc.transaction(), svc.cursor() as cur:
            cur.execute(opener, (tok,))
            cur.execute("SELECT ctx.production_jobs_queue('all',0,200)")
            assert cur.fetchone()[0]["total"] > 1
            cur.execute("SELECT funcname, calls FROM pg_stat_xact_user_functions "
                        "WHERE schemaname='ctx' AND funcname IN ('production_visible','production_manage_all')")
            assert dict(cur.fetchall()) == {"production_manage_all": 1}, who


@pytest.mark.parametrize("version", [38, 81], ids=["from-0.8.2", "from-0.8.90"])
def test_a_filled_database_takes_the_new_function(version, pg_cluster, pg_template_db, pg_role_conn):
    with _fresh_owner_db(pg_cluster) as (db_name, owner):
        assert migrate.run_migrations(owner, to_version=version, render=False, pre_dump=False) == version
        with owner.transaction(), owner.cursor() as cur:
            user = _seed_user(cur, "boss", "administrator")
        with owner.transaction():
            _jobs(owner, user, "", ("queued", "held"))
        assert migrate.run_migrations(owner, pre_dump=False) == migrate.schema_requirement()[0]
        with owner.transaction(), owner.cursor() as cur:
            _seed_policy(cur)
            tok = _seed_session(cur, user, aal=2)
        svc = pg_role_conn("sw_service_r", dbname=db_name, autocommit=True)
        assert _page(svc, _USER, tok, "production_jobs_queue", "all")["total"] == 2


@pytest.mark.parametrize("status", ["held", "queued"])
def test_a_filter_runs_once_and_scope_off_asks_no_job(status, pg_db, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    w = _world(owner)
    su = pg_role_conn("postgres", autocommit=True)
    su.execute(f'ALTER DATABASE "{pg_db}" SET track_functions = \'all\'')
    _keep_old_function(su)
    opener, tok = w["callers"]["administrator"]
    calls = {}  # function to its calls from each of the two queue functions
    for function in ("queue_before", "production_jobs_queue"):
        svc = pg_role_conn("sw_service_r")
        with svc.transaction(), svc.cursor() as cur:
            cur.execute(opener, (tok,))
            cur.execute(f"SELECT ctx.{function}(%s,0,200)", (status,))
            assert cur.fetchone()[0]["total"] > 1
            cur.execute("SELECT funcname, calls FROM pg_stat_xact_user_functions WHERE funcname IN "
                        "('artifact_blob_held','production_scope_match','production_scope_mode')")
            calls[function] = dict(cur.fetchall())
    before, after = calls["queue_before"], calls["production_jobs_queue"]
    if status == "held":
        assert after["artifact_blob_held"] * 2 == before["artifact_blob_held"]
    for name in ("production_scope_match", "production_scope_mode"):
        assert after.get(name, 0) < before[name], (name, before, after)


def _commands(su, user_id: str) -> None:
    """A finished attempt and a confirmed command for every plate of one owner, without the rows around them."""
    with su.transaction():
        su.execute("SET LOCAL session_replication_role = replica")  # no approval, qualification or claim is needed
        su.execute("INSERT INTO production.printer_profile(printer_id,owner_id,project_id,registry_generation,revision) "
                   "VALUES ('prn',%s,'p',0,1)", (user_id,))
        su.execute("INSERT INTO production.attempt(attempt_id,plate_id,artifact_id,approval_id,owner_id,project_key,"
                   "printer_id,qualification_id,configuration_digest,configuration_revision,state) "
                   "SELECT gen_random_uuid(),plate_id,artifact_id,gen_random_uuid(),owner_id,project_key,'prn',"
                   "gen_random_uuid(),'d',1,'completed' FROM production.plate")
        su.execute("INSERT INTO production.command_intent(attempt_id,owner_id,project_key,actor_id,claim_id,"
                   "claim_generation,operation_key,action,state,event_id) SELECT attempt_id,owner_id,project_key,"
                   "owner_id,gen_random_uuid(),1,gen_random_uuid(),'start','confirmed',gen_random_uuid() "
                   "FROM production.attempt")


def test_the_page_finds_the_commands_of_a_job_by_their_attempt(pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    w = _world(owner)
    with owner.transaction():
        _jobs(owner, w["member_id"], "p", ("queued",) * 400)
    su = pg_role_conn("postgres", autocommit=True)
    _commands(su, w["member_id"])
    su.execute("ANALYZE")
    opener, tok = w["callers"]["administrator"]
    svc = pg_role_conn("sw_service_r")
    with svc.transaction(), svc.cursor() as cur:
        cur.execute(opener, (tok,))
        cur.execute("SELECT ctx.production_jobs_queue('all',0,50)")
        assert any(job["latest_command"] for job in cur.fetchone()[0]["jobs"])
        cur.execute("SELECT seq_scan FROM pg_stat_xact_user_tables "
                    "WHERE schemaname='production' AND relname='command_intent'")
        assert cur.fetchone()[0] == 0


def test_the_uncertain_filter_finds_the_attempts_of_a_job_by_their_plate(pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    w = _world(owner)
    with owner.transaction():
        _jobs(owner, w["member_id"], "p", ("queued",) * 400)
    su = pg_role_conn("postgres", autocommit=True)
    _commands(su, w["member_id"])
    su.execute("ANALYZE")
    opener, tok = w["callers"]["administrator"]
    svc = pg_role_conn("sw_service_r")
    with svc.transaction(), svc.cursor() as cur:
        cur.execute(opener, (tok,))
        cur.execute("SELECT ctx.production_jobs_queue('uncertain',0,50)")
        assert cur.fetchone()[0]["total"] == 0  # every attempt is finished, so each job's attempts are looked through
        cur.execute("SELECT pg_stat_get_xact_numscans(to_regclass('production.attempt_plate_idx'))")
        assert cur.fetchone()[0]  # without it the whole of another index of the attempts is walked for each job


@pytest.mark.parametrize("version", [38, 81], ids=["from-0.8.2", "from-0.8.90"])
def test_the_command_index_goes_on_a_filled_database_and_comes_off(version, pg_cluster, pg_template_db, pg_role_conn):
    index = ("SELECT count(*) FROM unnest(ARRAY['production.command_intent_attempt_idx',"
             "'production.attempt_plate_idx']) name WHERE to_regclass(name) IS NOT NULL")
    with _fresh_owner_db(pg_cluster) as (db_name, owner):
        assert migrate.run_migrations(owner, to_version=version, render=False, pre_dump=False) == version
        with owner.transaction(), owner.cursor() as cur:
            user = _seed_user(cur, "boss", "administrator")
        with owner.transaction():
            _jobs(owner, user, "p", ("queued", "held"))
        su = pg_role_conn("postgres", dbname=db_name, autocommit=True)
        _commands(su, user)
        assert migrate.run_migrations(owner, pre_dump=False) == migrate.schema_requirement()[0]
        assert owner.execute(index).fetchone()[0] == 2
        owner.execute((_DOWN.parent / "0083_w01_command_attempt_index.sql").read_text(encoding="utf-8").encode())
        assert owner.execute(index).fetchone()[0] == 0
