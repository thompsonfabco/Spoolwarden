"""T03-3: a keyed write of the native inventory is done once. The rows of the receipt contract (datastore-mode section
5) on PostgreSQL, through the service's routes, and the Hub's outbox."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import native_inventory_service as nis
from spoolwarden.inventory import outbox
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory
from test_w01_t03_4 import pg  # noqa: F401  (fixture)


@pytest.fixture
def stock(pg, tmp_path, monkeypatch):
    """A service factory on PostgreSQL with spool 1 (100 g left) and spool 2; each call is a restart."""
    with pg.open() as repo:
        inventory = NativeInventory(repo)
        inventory.create_filament({"name": "PLA", "weight": 1000})
        for _ in range(2):
            inventory.create_spool({"filament_id": 1, "remaining_weight": 100})

    monkeypatch.setattr(nis, "_installation", lambda: "cutover-test")

    def client():
        return TestClient(nis.create_app(tmp_path / "inventory.db", provider=pg), base_url="http://localhost")
    return client


def _use(client, inventory_api, grams, key, spool=1, reverses=None):
    return client.put(f"{inventory_api}spool/{spool}/use", json={"use_weight": grams},
                      headers={"Idempotency-Key": key} if key else {},
                      params={"reverses": reverses} if reverses else {})


def _left(client, inventory_api, spool=1):
    return client.get(f"{inventory_api}spool/{spool}").json()["remaining_weight"]


def _receipts(pg_role_conn) -> int:
    return pg_role_conn("postgres", autocommit=True).execute("SELECT count(*) FROM inventory.receipt").fetchone()[0]


def test_one_key_sent_at_once_and_after_a_restart_debits_once(stock, inventory_api, pg_role_conn):
    with stock() as client:
        with ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(lambda _: _use(client, inventory_api, 3, "K1"), range(4)))
    with stock() as client:
        answers.append(_use(client, inventory_api, 3.0, "K1"))
        assert [a.status_code for a in answers] == [200] * 5
        assert all(a.json() == answers[0].json() for a in answers)
        assert _left(client, inventory_api) == 97 and _receipts(pg_role_conn) == 1


def test_a_key_with_another_request_conflicts_and_another_key_counts(stock, inventory_api):
    with stock() as client:
        assert _use(client, inventory_api, 3, "K1").status_code == 200
        assert _use(client, inventory_api, 4, "K1").status_code == 409
        assert _use(client, inventory_api, 3, "K1", spool=2).status_code == 409
        assert (_left(client, inventory_api), _left(client, inventory_api, 2)) == (97, 100)
        assert _use(client, inventory_api, 3, "K2").status_code == 200
        assert _left(client, inventory_api) == 94


def test_a_failure_before_the_receipt_leaves_nothing_and_the_retry_counts_once(stock, inventory_api, pg_role_conn,
                                                                             monkeypatch):
    real = NativeInventory.record_usage

    def fail_after(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise InventoryError("broken after the write", status=422)

    with stock() as client:
        monkeypatch.setattr(NativeInventory, "record_usage", fail_after)
        assert _use(client, inventory_api, 3, "K1").status_code == 422
        assert _left(client, inventory_api) == 100 and _receipts(pg_role_conn) == 0
        monkeypatch.setattr(NativeInventory, "record_usage", real)
        assert _use(client, inventory_api, 3, "K1").status_code == 200
        assert _left(client, inventory_api) == 97 and _receipts(pg_role_conn) == 1


def test_a_use_is_given_back_once(stock, inventory_api):
    with stock() as client:
        assert _use(client, inventory_api, 3, "K1").status_code == 200
        assert _use(client, inventory_api, -2, "U0", reverses="K1").status_code == 409     # not what was used
        assert _use(client, inventory_api, -3, "U1", reverses="K1").status_code == 200
        assert _use(client, inventory_api, -3, "U1", reverses="K1").status_code == 200     # the same credit again
        assert _use(client, inventory_api, -3, "U2", reverses="K1").status_code == 409
        assert _left(client, inventory_api) == 100


def test_a_measurement_sent_again_answers_as_the_first_time(stock, inventory_api):
    with stock() as client:
        def measure():
            return client.patch(inventory_api + "spool/1", json={"remaining_weight": 80},
                                headers={"Idempotency-Key": "M1"})
        first = measure().json()
        assert _use(client, inventory_api, 3, "K1").status_code == 200
        assert measure().json() == first and first["remaining_weight"] == 80
        assert _left(client, inventory_api) == 77


def test_a_spool_created_under_a_key_is_made_once(stock, inventory_api):
    with stock() as client:
        def create():
            return client.post(inventory_api + "spool", json={"filament_id": 1}, headers={"Idempotency-Key": "C1"})
        assert create().json() == create().json()
        assert len(client.get(inventory_api + "spool").json()) == 3


def test_without_a_key_each_request_counts(stock, inventory_api, pg_role_conn):
    with stock() as client:
        assert [_use(client, inventory_api, 3, None).status_code for _ in range(2)] == [200, 200]
        assert _left(client, inventory_api) == 94 and _receipts(pg_role_conn) == 0


def test_an_unanswered_request_stays_and_is_sent_again_under_its_key(moved_pg, monkeypatch):  # noqa: F811
    calls, answers = [], []     # what was sent; what the service does with each, in order

    class Service:
        def keyed(self, method, path, body, headers):
            calls.append((method, path, body, headers["Idempotency-Key"]))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(outbox, "_service", Service)
    here, other = "a" * 64, "b" * 64
    answers.append(InventoryError("no answer", status=None))
    with pytest.raises(InventoryError):
        outbox.send("K1", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id=here)
    with pytest.raises(InventoryError, match="another request"):
        outbox.send("K1", "PUT", "spool/1/use", {"use_weight": 4}, dataset_id=here)
    assert outbox.resend_pending(other) == 0 and len(calls) == 1
    answers.append({"id": 1})
    assert outbox.resend_pending(here) == 1 and calls[1] == calls[0]
    assert outbox.resend_pending(here) == 0
    answers.append(InventoryError("refused", status=422))
    with pytest.raises(InventoryError):
        outbox.send("K2", "PUT", "spool/9/use", {"use_weight": 3}, dataset_id=here)
    assert outbox.resend_pending(here) == 0 and len(calls) == 3


def test_a_length_used_is_given_back(stock, inventory_api):
    with stock() as client:
        client.patch(inventory_api + "filament/1", json={"density": 1.24, "diameter": 1.75})

        def use(length, key, params=None):
            return client.put(inventory_api + "spool/1/use", json={"use_length": length},
                              headers={"Idempotency-Key": key}, params=params or {})
        assert use(1000, "K1").status_code == 200 and _left(client, inventory_api) < 100
        assert use(-1000, "U0").status_code == 422
        assert use(-1000, "U1", {"reverses": "K1"}).status_code == 200
        assert _left(client, inventory_api) == 100


def test_two_reversals_at_once_give_back_once(stock, inventory_api):
    with stock() as client:
        _use(client, inventory_api, 3, "K1")
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(lambda key: _use(client, inventory_api, -3, key, reverses="K1").status_code, ("U1", "U2")))
        assert sorted(codes) == [200, 409] and _left(client, inventory_api) == 100


def test_a_key_that_cannot_be_kept_is_refused(stock, inventory_api):
    with stock() as client:
        headers = {"Idempotency-Key": "K1"}
        assert client.delete(inventory_api + "spool/1", headers=headers).status_code == 422
        assert client.post(inventory_api + "setting/currency", json={"value": "EUR"}, headers=headers).status_code == 422


def _service(monkeypatch, answers):
    """A service that gives `answers` in order; the calls it got."""
    calls = []      # the keys sent

    class Service:
        def keyed(self, method, path, body, headers):
            calls.append(headers["Idempotency-Key"])
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(outbox, "_service", Service)
    return calls


def test_an_undo_waits_for_its_use(moved_pg, monkeypatch):  # noqa: F811
    lost = InventoryError("no answer", status=None)
    answers = [lost, lost]      # the use, and its resend before the undo
    calls = _service(monkeypatch, answers)
    here = "a" * 64
    for key, grams, reverses in (("K1", 3, None), ("U1", -3, "K1")):
        with pytest.raises(InventoryError):
            outbox.send(key, "PUT", "spool/1/use", {"use_weight": grams}, dataset_id=here, reverses=reverses)
    assert calls == ["K1", "K1"]
    answers += [{"id": 1}, {"id": 1}]
    assert outbox.resend_pending(here) == 2 and calls == ["K1", "K1", "K1", "U1"]


def test_a_blocked_spool_does_not_block_the_others(moved_pg, monkeypatch):  # noqa: F811
    broken = InventoryError("server error", status=500)
    answers = [broken, broken]
    calls = _service(monkeypatch, answers)
    here = "a" * 64
    for key, spool in (("K1", 1), ("K2", 2)):
        with pytest.raises(InventoryError):
            outbox.send(key, "PUT", f"spool/{spool}/use", {"use_weight": 3}, dataset_id=here)
    answers += [broken, {"id": 2}]
    assert outbox.resend_pending(here) == 1 and calls[-2:] == ["K1", "K2"]


def test_the_demo_and_a_changed_inventory_send_nothing(moved_pg, monkeypatch):  # noqa: F811
    calls = _service(monkeypatch, [InventoryError("no answer", status=None)])
    with pytest.raises(InventoryError):
        outbox.send("K1", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id="a" * 64)
    with pytest.raises(InventoryError, match="another inventory"):
        outbox.send("K1", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id="b" * 64)
    monkeypatch.setattr(outbox.demo, "is_on", lambda: True)
    assert outbox.resend_pending("a" * 64) == 0 and calls == ["K1"]
    with pytest.raises(InventoryError, match="demo"):
        outbox.send("K2", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id="a" * 64)


@pytest.mark.parametrize("answer", [{"id": 1}, InventoryError("no such spool", status=404)])
def test_the_demo_switched_on_during_a_send_marks_nothing(moved_pg, monkeypatch, answer):  # noqa: F811
    on = []             # not empty once the demo is on
    calls = []          # the keys sent
    lost = [True]       # the first request gets no answer

    class Service:
        def keyed(self, method, path, body, headers):
            calls.append(headers["Idempotency-Key"])
            if lost:
                lost.pop()
                raise InventoryError("no answer", status=None)
            on.append(True)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(outbox, "_service", Service)
    monkeypatch.setattr(outbox.demo, "is_on", lambda: bool(on))
    here = "a" * 64
    with pytest.raises(InventoryError):
        outbox.send("K1", "PUT", "spool/1/use", {"use_weight": 3}, dataset_id=here)
    assert outbox.resend_pending(here) == 0 and calls == ["K1", "K1"]
    on.clear()
    with pytest.raises(InventoryError) as stopped:
        outbox.send("K2", "PUT", "spool/2/use", {"use_weight": 3}, dataset_id=here)
    assert (stopped.value.status, stopped.value.unsure) == (503, True)
    on.clear()
    assert [row[1] for row in outbox._queue(here)] == ["K1", "K2"]
