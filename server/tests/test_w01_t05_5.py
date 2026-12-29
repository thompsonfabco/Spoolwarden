"""T05-5 (AT05-5): a lost transaction is run again when that is safe, lock waits and pools are bounded."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from spoolwarden import datastore_mode
from spoolwarden.api import middleware
from spoolwarden.api.routes_enterprise import _format_api_outcome
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
from spoolwarden.enterprise.auth.types import Kind
from spoolwarden.enterprise.store import conninfo, handles, pool, retry, tx as store_tx
from spoolwarden.enterprise import sessions, store as store_mod
from spoolwarden.enterprise.store.errors import (PermissionDenied, RightMissing, StoreBusy, StoreUnavailable,
                                                TransactionConflict)
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider
from spoolwarden.enterprise.store.inventory_repo.receipts import Claim
from spoolwarden.enterprise.store.restore import pg_dump_restore
from spoolwarden.inventory_database import NativeInventory
from spoolwarden.helper import server as helper_server
from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
from spoolwarden.station.page import catalogue_text
from spoolwarden.setup_page import auth_gate
from spoolwarden.web import auth as web_auth
from spoolwarden.web.app import _approval_error_key
from spoolwarden.web.intake.state import IntakeStateMixin
from test_enterprise_auth_engine import _DummyProvider, _InMemoryHarness, isolated_registry  # noqa: F401 - fixture
from test_enterprise_auth_engine import _client as _sign_in_client
from test_setup_page import app, client, env, helper, make, manager, post  # noqa: F401 - env and the rest are fixtures


class Lost(Exception):
    """A driver error that carries an SQLSTATE."""

    def __init__(self, sqlstate):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate  # what PostgreSQL answered


def _failing(*errors):
    """A unit that raises each of `errors` in turn, then answers the number of its runs."""
    runs, left = [], list(errors)

    def unit():
        runs.append(1)
        if left:
            raise left.pop(0)
        return len(runs)

    return unit, runs


@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
def test_a_lost_transaction_runs_again(sqlstate):
    unit, _runs = _failing(Lost(sqlstate))
    assert retry.run(unit) == 2


def test_the_runs_are_bounded():
    unit, runs = _failing(*[Lost("40P01")] * 10)
    with pytest.raises(Lost):
        retry.run(unit)
    assert len(runs) == retry.ATTEMPTS


@pytest.mark.parametrize("sqlstate", ["40003", "55P03", "57014", "08006", "23505"])
def test_other_failures_surface_at_once(sqlstate):
    unit, runs = _failing(Lost(sqlstate))
    with pytest.raises(Lost):
        retry.run(unit)
    assert len(runs) == 1


class _Connection:
    """A connection whose commit fails."""

    def __init__(self, error):
        self.error = error  # what commit raises

    @contextmanager
    def cursor(self):
        yield SimpleNamespace()

    def commit(self):
        raise self.error

    def rollback(self):
        pass


@pytest.mark.parametrize("spooled", [False, True])
def test_a_transaction_that_spooled_an_event_is_not_run_again(spooled):
    @contextmanager
    def connection():
        yield _Connection(Lost("40001"))

    handle = handles.WriteHandle(SimpleNamespace(connection=connection), process="web")
    with pytest.raises(TransactionConflict) as caught:
        with handle._open_write_tx(context_kind="task") as (_cur, tx):
            tx.spooled = spooled
    assert retry.is_retryable(caught.value) is not spooled


def test_spooling_an_event_marks_the_transaction(monkeypatch):
    kept = []
    monkeypatch.setattr(store_tx, "_spool_queued", lambda ev, **kwargs: kept.append(ev.kind))

    def execute(*args, **kwargs):
        raise Lost("55P03")

    tx = store_tx.Tx(SimpleNamespace(execute=execute), read_only=False, context_kind="task")
    tx.event("test.kind", {"type": "t"}, {"type": "a"}, has_state_change=False)
    tx._flush_events()
    assert kept == ["test.kind"] and tx.spooled


def _table(pg_role_conn):
    with pg_role_conn("postgres") as conn:
        conn.execute("CREATE SCHEMA t055")
        conn.execute("CREATE TABLE t055.counter (id int PRIMARY KEY, n int NOT NULL)")
        conn.execute("INSERT INTO t055.counter VALUES (1, 0), (2, 0)")


def _values(pg_role_conn):
    with pg_role_conn("postgres") as conn:
        return conn.execute("SELECT n FROM t055.counter ORDER BY id").fetchall()


def _add(conn, key):
    conn.execute("UPDATE t055.counter SET n = n + 1 WHERE id = %s", (key,))


def test_a_forced_deadlock_commits_each_unit_once(pg_db, pg_role_conn):
    _table(pg_role_conn)
    both_hold_one = threading.Barrier(2, timeout=30)
    runs, failed = [], []

    def work(first, second):
        def unit():
            runs.append(first)
            with pg_role_conn("postgres") as conn, conn.transaction():
                _add(conn, first)
                if runs.count(first) == 1:
                    both_hold_one.wait()
                _add(conn, second)

        try:
            retry.run(unit)
        except BaseException as exc:  # noqa: BLE001 - reported by the test's thread
            failed.append(exc)

    threads = [threading.Thread(target=work, args=pair) for pair in ((1, 2), (2, 1))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not failed and len(runs) == 3
    assert _values(pg_role_conn) == [(2,), (2,)]


def test_a_forced_serialization_failure_commits_once(pg_db, pg_role_conn):
    _table(pg_role_conn)
    runs = []

    def unit():
        runs.append(1)
        with pg_role_conn("postgres") as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute("SELECT n FROM t055.counter WHERE id = 1").fetchone()
            if len(runs) == 1:
                with pg_role_conn("postgres") as other:
                    _add(other, 1)
            _add(conn, 1)

    retry.run(unit)
    assert len(runs) == 2 and _values(pg_role_conn) == [(2,), (0,)]


def test_a_receipted_write_lost_once_is_stored_once(pg_db):
    claim = Claim("cutover-test", "local:hub", "t055", "create_vendor", "vendor", {"name": "once"})
    provider = PostgresStoreProvider()
    runs = []
    try:
        with provider.open() as repo:
            def apply():
                answer = NativeInventory(repo).create_vendor({"name": "once"})
                runs.append(1)
                if len(runs) == 1:
                    raise Lost("40P01")     # after the insert: the rollback has to take it back
                return answer

            answer = repo.receipted(claim, apply)
            assert repo.receipted(claim, apply) == answer
        with provider.open() as repo:
            with repo.connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM inventory.vendor")
                assert cursor.fetchone()[0] == 1
    finally:
        provider.close()
    assert len(runs) == 2


def test_a_pool_that_callers_hold_is_busy(pg_db):
    spec = pool.PoolSpec(pooled=True, max_size=1, timeout=1.0)
    with closing(pool._PooledConnector(conninfo.load_config(), "service_r", spec)) as connector:
        connector.open()
        with connector.connection():
            with pytest.raises(StoreBusy) as caught:
                with connector.connection():
                    pytest.fail("a second connection from a pool of one")
        assert caught.value.reason == "pool_exhausted"
        with connector.connection() as conn:
            assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_a_timeout_with_free_places_is_not_busy(monkeypatch):
    class PoolTimeout(Exception):
        __module__ = "psycopg_pool"

    @contextmanager
    def connection(timeout):
        raise PoolTimeout("no connection")
        yield

    monkeypatch.setattr(pool, "_check_before_connect", lambda: None)
    connector = pool._PooledConnector(None, "service_r", pool.PoolSpec(pooled=True, max_size=1))
    connector._pool = SimpleNamespace(connection=connection)
    with pytest.raises(StoreUnavailable) as caught:
        with connector.connection():
            pytest.fail("no pool connection")
    assert not isinstance(caught.value, StoreBusy) and caught.value.reason == "PoolTimeout"


def test_a_timeout_while_others_are_served_is_busy(monkeypatch):
    class PoolTimeout(Exception):
        __module__ = "psycopg_pool"

    connector = pool._PooledConnector(None, "service_r", pool.PoolSpec(pooled=True, max_size=4))

    @contextmanager
    def connection(timeout):
        connector._served += 1    # another caller got a sound connection while this one waited
        raise PoolTimeout("no connection")
        yield

    monkeypatch.setattr(pool, "_check_before_connect", lambda: None)
    connector._pool = SimpleNamespace(connection=connection)
    with pytest.raises(StoreBusy):
        with connector.connection():
            pytest.fail("no pool connection")


def test_a_right_the_hubs_role_lacks_is_told_as_the_databases(pg_db):
    with closing(pool._PooledConnector(conninfo.load_config(), "service_w", pool.PoolSpec(pooled=True, max_size=1))) as connector:
        connector.open()
        with pytest.raises(PermissionDenied) as caught:
            with connector.connection() as conn:
                conn.execute("DELETE FROM sw_meta.datastore_singleton")
    assert isinstance(caught.value, RightMissing)
    response = middleware._store_error_response(caught.value)
    assert (response.status_code, json.loads(response.body)["reason"]) == (503, "role_rights")
    assert middleware._store_error_response(PermissionDenied("not permitted")).status_code == 401


@pytest.mark.parametrize("error", [RightMissing("lacks"), PermissionDenied("not permitted")])
def test_a_session_touch_the_role_may_not_write_does_not_end_the_session(monkeypatch, error):
    class Write:
        @contextmanager
        def user(self, *_a, **_k):
            raise error
            yield

    class Read:
        @contextmanager
        def user(self, *_a, **_k):
            yield None, {"id": "s"}

    monkeypatch.setattr(store_mod, "get", lambda _proc: SimpleNamespace(read=Read(), write=Write()))
    monkeypatch.setattr(sessions, "user_row_to_session_dict", lambda _row: {"id": "s", "user_id": "u"})
    if isinstance(error, RightMissing):
        with pytest.raises(RightMissing):
            sessions.validate_session("fks_x", process="service")
    else:
        assert sessions.validate_session("fks_x", process="service") is None


def test_a_full_queue_is_busy_while_no_connection_is_taken(monkeypatch):
    class TooManyRequests(Exception):
        __module__ = "psycopg_pool"

    @contextmanager
    def connection(timeout):
        raise TooManyRequests("the queue is full")
        yield

    monkeypatch.setattr(pool, "_check_before_connect", lambda: None)
    connector = pool._PooledConnector(None, "service_r", pool.PoolSpec(pooled=True, max_size=4))
    connector._pool = SimpleNamespace(connection=connection)
    with pytest.raises(StoreBusy) as caught:
        with connector.connection():
            pytest.fail("no pool connection")
    assert caught.value.reason == "pool_exhausted"


@pytest.mark.parametrize("error, reason", [(StoreBusy(), "pool_exhausted"), (TransactionConflict("lost"), "conflict")])
def test_the_setup_helper_names_a_busy_database(error, reason):
    refused = helper_server._translate_store_error(error)
    assert refused.status == 503 and refused.extra["code"] == "ent_db_unavailable" and refused.extra["reason"] == reason


def test_every_pool_bounds_its_wait_queue():
    specs = [spec for pair in pool.POOL_SPECS.values() for spec in pair if spec is not None]
    assert all(40 <= spec.max_waiting and 0 < spec.timeout for spec in specs)    # 40 worker threads can ask at once


@pytest.mark.parametrize("error, reason", [(StoreBusy(), "pool_exhausted"),
                                           (TransactionConflict("lost", sqlstate="40001"), "conflict")])
def test_a_busy_database_answers_503_with_its_reason(error, reason):
    response = middleware._store_error_response(error)
    body = json.loads(response.body)
    assert response.status_code == 503 and response.headers["Retry-After"] == "2"
    assert response.headers["Cache-Control"] == "no-store"
    assert body["code"] == "ent_db_unavailable" and body["reason"] == reason
    assert catalogue_text("ent_db_busy", "") in body.values()


@pytest.mark.parametrize("reason, key", [("pool_exhausted", "ent_db_busy"), ("conflict", "ent_db_busy"),
                                         ("", "ent_db_unavailable_banner")])
def test_the_web_sign_in_reads_the_reason_of_the_hub_answer(reason, key):
    body = json.dumps({"code": "ent_db_unavailable", "reason": reason}).encode()
    assert _approval_error_key(HTTPError("/api/auth/login", 503, "busy", {}, io.BytesIO(body))) == key


def test_every_catalogue_has_the_busy_text():
    folder = Path(__file__).resolve().parents[2] / "strings"  # the catalogues, one file per language
    for path in folder.glob("*.json"):
        assert json.loads(path.read_text(encoding="utf-8"))["ent_db_busy"], path.name


@pytest.mark.parametrize("mode, limited", [(datastore_mode.ENTERPRISE_PG, True), (datastore_mode.LEGACY_SPLIT, False)])
def test_the_dump_lock_wait_is_for_enterprise_pg_only(monkeypatch, mode, limited):
    monkeypatch.setattr(datastore_mode, "read_mode", lambda: SimpleNamespace(mode=mode))
    assert pg_dump_restore._dump_lock_wait_args() == (["--lock-wait-timeout=10000"] if limited else [])


BUSY = [(StoreBusy(), "pool_exhausted"), (TransactionConflict("lost", sqlstate="40001"), "conflict")]  # error, reason


@pytest.mark.parametrize("error, reason", BUSY)
def test_the_setup_and_web_services_answer_their_own_busy_reads_with_the_reason(error, reason):
    for response in (auth_gate._store_error_json(error), IntakeStateMixin._db_unavailable_json(error)):
        body = json.loads(response.body)
        assert response.status_code == 503 and response.headers["Retry-After"] == "2"
        assert response.headers["Cache-Control"] == "no-store"
        assert body["code"] == "ent_db_unavailable" and body["reason"] == reason
        assert body["message"] == catalogue_text("ent_db_busy", "")
    assert IntakeStateMixin._is_store_unavailable(error) and web_auth._is_store_unavailable(error)


@pytest.mark.parametrize("error, reason", BUSY)
def test_the_web_sign_in_page_says_busy_for_its_own_busy_reads(error, reason):
    response = web_auth._db_page("/login", error)
    assert response.status_code == 503 and response.headers["Retry-After"] == "2"
    assert catalogue_text("ent_db_busy", "") in response.body.decode("utf-8")


def _js_function(name: str, start: str) -> str:
    """The source of one top-level function of a setup page module, from `start` to its closing brace."""
    text = (Path(auth_gate.__file__).resolve().parents[1] / "setup_static" / name).read_text(encoding="utf-8")
    at = text.index(start)
    return text[at:text.index("\n}\n", at) + 3].replace("export ", "")


@pytest.mark.parametrize("reason, key", [("pool_exhausted", "ent_db_busy"), ("conflict", "ent_db_busy"),
                                         ("", "ent_db_unavailable_banner")])
def test_the_setup_page_texts_follow_the_reason(tmp_path, reason, key):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is not installed")
    script = tmp_path / "reason.js"  # the two functions with a catalogue that answers each key with itself
    script.write_text(
        "const SW = { t: (k) => k };\n"
        + _js_function("setup_enterprise_auth.js", "export function entAuthErrorText(")
        + _js_function("setup_regions.js", "function enterpriseReadText(")
        + f"const data = {{ code: 'ent_db_unavailable', reason: '{reason}' }};\n"
        + "console.log(JSON.stringify([entAuthErrorText({ data }), enterpriseReadText({ status: 503, data })]));\n",
        encoding="utf-8")
    run = subprocess.run([node, str(script)], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [key, key]


def _setup_sign_in_answer(outcome):
    """The setup page's own answer to a sign-in outcome."""
    return EnterpriseRouteCtx.format_hub_outcome(None, SimpleNamespace(cookies={}), outcome)


