"""T03-4: the native inventory on PostgreSQL. The same calls run on the SQLite store and on the PostgreSQL store, so a
difference between them shows; then what only the database has: writers at once, the write gate, the Hub's identity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading

import psycopg
import pytest
from starlette.testclient import TestClient

from spoolwarden import inventory_identity, inventory_meta, inventory_port, native_inventory_service as nis
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider, reports, selection
from spoolwarden.inventory import observations
from spoolwarden.inventory.sqlite_repository import SqliteStoreProvider
from spoolwarden.inventory_client import InventoryError
from spoolwarden.enterprise.store.inventory_repo.records import PostgresRepository
from spoolwarden.inventory_database import InventoryInUse, NativeInventory, create_empty
from test_w01_t03_1 import SCRIPT, _replay, _without_times

@pytest.fixture
def pg(pg_db):
    """The PostgreSQL provider on a fresh database."""
    provider = PostgresStoreProvider()
    yield provider
    provider.close()


@pytest.fixture
def both(tmp_path, pg):
    """(SQLite provider, PostgreSQL provider), each on an empty inventory."""
    path = tmp_path / "inventory.db"
    create_empty(path)
    meta = tmp_path / inventory_meta.PATH.name
    inventory_meta.create(meta)
    with pg.open_meta(write=True) as fields:      # the built-in fields, as the SQLite meta file starts with them
        with fields.transaction():
            for entity, key, kind in inventory_meta.KIT_FIELDS:
                fields.add_field(entity, key, {"name": key, "order": 0, "unit": None, "field_type": kind,
                                               "default_value": None, "choices": None, "multi_choice": None})
    return SqliteStoreProvider(path, meta), pg


def _fill(inventory: NativeInventory) -> None:
    """Records with sparse ids, an archived spool, missing values, mixed cases and numbers where texts are usual."""
    for name in ("beta", "Alpha", "gone", "Zed"):
        inventory.create_vendor({"name": name})
    inventory.delete_vendor(3)
    inventory.create_filament({"name": "PLA_100%", "vendor_id": 1, "material": "PLA", "weight": 1000, "density": 1.24,
                               "diameter": 1.75})
    inventory.create_filament({"name": "petg", "vendor_id": 2, "material": "PETG"})
    inventory.create_filament({"material": "ABS"})
    inventory.create_spool({"filament_id": 1, "location": "Shelf A", "remaining_weight": 500})
    inventory.create_spool({"filament_id": 2, "location": "shelf b", "lot_nr": "7"})
    inventory.create_spool({"filament_id": 3, "extra": {"nfc_id": "\"04AABBCC\"", "Grün": "ä"}})
    inventory.create_spool({"filament_id": 1, "location": "", "comment": 12})
    inventory.archive_spool(2)


# lists a client asks for: (kind, page arguments)
LISTS = tuple(("spool", {"filters": filters, "sort": sort, "allow_archived": allowed}) for filters, sort, allowed in (
    ({}, "id:asc", False), ({}, "location:asc", True), ({}, "location:desc", True),
    ({}, "filament.name:asc,remaining_weight:desc", True), ({}, "filament.vendor.name:desc", True),
    ({"location": "SHELF"}, "id:desc", True), ({"location": '"Shelf A",'}, "id:asc", True),
    ({"filament.id": "1,3"}, "comment:asc", True), ({"filament_name": "a_1"}, "id:asc", False),
    ({"vendor_name": "alp"}, "id:asc", True), ({"lot_nr": "7"}, "id:asc", True),
)) + (("spool", {"sort": "name", "allow_archived": True}), ("filament", {"sort": "name:desc"}),
      ("vendor", {"sort": "name", "limit": 2, "offset": 1}), ("filament", {"filters": {"vendor.id": "2"}}))


def _read_everything(inventory: NativeInventory):
    answers = [(kind, _without_times(list(inventory.page(kind, **asked)))) for kind, asked in LISTS]
    answers += [inventory.lookup(name) for name in ("location", "material", "lot-number")]
    answers += [_without_times(list(inventory.export_rows(kind))) for kind in ("spools", "filaments")]
    answers.append(inventory.nfc_identity("4:aa:bb:cc"))
    return answers


def test_both_stores_give_the_same_records_lists_and_lookups(both):
    answers = []
    for provider in both:
        with provider.open() as repo:
            inventory = NativeInventory(repo, compat=True)
            _fill(inventory)
            answers.append(_read_everything(inventory))
    for number, (lite, postgres) in enumerate(zip(*answers)):
        assert postgres == lite, number


def _without_store(answers):
    """The answers without `db_type`, which names the store and so differs."""
    return [(method, path, status, {k: v for k, v in body.items() if k != "db_type"} if isinstance(body, dict) else body,
             total) for method, path, status, body, total in answers]


def test_the_service_answers_the_same_on_both_stores(both, tmp_path, inventory_api):
    lite, postgres = both
    database = tmp_path / "inventory.db"
    first = _without_store(_replay(nis.create_app(database, provider=lite), inventory_api))
    assert _without_store(_replay(nis.create_app(database, provider=postgres), inventory_api)) == first
    assert len(first) == len(SCRIPT)


def test_a_deleted_top_id_is_not_given_again(both):
    for provider in both:
        with provider.open() as repo:
            inventory = NativeInventory(repo)
            inventory.create_vendor({"name": "a"})
            inventory.create_vendor({"name": "b"})
            inventory.delete_vendor(2)
            assert inventory.create_vendor({"name": "c"})["id"] == 3


def test_a_broken_reference_and_a_used_record_change_nothing(both):
    for provider in both:
        with provider.open() as repo:
            inventory = NativeInventory(repo)
            _fill(inventory)
            before = _without_times(inventory.list_spools(archived=True))
            with pytest.raises(InventoryInUse):
                inventory.delete_filament(1)
            with pytest.raises(Exception, match="missing inventory filament"):
                inventory.create_spool({"filament_id": 99})
            assert _without_times(inventory.list_spools(archived=True)) == before


def _at_once(provider, count, work):
    def one(number):
        with provider.open() as repo:
            return work(NativeInventory(repo), number)
    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(one, range(count)))


def test_debits_at_once_all_count(pg):
    with pg.open() as repo:
        _fill(NativeInventory(repo))
    _at_once(pg, 4, lambda inventory, _: [inventory.record_usage(1, 1.0) for _ in range(5)])
    with pg.open() as repo:
        assert NativeInventory(repo).get_spool(1)["remaining_weight"] == 480


def test_one_save_sent_several_times_at_once_makes_one_spool(pg):
    with pg.open() as repo:
        NativeInventory(repo).create_filament({"name": "PLA"})
    made = _at_once(pg, 4, lambda inventory, _: inventory.save_spool_once(
        {"filament_id": 1}, save="a" * 64, number=0, digest="b" * 64))
    assert {spool["id"] for spool in made} == {1} and sum("replayed" in spool for spool in made) == 3
    with pg.open() as repo:
        assert [s["number"] for s in NativeInventory(repo).saved_spools("a" * 64)] == [0]


@pytest.mark.parametrize("expires,admitted", [("now() + interval '1 hour'", False), ("NULL", False),
                                              ("now() - interval '1 second'", True)], ids=["open", "no-end", "ran-out"])
def test_a_maintenance_window_holds_writes_back_and_not_reads(pg, pg_role_conn, expires, admitted):
    owner = pg_role_conn("postgres", autocommit=True)
    owner.execute(f"UPDATE inventory.write_gate SET state = 'maintenance', expires = {expires}")
    with pg.open() as repo:
        inventory = NativeInventory(repo)
        assert inventory.list_vendors() == []
        if admitted:
            assert inventory.create_vendor({"name": "a"})["id"] == 1
        else:
            with pytest.raises(InventoryError) as refused:
                inventory.create_vendor({"name": "a"})
            assert refused.value.status == 503
            assert inventory.list_vendors() == []


def test_observations_answer_the_same_on_both_stores(pg):
    spools = [{"id": n, "registered": f"r{n}", "filament": {"vendor": {"id": 1, "name": "Acme"}}} for n in (1, 2, 3)]
    weighed = {"line": "basic", "construction": "card", "revision": "1", "confirmed_empty": True, "uncertainty_g": 1}
    filament = {"name": "PLA", "material": "PLA", "vendor": {"id": 1, "name": "Acme"}}
    rating = {"adhesion": 5, "stringing": 4, "dimensions": 3, "quality": 2, "nozzle_mm": 0.4, "printer": "p",
              "preset": "q", "conditions": "dry"}

    def run(tare, ratings):
        weights = [tare("a", spool, {**weighed, "measured_g": 200 + spool["id"]}, add=True) for spool in spools]
        with pytest.raises(ValueError, match="already contributed"):
            tare("a", spools[0], {**weighed, "measured_g": 200}, add=True)
        for entry in ("one", "two"):
            ratings("a", filament, {**rating, "entry": entry}, add=True)
        found = ratings("a", filament, {})
        for group in found["groups"]:
            for observation in group["observations"]:
                observation.pop("at")
        return weights, found

    lite = run(observations.tare, observations.ratings)
    with pg.open_observations() as repo:
        postgres = run(lambda *a, **k: observations.tare_in(repo, *a, **k),
                       lambda *a, **k: observations.ratings_in(repo, *a, **k))
    assert postgres == lite


def test_the_observation_route_exists_only_where_the_store_keeps_them(both, tmp_path, inventory_api):
    body = {"authority": "a", "record": {"id": 1, "filament": {"vendor": {"id": 1, "name": "Acme"}}}, "add": False,
            "body": {"line": "l", "construction": "c", "revision": "r"}}
    expected = {SqliteStoreProvider: 404, PostgresStoreProvider: 200}    # the status each store gives
    for provider in both:
        app = nis.create_app(tmp_path / "inventory.db", provider=provider)
        with TestClient(app, base_url="http://localhost") as client:
            answer = client.post(inventory_api + "observations/tare", json=body)
        assert answer.status_code == expected[type(provider)], answer.text


def test_the_dataset_id_follows_the_cutover_and_the_rotation_without_a_file(pg_store, monkeypatch):
    cutover = ["cut-1"]     # the cutover the mode record names
    monkeypatch.setattr(inventory_identity, "_in_database", lambda demo_mode: True)
    monkeypatch.setattr(inventory_identity, "_cutover_id", lambda: cutover[0])
    monkeypatch.setattr(inventory_identity, "validate_selection", lambda cfg: None)
    cfg = {"inventory_backend": "spoolman", "spoolman_url": "http://spools.invalid"}
    kind, url = cfg.values()

    def now():
        return inventory_identity.dataset_id(kind, url, False)

    first = now()
    assert now() == first == inventory_identity.peek_dataset_id(kind, url, False)
    second = inventory_identity.rotate(cfg, expected=first)
    assert second != first and now() == second
    with pytest.raises(ValueError, match="generation changed"):
        inventory_identity.rotate(cfg, expected=first)
    cutover[0] = "cut-2"
    assert now() != second
    assert not inventory_identity._epoch_path(kind, url, False).exists()
    with store.get("service").read.plain() as tx:
        assert selection.generation(tx, inventory_identity.selection_key(kind, url, False)) == 1


def test_an_import_report_comes_back_as_it_went_in(pg_db, pg_role_conn):
    report = {"kind": "file", "finished": "2026-01-01T00:00:00+00:00", "difference": None,
              "identity": {"kind": "native", "url": None, "version": "1", "cert_sha256": None, "file_sha256": "f"},
              "counts": {"vendors": 1, "filaments": 2, "spools": 3}, "fields": {"added": ["a"]},
              "settings": {"imported": []}, "anomalies": {"shared_nfc": [[1, 2]]}, "printers": ["p"],
              "printers_pending": [], "notes": ["n"]}
    owner = pg_role_conn("postgres")
    with owner.cursor() as cursor:
        cursor.execute("SET TIME ZONE 'UTC'")
        reports.add(cursor, report)
        assert reports.newest(cursor) == report


def test_field_writes_at_once_all_succeed(pg, tmp_path, inventory_api):
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=pg), base_url="http://localhost") as client:
        def add(number):
            return client.post(f"{inventory_api}field/spool/at_once_{number}",
                               json={"name": str(number), "field_type": "text"}).status_code
        with ThreadPoolExecutor(max_workers=5) as pool:
            assert list(pool.map(add, range(5))) == [200] * 5


def test_lists_and_debits_at_once_both_answer(pg):
    with pg.open() as repo:
        _fill(NativeInventory(repo))

    def work(number):
        opened = pg.open_reads if number % 2 else pg.open
        with opened() as repo:
            inventory = NativeInventory(repo)
            return [inventory.page("spool") if number % 2 else inventory.record_usage(1, 1.0) for _ in range(5)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(work, range(6)))
    with pg.open_reads() as repo:
        assert NativeInventory(repo).get_spool(1)["remaining_weight"] == 485


def test_two_services_on_the_same_roles_both_work(pg):
    second = PostgresStoreProvider()
    try:
        for number, provider in enumerate((pg, second)):
            with provider.open() as repo:
                NativeInventory(repo).create_vendor({"name": str(number)})
            with provider.open_reads() as repo:
                assert len(NativeInventory(repo).list_vendors()) == number + 1
    finally:
        second.close()


@pytest.mark.parametrize("writing", [True, False])
def test_a_stored_write_is_not_reported_failed_when_the_identity_cannot_be_read(monkeypatch, writing):
    reads = []      # how often the identity was asked for

    def identity(*args):
        reads.append(args)
        if len(reads) > 1:
            raise OSError("the database does not answer")
        return "a" * 64
    monkeypatch.setattr(inventory_identity, "dataset_id", identity)
    client = type("Client", (), {"inventory_backend_key": "native", "base_url": "http://localhost"})()
    observe = inventory_port.inventory_provider(client)._observe
    if writing:
        assert observe(lambda: {"id": 1}, writing=True) == {"id": 1}
    else:
        with pytest.raises(OSError):
            observe(lambda: {"id": 1})


_PAGE_STATEMENTS = 4      # most SQL statements one page of spools may send, however many spools or rows it has


def test_the_time_of_a_list_of_5000_spools(both, capsys, monkeypatch):
    import time

    times = {}      # seconds for one page of each store
    statements, execute = [], psycopg.Cursor.execute      # one entry for each SQL statement sent to PostgreSQL

    def counted(cursor, *args, **kwargs):
        statements.append(args[0])
        return execute(cursor, *args, **kwargs)
    for name, provider in zip(("sqlite", "postgresql"), both):
        with provider.open() as repo:
            inventory = NativeInventory(repo, compat=True)      # a client's sort, by location
            for number in range(200):
                inventory.create_filament({"name": f"PLA {number}", "material": "PLA", "weight": 1000, "density": 1.24,
                                           "diameter": 1.75, "comment": "x" * 200})
            payload = json.dumps({"initial_weight": 1000, "remaining_weight": 1, "used_weight": 999,
                                  "location": "Shelf A", "lot_nr": "lot", "comment": "x" * 200,
                                  "registered": "2026-01-01T00:00:00+00:00", "extra": {"nfc_id": "\"04AABBCCDD\""}})
            with repo.write():
                for number in range(5000):
                    repo.insert("spool", {"filament_id": number % 200 + 1, "payload": payload})
            with monkeypatch.context() as patch:
                patch.setattr(psycopg.Cursor, "execute", counted)
                start = time.perf_counter()
                page, total = inventory.page("spool", limit=50, sort="location:asc", filters={})
                times[name] = time.perf_counter() - start
            assert (len(page), total) == (50, 5000)
    with capsys.disabled():
        print(f"\npage of 50 of 5000 spools, seconds: {times}, PostgreSQL statements: {len(statements)}")
    assert 0 < len(statements) <= _PAGE_STATEMENTS, statements


def test_one_save_sent_twice_at_once_makes_one_spool(pg, monkeypatch):
    with pg.open() as repo:
        filament = NativeInventory(repo).create_filament({"name": "PLA"})["id"]
    both_looked = threading.Barrier(2)      # neither writer creates before both found no spool
    waited = threading.local()              # a writer waits on its first lookup only
    look = PostgresRepository.spool_by_save

    def looked(repo, save, number):
        row = look(repo, save, number)
        if not getattr(waited, "done", False):
            waited.done = True
            both_looked.wait(timeout=10)
        return row

    monkeypatch.setattr(PostgresRepository, "spool_by_save", looked)

    def save(_):
        with pg.open() as repo:
            return NativeInventory(repo).save_spool_once({"filament_id": filament}, save="5" * 64, number=0, digest="d" * 64)

    with ThreadPoolExecutor(max_workers=2) as pool:
        made = list(pool.map(save, range(2)))
    assert made[0]["id"] == made[1]["id"] and sorted(bool(one.get("replayed")) for one in made) == [False, True]


def test_every_private_key_of_a_spool_is_hidden_kept_and_never_a_clients(both):
    for provider in both:
        with provider.open() as repo:
            inventory = NativeInventory(repo, compat=True)
            inventory.create_filament({"name": "PLA"})
            made = inventory.save_spool_once({"filament_id": 1, "_sw_sent": 1}, save="a" * 64, number=0, digest="b" * 64)
            with repo.write():
                stored = json.loads(repo.payload("spool", 1))
                assert "_sw_sent" not in stored
                stored["_sw_other"] = "kept"
                repo.update("spool", 1, {"filament_id": 1, "payload": json.dumps(stored)})
            answers = [made, inventory.update_spool(1, {"comment": "x", "_sw_other": "theirs", "_sw_new": 1}),
                       inventory.record_usage(1, 1.0), inventory.get_spool(1), *inventory.list_spools(),
                       *inventory.export_rows("spools")]
            assert not [name for row in answers for name in row if name.startswith("_sw_")]
            after = json.loads(repo.payload("spool", 1))
            assert {name: value for name, value in after.items() if name.startswith("_sw_")} == {
                "_sw_save": stored["_sw_save"], "_sw_other": "kept"}
