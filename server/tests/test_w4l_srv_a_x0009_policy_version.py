"""RTA-X0009: a policy save from a form opened before another change landed is refused when it says which version it
was opened on (`policy_version`), so a stale form cannot put back settings another administrator changed. A save
without the field works as before. Runs on PostgreSQL (the helper's `pg_helper_env` of test_enterprise_helper_pg)."""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from test_enterprise_helper_pg import _call, CODE, pg_helper_env  # noqa: F401

from spoolwarden import helper as setup_helper, setup_page
from spoolwarden.helper import ops_enterprise_policy, tx as helper_tx


def _version(pg_store) -> int:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._repos().policy.current(rtx).version


def _stored(pg_store) -> dict:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._pg_load_policy(rtx)


def test_x0009_a_save_on_the_current_version_is_kept_and_names_the_new_one(pg_helper_env):
    opened = _version(pg_helper_env)
    r = _call("enterprise_policy_set", code=CODE, policy_version=opened, password={"history_count": 7})
    assert r["ok"] is True, r
    assert r["policy_version"] == _version(pg_helper_env) > opened
    assert _stored(pg_helper_env)["password"]["history_count"] == 7


def test_x0009_a_stale_form_is_refused_and_changes_nothing(pg_helper_env):
    opened = _version(pg_helper_env)
    assert _call("enterprise_policy_set", code=CODE, sessions={"client_abs_s": 1234})["ok"] is True   # admin A
    before = _stored(pg_helper_env)
    r = _call("enterprise_policy_set", code=CODE, policy_version=opened, password={"history_count": 7})   # admin B
    assert r["ok"] is False and r["status"] == 409, r
    assert r["code"] == "policy_changed" and r["field"] == "policy_version"
    assert _stored(pg_helper_env) == before and before["sessions"]["client_abs_s"] == 1234


def test_x0009_a_save_without_a_version_works_as_before(pg_helper_env):
    _call("enterprise_policy_set", code=CODE, sessions={"client_abs_s": 1234})
    r = _call("enterprise_policy_set", code=CODE, password={"history_count": 7})
    assert r["ok"] is True, r
    stored = _stored(pg_helper_env)
    assert stored["password"]["history_count"] == 7 and stored["sessions"]["client_abs_s"] == 1234


def test_x0009_a_version_that_is_not_a_whole_number_is_refused(pg_helper_env):
    r = _call("enterprise_policy_set", code=CODE, policy_version="3", password={"history_count": 7})
    assert r["ok"] is False and r["status"] == 400 and r["field"] == "policy_version", r


def test_x0009_the_op_takes_the_field():
    spec = next(s for s in ops_enterprise_policy.OP_SPECS if s.name == "enterprise_policy_set")
    assert "policy_version" in spec.schema


BASE = "https://workshop-hub:8710"   # the Setup page's own origin
ORIGIN = {"Origin": BASE}            # what a browser sends with a POST
# a trigger on the policy tables: a row of a new version is refused where the cause says (`device_role` is written
# after the document row, in the same transaction; the deferred constraint fires inside COMMIT)
CAUSES = {
    "mid-write": ("CREATE TRIGGER t02_cause BEFORE INSERT ON policy.device_role FOR EACH ROW "
                  "EXECUTE FUNCTION policy.t02_cause()"),
    "at-commit": ("CREATE CONSTRAINT TRIGGER t02_cause AFTER INSERT ON policy.document DEFERRABLE INITIALLY DEFERRED "
                  "FOR EACH ROW EXECUTE FUNCTION policy.t02_cause()"),
}
# audit rows of this policy's saves and refusals, by the state in their values
AUDIT = ("SELECT count(*) FROM audit.event WHERE kind = 'enterprise.policy_changed' AND '%s' = ANY(value_values)")


def _client(helper) -> TestClient:
    """The Setup page, its policy route handing every request to `helper`; a server error comes back as a 500."""
    page = setup_page.SetupPage(helper=helper, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE,
                      raise_server_exceptions=False)