def _assert_busy_answer(response, reason):
    body = json.loads(response.body)
    assert response.status_code == 503 and response.headers["Retry-After"] == "2"
    assert response.headers["Cache-Control"] == "no-store"
    assert body["code"] == "ent_db_unavailable" and body["reason"] == reason
    assert catalogue_text("ent_db_busy", "") in body.values()


def _helper_reply(error):
    """What the root helper writes back when its store raises `error`."""
    refused = helper_server._translate_store_error(error)
    return {"ok": False, "status": refused.status, "error": refused.message, **refused.extra}


@pytest.mark.parametrize("error, reason", BUSY)
def test_a_busy_helper_refusal_reaches_every_final_answer(error, reason):
    reply = _helper_reply(error)
    helper_client.set_transport(lambda req: dict(reply))
    try:
        with pytest.raises(helper_client.HelperRefused) as caught:
            helper_client.call("check")
    finally:
        helper_client.set_transport(None)
    outcome = helper_client.map_refusal_to_outcome(caught.value)
    for response in (middleware._store_error_response(caught.value), auth_gate._store_error_json(caught.value),
                     _format_api_outcome(outcome), _setup_sign_in_answer(outcome)):
        _assert_busy_answer(response, reason)


@pytest.mark.parametrize("error, reason", BUSY)
def test_a_busy_helper_reply_reaches_the_setup_page_answer(env, error, reason):
    reply = _helper_reply(error)
    page = make(env, lambda req: dict(reply))
    answer = post(client(page), "code/check")      # a test client's answer: its bytes are `content`, not `body`
    _assert_busy_answer(SimpleNamespace(status_code=answer.status_code, headers=answer.headers, body=answer.content), reason)


