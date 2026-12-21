"""T04-3 review points: a use from a read-write client entry has its receipt, an over-long resend key is refused, a
failed read of the client list is remembered, and an apply migrates before it plans."""
from __future__ import annotations

import pytest

from spoolwarden import apply, datastore_mode as dm, inventory_api_clients as clients_mod, moved_store
from spoolwarden import moonraker_takeover as takeover, native_inventory_service as nis
from spoolwarden.cli import context
from test_w01_t03_4 import pg  # noqa: F401  (fixture: the PostgreSQL inventory provider)
from test_w01_t04_3 import LISTENER_PRINTER, SPOOL, _left, _receipts, printer_listener  # noqa: F401


def test_a_use_from_a_read_write_client_entry_has_one_receipt(printer_listener, pg, tmp_path, pg_role_conn):
    from starlette.testclient import TestClient

    entry = clients_mod.ClientList(clients_mod.BIND,
                                   (clients_mod.Client(LISTENER_PRINTER, "Moonraker", clients_mod.READ_WRITE),))
    app = nis.create_app(tmp_path / "inventory.db", legacy_policy=tmp_path / "policy.json", provider=pg,
                         api_clients=lambda: entry)
    with TestClient(app, base_url=f"http://print-hub.home.arpa:{takeover.PORT}", client=(LISTENER_PRINTER, 4000)) as tool:
        for _ in range(2):
            assert tool.put(f"{SPOOL}/1/use", json={"use_length": 1000},
                            headers={"Idempotency-Key": "report-1"}).status_code == 200
        assert len(_receipts(pg_role_conn)) == 1 and 96.9 < _left(tool) < 97.1
        long = tool.put(f"{SPOOL}/1/use", json={"use_length": 10}, headers={"Idempotency-Key": "k" * 201})
        assert long.status_code == 422 and len(_receipts(pg_role_conn)) == 1


def test_a_failed_read_of_the_client_list_is_not_repeated_at_once(monkeypatch):
    reads = []  # one entry for each read

    def fail(_path):
        reads.append(1)
        raise OSError("away")

    monkeypatch.setattr(nis, "_listener_clients", fail)
    read = nis.clients_from_file(None)
    for _ in range(3):
        with pytest.raises(OSError):
            read()
    assert len(reads) == 1


def test_an_apply_migrates_before_it_plans_when_the_database_refuses(monkeypatch):
    ran = []  # the actions executed before the second plan
    plans = [moved_store.Unreachable("older schema", reason="test"), ["planned"]]

    def plan(_cfg):
        answer = plans.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(apply, "plan", plan)
    monkeypatch.setattr(apply, "execute", lambda actions, **_kw: ran.extend(a.kind for a in actions))
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG))
    monkeypatch.setattr(context.modules, "enabled", lambda _cfg: frozenset({"enterprise"}))
    assert context._plan_after_migration({}) == ["planned"]
    assert ran == ["datastore_record", "enterprise_db_prep", "enterprise_db"]


def test_an_old_keyless_report_loses_its_answer_and_keeps_its_key(printer_listener, pg_role_conn):
    from spoolwarden.enterprise.store.inventory_repo import receipts

    assert printer_listener.put(f"{SPOOL}/1/use", json={"use_length": 10}).status_code == 200
    assert printer_listener.put(f"{SPOOL}/1/use", json={"use_length": 10},
                                headers={"Idempotency-Key": "report-own"}).status_code == 200
    conn = pg_role_conn("postgres", autocommit=True)
    conn.execute("UPDATE inventory.receipt SET created_at = created_at - interval '31 days'")
    with conn.cursor() as cursor:
        receipts.compact_reports(cursor, "cutover-test")
    rows = conn.execute("SELECT operation_id = 'report-own', response = '', compacted_at IS NOT NULL"
                        " FROM inventory.receipt ORDER BY 1").fetchall()
    assert rows == [(False, True, True), (True, False, False)]