def _save(client, **fields):
    return client.post("/setup/api/enterprise/toggles", headers=ORIGIN,
                       json={"code": CODE, "password": {"history_count": 7}, **fields})


def _row(pg_role_conn, sql: str) -> int:
    with pg_role_conn("postgres", autocommit=True) as su:
        return su.execute(sql).fetchone()[0]


def _state(pg_store, pg_role_conn) -> dict:
    """What a save could change: the version, the stored policy, every version row and the audit rows of saves."""
    with pg_store["helper"].read.helper() as rtx:
        versions = [v.version for v in helper_tx._repos().policy.history(rtx, limit=100)]
    return {"version": _version(pg_store), "policy": _stored(pg_store), "versions": versions,
            "saved": _row(pg_role_conn, AUDIT % "saved"),
            "audit": _row(pg_role_conn, "SELECT count(*) FROM audit.event")}


@pytest.mark.parametrize("cause", sorted(CAUSES))
def test_a_policy_write_failing_in_postgresql_before_commit_changes_nothing_and_works_once_the_cause_is_gone(
        pg_helper_env, pg_role_conn, caplog, cause):
    client = _client(setup_helper.handle)
    opened, before = _version(pg_helper_env), _state(pg_helper_env, pg_role_conn)
    with pg_role_conn("postgres", autocommit=True) as su:
        su.execute("CREATE FUNCTION policy.t02_cause() RETURNS trigger LANGUAGE plpgsql AS "
                   "$$ BEGIN RAISE EXCEPTION 't02 cause: write refused'; END $$")
        su.execute(CAUSES[cause])
    refused = _save(client, policy_version=opened)
    assert refused.status_code == 500, refused.text
    assert "t02 cause: write refused" in caplog.text        # the refusal came from PostgreSQL, not from the product
    assert _state(pg_helper_env, pg_role_conn) == before and before["policy"]["password"]["history_count"] != 7
    with pg_role_conn("postgres", autocommit=True) as su:
        su.execute("DROP TRIGGER t02_cause ON " + ("policy.device_role" if cause == "mid-write" else "policy.document"))
    saved = _save(client, policy_version=opened)            # the same request, the same version
    assert saved.status_code == 200, saved.text
    after = _state(pg_helper_env, pg_role_conn)
    # the refused write used up a number of the version sequence: the new version follows the old one, maybe not at once
    assert saved.json()["policy_version"] == after["version"] > opened
    assert after["policy"]["password"]["history_count"] == 7
    assert after["versions"] == [after["version"], *before["versions"]] and after["saved"] == before["saved"] + 1


def test_a_policy_reply_lost_after_the_commit_stores_one_version_and_a_retry_on_the_old_one_gets_409(
        pg_helper_env, pg_role_conn):
    def lossy(req):
        reply = setup_helper.handle(req)                    # the helper commits ...
        if req["op"] == "enterprise_policy_set":
            raise OSError("reply lost")                     # ... and the page never hears
        return reply

    opened, before = _version(pg_helper_env), _state(pg_helper_env, pg_role_conn)
    lost = _save(_client(lossy), policy_version=opened)
    assert lost.status_code >= 500, lost.text
    after = _state(pg_helper_env, pg_role_conn)
    assert after["version"] == opened + 1 and after["policy"]["password"]["history_count"] == 7
    retry = _save(_client(setup_helper.handle), policy_version=opened)
    assert retry.status_code == 409, retry.text
    assert retry.json().get("code") == "policy_changed" and retry.json().get("field") == "policy_version"
    final = _state(pg_helper_env, pg_role_conn)
    assert final["version"] == opened + 1 and final["policy"] == after["policy"]
    assert final["versions"] == [opened + 1, *before["versions"]]      # exactly one new row
    assert final["saved"] == before["saved"] + 1