def test_only_the_busy_reasons_are_taken_from_the_helper():
    refused = helper_client.HelperRefused(503, "x", code="ent_db_unavailable", extra={"reason": "57014"})
    assert helper_client.map_refusal_to_outcome(refused).busy_reason == ""
    for response in (middleware._store_error_response(refused), auth_gate._store_error_json(refused)):
        body = json.loads(response.body)
        assert response.status_code == 503 and "reason" not in body
        assert catalogue_text("ent_db_busy", "") not in body.values()


@pytest.mark.parametrize("reason, says", [("pool_exhausted", "pool_exhausted"), ("conflict", "conflict"),
                                          ("no_answer", None), ("", None)])
def test_a_moved_store_that_was_busy_is_told_as_busy(reason, says):
    from spoolwarden.enterprise.store import errors

    assert errors.busy_reason(errors.Unreachable("x", reason=reason)) == says


@pytest.mark.parametrize("step", ["begin_identify", "begin"])
def test_a_busy_store_inside_sign_in_reaches_every_final_answer(isolated_registry, monkeypatch, step):
    _assert_busy_sign_in(isolated_registry, monkeypatch, step, StoreBusy(), "pool_exhausted")


@pytest.mark.parametrize("step", ["begin_identify", "begin"])
def test_a_lost_transaction_inside_sign_in_answers_busy(isolated_registry, monkeypatch, step):
    _assert_busy_sign_in(isolated_registry, monkeypatch, step, TransactionConflict("lost", sqlstate="40001"), "conflict")


