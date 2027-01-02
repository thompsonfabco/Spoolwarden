"""Exercise private Print receipts against the real scoped store and a reopened native database.

Extend an arrival scenario by changing the order of the two independent deliveries.
Keep the final stock, private event and linked input assertions independent of the response.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
import hashlib
import sqlite3
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401
from spoolwarden import inventory_backends, inventory_identity, modules
from spoolwarden.enterprise.store.repos import production_jobs, production_usage
from spoolwarden.enterprise.store.inventory_repo import receipts
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.plugins.print_management import usage_cutover, usage_links
from test_enterprise_pg_job_lifecycle import _paused_run
from test_print_management_ownership import _login
from test_print_management_uploads import uploads  # noqa: F401
from test_w01_t03_4 import pg  # noqa: F401
from test_w01_t03_6 import service  # noqa: F401


def _stock(path, cfg, monkeypatch):
    """Only replace transport. Every request reopens the same SQLite inventory."""
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 1, "weight": 100}], spools=[
            {"id": 7, "filament_id": 1, "registered": "birth", "initial_weight": 100, "remaining_weight": 100}
        ])
    writes = []

    def request(client, method, route, body=None):
        with closing(sqlite3.connect(path)) as db:
            inventory = NativeInventory(db)
            if method == "GET":
                return inventory.get_spool(7)
            assert (method, route) == ("PUT", "spool/7/use")
            writes.append(body["use_weight"])
            return inventory.record_usage(7, body["use_weight"])

    monkeypatch.setattr(InventoryClient, "_request", request)
    port = inventory_provider(inventory_backends.configured_client(cfg))
    assert port.get_spool(7)["remaining_weight"] == 100
    port.record_usage(7, 10)
    return writes, port


@pytest.fixture
def account(uploads, pg_store, tmp_path, monkeypatch, request):  # noqa: F811
    """Create the authority before the cost capture and keep the terminal observation separate."""
    call, db, operator, _, viewer = uploads
    cfg = {}
    modules.native_settings(cfg)
    origin = inventory_identity.authority_id(cfg)
    with db.transaction(), db.cursor() as cur:
        user, admin = _login(cur, "usage-reviewer", "administrator")
        assert usage_cutover.activate(cur, 0, "native", origin, "a"*64, "b"*64, "fixture") == 1
    plate, attempt, printer, _, _, operation = _paused_run(
        db, pg_store, user, cost_authority=origin, accepted_sibling=getattr(request, "param", False)
    )
    epoch, enrollment, seen = db.execute(
        "SELECT c.event_epoch,t.generation,clock_timestamp() FROM production.control c "
        "CROSS JOIN production.endpoint_target_revision t WHERE t.kind='physical' AND t.target_id=%s",
        (printer,),
    ).fetchone()
    writes, port = _stock(tmp_path / "stock.db", cfg, monkeypatch)
    row = {"id": "one", "print_id": "run-42", "spool_id": 7, "grams": 10, "observe": False,
           "at": seen.isoformat(), "inventory_authority": origin, "spool_registered": "birth"}
    return SimpleNamespace(db=db, writer=pg_store["service"].write, user=user, admin=admin,
                           operator=operator, viewer=viewer, call=call, cfg=cfg, row=row, printer=printer,
                           epoch=epoch, enrollment=enrollment, seen=seen, attempt=attempt, plate=plate,
                           operation=operation, writes=writes, port=port)


def _terminal(a):
    with a.writer.task("production_run_observe") as tx:
        result = production_jobs.observe_attempt(
            tx, epoch=a.epoch, enrollment=a.enrollment, observation_id=uuid4(), attempt_id=a.attempt,
            printer_id=a.printer, generation=1, run="run-42", state="completed", artifact_digest="1"*64,
            plate_id=a.plate, operation_id=a.operation, occurred_at=a.seen, proof="correlated_run",
        )
        assert result["state"] == "completed"


def _receipt(a, row):
    a.db.execute("INSERT INTO production.usage_receipt VALUES(%s,%s,1,'bambu',%s,%s,%s)",
                 (a.user, a.printer, row["id"], row["print_id"], row["at"]))


def _deliver(a, *rows):
    usage_links.import_batch(a.writer, a.cfg, a.printer, 1, a.epoch, a.enrollment, "bambu", rows)


def _single_link(a):
    result = a.db.execute(
        "SELECT s.status,s.source_id,s.authority_generation,l.attempt_id,i.consumed_g,i.missing_reason,"
        "i.source_revision=s.source_revision FROM production.usage_source s "
        "JOIN production.usage_link l USING(evidence_id) JOIN production.usage_input i USING(usage_id)"
    ).fetchall()
    assert result == [("writer_confirmed", "one", 1, a.attempt, Decimal("10"), None, True)]
    assert a.db.execute("SELECT count(*) FROM production.usage_input").fetchone() == (1,)
    assert a.db.execute("SELECT count(*) FROM production.private_event WHERE source='managed_usage'").fetchone() == (1,)
    assert a.writes == [10]
    assert a.port.get_spool(7)["remaining_weight"] == 90


@pytest.mark.parametrize("first", ["receipt", "terminal"])
def test_arrival_and_concurrent_replay(account, first):
    a = account
    if first == "terminal":
        _terminal(a)
    _deliver(a, a.row)
    assert a.db.execute("SELECT count(*) FROM production.usage_source").fetchone() == (0,)
    _receipt(a, a.row)
    if first == "receipt":
        _deliver(a, a.row)
        assert a.db.execute("SELECT status FROM production.usage_source").fetchall() == [("writer_confirmed",)]
        assert a.db.execute("SELECT count(*) FROM production.usage_link").fetchone() == (0,)
        _terminal(a)
    start = Barrier(2, timeout=10)

    def deliver():
        start.wait()
        _deliver(a, a.row)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(deliver) for _ in range(2)]
        for job in jobs:
            job.result(timeout=30)
    _single_link(a)
    _deliver(a, a.row)
    _single_link(a)


def test_receipt_identity_and_rollback(account):
    a = account
    _terminal(a)
    _receipt(a, a.row)
    fact = usage_links.evidence(a.row, "bambu", a.row["inventory_authority"],
                                inventory_identity.observation(a.port.get_spool(7)), 1)
    for generation, epoch, enrollment, family, change, expected in [
        (2, a.epoch, a.enrollment, "bambu", {}, "stale"),
        (1, uuid4(), a.enrollment, "bambu", {}, "stale"),
        (1, a.epoch, a.enrollment + 1, "bambu", {}, "stale"),
        (1, a.epoch, a.enrollment, "klipper", {}, "unresolved"),
        (1, a.epoch, a.enrollment, "bambu", {"id": "other"}, "unresolved"),
        (1, a.epoch, a.enrollment, "bambu", {"run": "other"}, "unresolved"),
        (1, a.epoch, a.enrollment, "bambu", {"at": fact["at"] + 1}, "unresolved"),
    ]:
        with a.writer.task("production_ingest") as tx:
            assert production_usage.ingest(tx, a.printer, generation, epoch, enrollment,
                                           family, {**fact, **change}) == expected
    with pytest.raises(RuntimeError, match="abort before commit"):
        with a.writer.task("production_ingest") as tx:
            assert production_usage.ingest(tx, a.printer, 1, a.epoch, a.enrollment, "bambu", fact) == "linked"
            raise RuntimeError("abort before commit")
    assert a.db.execute("SELECT count(*) FROM production.usage_source").fetchone() == (0,)
    assert a.db.execute("SELECT count(*) FROM production.usage_input").fetchone() == (0,)
    assert a.db.execute("SELECT count(*) FROM production.private_event WHERE source='managed_usage'").fetchone() == (0,)
    assert a.db.execute("SELECT count(*) FROM production.usage_receipt").fetchone() == (1,)
    _deliver(a, a.row)
    _single_link(a)


def _resolve(a, evidence, reason, token=None):
    return a.call(token or a.admin, "POST", f"reconciliation/{evidence}/resolve",
                  json={"attempt_id": str(a.attempt), "reason": reason})


def test_mounted_review_window_and_correction(account):
    a = account
    _terminal(a)
    rows = [{**a.row, "id": str(seconds), "print_id": "manual",
             "at": (a.seen + timedelta(seconds=seconds)).isoformat()} for seconds in (300, 301)]
    for row in rows:
        _receipt(a, row)
    _deliver(a, *rows)
    queue = "reconciliation"
    assert a.call(a.viewer, "HEAD", queue).status_code == 403
    head = a.call(a.admin, "HEAD", queue)
    assert head.status_code == 200 and not head.content
    for query in ("limit=0", "limit=101", "limit=1&limit=2", "after=bad", "other=1"):
        assert a.call(a.admin, "GET", queue + "?" + query).status_code == 422
    items = a.call(a.admin, "GET", queue + "?limit=100").json()["items"]
    assert len(items) == 2
    assert a.call(a.admin, "GET", queue + "?limit=1").json()["items"] == items[:1]
    cursor = items[0]["evidence_id"]
    assert a.call(a.admin, "GET", queue + "?after=" + cursor).json()["items"] == items[1:]
    ids = {item["source_id"]: item["evidence_id"] for item in items}
    assert _resolve(a, ids["300"], "review", a.operator).status_code == 403
    for reason in ("   ", "x"*513):
        assert _resolve(a, ids["300"], reason).status_code == 422
    assert _resolve(a, ids["301"], "too late").status_code == 409
    assert a.db.execute("SELECT count(*) FROM production.usage_link").fetchone() == (0,)
    assert _resolve(a, ids["300"], "x"*512).json() == {"outcome": "ok"}
    assert _resolve(a, ids["300"], "again").json() == {"outcome": "existing"}
    _deliver(a, {**rows[0], "undone": True})
    disputed = a.call(a.admin, "GET", queue).json()["items"]
    undo, = [item for item in disputed if item["status"] == "undone"]
    assert _resolve(a, undo["evidence_id"], "  correction  ").json() == {"outcome": "ok"}
    _deliver(a, *rows, {**rows[0], "undone": True})
    assert a.db.execute(
        "SELECT old.consumed_g,new.consumed_g,new.missing_reason,new.reviewer_id,new.reason "
        "FROM production.usage_input old JOIN production.usage_input new ON old.usage_id=new.correction_of"
    ).fetchall() == [(Decimal("10"), None, "source_undone", a.user, "correction")]
    assert a.db.execute("SELECT count(*) FROM production.private_event WHERE source='managed_usage'").fetchone() == (2,)
    assert [i["source_id"] for i in a.call(a.admin, "GET", queue).json()["items"]] == ["301"]
    assert a.writes == [10] and a.port.get_spool(7)["remaining_weight"] == 90


def test_compacted_answer_does_not_reopen_debit(service, pg_role_conn):  # noqa: F811
    """Age only this synthetic receipt and compact via the real retention operation."""
    key = "report-" + uuid4().hex
    headers = {"Idempotency-Key": key, "X-Spoolwarden-Producer": "hub"}
    path = "spool/1/use"
    body = {"use_weight": 10}
    answer = service.keyed("PUT", path, body, headers)
    assert answer["remaining_weight"] == 90
    assert service.keyed("PUT", path, {"use_weight": 10.0}, headers) == answer
    owner = pg_role_conn("postgres", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        cur.execute("UPDATE inventory.receipt SET created_at=clock_timestamp()-interval '31 days' "
                    "WHERE installation='cutover-test' AND producer='local:hub' AND operation_id=%s "
                    "AND request_digest=%s", (key, receipts.digest(path, body)))
        assert cur.rowcount == 1
        assert receipts.compact_reports(cur, "cutover-test") == 1
    for target, payload, status in [(path, body, 410), (path, {"use_weight": 11}, 409),
                                    (path + "?reverses=original", {"use_weight": -10}, 409)]:
        with pytest.raises(InventoryError) as refused:
            service.keyed("PUT", target, payload, headers)
        assert refused.value.status == status
        if status == 410:
            assert refused.value.body["code"] == "receipt_answer_gone"
    assert service.get("spool/1")["remaining_weight"] == 90
    assert owner.execute("SELECT response,compacted_at IS NOT NULL FROM inventory.receipt "
                         "WHERE operation_id=%s", (key,)).fetchall() == [("", True)]


@pytest.mark.parametrize("account", [True], indirect=True, ids=["sibling"])
def test_competing_review_cannot_reassign_link(account):
    a = account
    _terminal(a)
    row = {**a.row, "print_id": "requires-review"}
    _receipt(a, row)
    _deliver(a, row)
    evidence, = a.db.execute("SELECT evidence_id FROM production.usage_source").fetchone()
    sibling, = a.db.execute("SELECT attempt_id FROM production.attempt WHERE attempt_id<>%s",
                            (a.attempt,)).fetchone()
    start = Barrier(2, timeout=10)

    def review(target):
        start.wait()
        with a.writer.user(hashlib.sha256(a.admin.encode()).digest(), expected_user_id=a.user) as (tx, _):
            return production_usage.resolve(tx, evidence, target, "terminal review")["outcome"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        valid = pool.submit(review, a.attempt)
        other = pool.submit(review, sibling)
        assert valid.result(timeout=30) == "ok"
        assert other.result(timeout=30) == "conflict"
    assert _resolve(a, evidence, "lost answer").json() == {"outcome": "existing"}
    _single_link(a)


def test_observation_failure_and_identity_never_become_confirmed():
    marker = {"inventory_authority": "native-id", "spool_registered": "birth"}
    row = {**marker, "id": "stable", "spool_id": 7, "grams": 10, "observe": False}
    confirmed = usage_links.evidence(row, "bambu", "native-id", marker, 1)
    assert confirmed["status"] == "writer_confirmed"
    for change in ({"observe": True}, {"error": "deduction_uncertain"}, {"grams": -1},
                   {"grams": "NaN"}, {"grams": "0.0001"}, {"grams": 10**12 + 1}):
        fact = usage_links.evidence({**row, **change}, "bambu", "native-id", marker, 1)
        assert fact["status"] == "unknown" and fact["revision"] != confirmed["revision"]
    for current, status in [(None, "unverified"), ({**marker, "spool_registered": "other"}, "identity_mismatch")]:
        fact = usage_links.evidence(row, "bambu", "native-id", current, 1)
        assert fact["status"] == status and fact["revision"] == confirmed["revision"]
    assert usage_links.evidence(row, "klipper", "native-id", marker, 1)["status"] == "unknown"


def test_default_page_and_pool_visibility(account):
    a = account
    a.db.execute("UPDATE production.printer_profile SET pool_id='bench', revision=revision+1 "
                 "WHERE printer_id=%s", (a.printer,))
    # Rebind the endpoint revision after the profile change before admitting the receipts.
    a.enrollment, moment = a.db.execute(
        "SELECT generation,clock_timestamp() FROM production.endpoint_target_revision "
        "WHERE kind='physical' AND target_id=%s", (a.printer,)
    ).fetchone()
    rows = [{**a.row, "id": str(index), "at": moment.isoformat(), "observe": True} for index in range(51)]
    for row in rows:
        _receipt(a, row)
    _deliver(a, *rows)
    a.db.execute("INSERT INTO production.scope_domain VALUES('lab','site','work')")
    a.db.execute("INSERT INTO production.scope_project_map VALUES(%s,'','lab','site','work')", (a.user,))
    a.db.execute("INSERT INTO production.scope_pool_map VALUES(%s,'','bench','review')", (a.user,))
    a.db.execute("INSERT INTO production.scope_membership VALUES(%s,'lab','site','work','')", (a.user,))
    a.db.execute("INSERT INTO production.scope_deployment(enabled) VALUES(true)")

    def page(token, query=""):
        reply = a.call(token, "GET", "reconciliation" + query)
        assert reply.status_code == 200
        return reply.json()["items"]

    assert page(a.admin) == []
    a.db.execute("INSERT INTO production.scope_membership VALUES(%s,'lab','site','work','review')", (a.user,))
    first = page(a.admin)
    assert len(first) == 50
    rest = page(a.admin, "?after=" + first[-1]["evidence_id"])
    assert len(rest) == 1
    assert {i["source_id"] for i in first + rest} == {row["id"] for row in rows}
    assert {i["status"] for i in first + rest} == {"unknown"}
    assert a.db.execute("SELECT count(*) FROM production.usage_input").fetchone() == (0,)
    assert a.writes == [10] and a.port.get_spool(7)["remaining_weight"] == 90


@pytest.mark.parametrize("uploads", ["observe_only"], indirect=True)
def test_disabled_review_is_unavailable(uploads):  # noqa: F811
    call, db, operator, _, _ = uploads
    reply = call(operator, "GET", "reconciliation")
    assert reply.status_code == 503 and reply.json()["error"] == "unavailable"
    assert db.execute("SELECT count(*) FROM production.usage_link").fetchone() == (0,)