def _assert_busy_sign_in(registry, monkeypatch, step, error, reason):
    """A sign-in whose account read raises `error` answers busy through the API and the setup page."""
    _InMemoryHarness().install(monkeypatch)
    monkeypatch.setattr(signin_fd, "_store_unavailable_exc", lambda: StoreUnavailable)  # the harness puts in its own
    registry.register(_DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}),
                                     credential_type="dummy_first_cred"))

    def busy(*args, **kwargs):
        raise error

    monkeypatch.setattr(signin_fd, "_lookup_account", busy)
    proof = {"username": "alice", "password": "ok", "secret": "ok"}  # read by either step
    if step == "begin":
        outcome = signin.begin("dummy_first", proof, _sign_in_client("client", "api"))
    else:
        outcome = signin.begin_identify(proof, _sign_in_client("client", "api"))
    for response in (_format_api_outcome(outcome), _setup_sign_in_answer(outcome)):
        _assert_busy_answer(response, reason)


def test_the_setup_page_answers_a_missing_right_as_the_databases(app, monkeypatch):
    def lacks():
        raise RightMissing("lacks")

    monkeypatch.setattr(app.state.ctx.rule_journal, "overview", lacks)
    response = post(client(app), "alerts/rules")
    from spoolwarden.enterprise.store import refused

    assert (response.status_code, response.json()["message"]) == (503, refused.sign_in_words())
