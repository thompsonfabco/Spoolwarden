import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden.inventory_database import import_inventory
from spoolwarden.inventory_database import NativeInventory
from spoolwarden.inventory_port import inventory_provider


def test_operator_snapshot_roundtrip_with_open_wal(tmp_path):
    from contextlib import closing

    script = Path(__file__).resolve().parents[2] / "tools" / "inventory-snapshot.py"
    live = tmp_path / "live.db"
    snapshot = tmp_path / "snapshot.db"
    def run(*args):
        return subprocess.run([sys.executable, script, *args], capture_output=True, timeout=20)
    with closing(sqlite3.connect(live)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        import_inventory(db, vendors=[], filaments=[{"id": 12}], spools=[])
        inv = NativeInventory(db)
        inv.create_spool({"filament_id": 12, "initial_weight": 80})
        assert run("backup", live, snapshot).returncode == 0
        inv.record_usage(1, 6)
        assert run("backup", live, snapshot).returncode != 0
        assert run("restore", snapshot, live).returncode == 0
        assert inv.get_spool(1)["remaining_weight"] == 80
        assert run("restore", live, live).returncode != 0
        invalid = tmp_path / "invalid.db"
        with closing(sqlite3.connect(invalid)) as bad:
            bad.execute("CREATE TABLE not_inventory(x)")
        assert run("restore", invalid, live).returncode != 0
        assert inv.get_spool(1)["remaining_weight"] == 80


def test_native_inventory_import_preserves_archived_spools_ids_and_metadata(tmp_path):
    path = tmp_path / "inventory.db"
    db = sqlite3.connect(path)
    records = dict(vendors=[{"id": 9, "name": "Vendor"}],
                   filaments=[{"id": 21, "vendor": {"id": 9}, "extra": {"batch": "x"}}],
                   spools=[{"id": 73, "filament": {"id": 21}, "archived": True, "used_weight": 39.2}])
    import_inventory(db, **records)
    db.close()
    with sqlite3.connect(path) as reopened:
        assert reopened.execute("SELECT s.id, f.id, v.id, json_extract(s.payload, '$.archived'), "
                                "json_extract(s.payload, '$.used_weight'), json_extract(f.payload, '$.extra.batch') "
                                "FROM spool s JOIN filament f ON f.id=s.filament_id "
                                "JOIN vendor v ON v.id=f.vendor_id").fetchone() == (73, 21, 9, 1, 39.2, "x")
        with pytest.raises(ValueError, match="empty"):
            import_inventory(reopened, **records)


@pytest.mark.parametrize("spools", [
    [{"id": 11, "filament_id": 99}],
    [{"id": 11, "filament_id": 1}, {"id": 11, "filament_id": 1}],
    [{"id": 11, "filament_id": 1, "filament": {"id": 2}}],
])
def test_native_inventory_import_rolls_back_and_can_retry(spools):
    with sqlite3.connect(":memory:") as db:
        with pytest.raises((sqlite3.IntegrityError, ValueError)):
            import_inventory(db, vendors=[], filaments=[{"id": 1}], spools=spools)
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == []
        import_inventory(db, vendors=[], filaments=[{"id": 1}], spools=[{"id": 2, "filament_id": 1}])


def test_native_semantic_operations_and_concurrent_usage(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        native = NativeInventory(db)
        assert inventory_provider(native) is native
        vendor = native.create_vendor({"name": "Workshop"})
        filament = native.create_filament({"vendor_id": vendor["id"], "weight": 100})
        spool = native.create_spool({"filament_id": filament["id"]})
        sid = spool["id"]
        assert spool["filament"]["vendor"] == vendor
        assert native.update_filament(filament["id"], {"name": "PLA"})["vendor"] == vendor
        native.update_spool(sid, {"archived": True})
        assert native.list_spools() == []
        assert native.list_spools(archived=True)[0]["filament"]["name"] == "PLA"

    def use(_):
        with closing(sqlite3.connect(path)) as db:
            NativeInventory(db).record_usage(sid, 1)
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(use, range(20)))
    with closing(sqlite3.connect(path)) as db:
        native = NativeInventory(db)
        assert native.get_spool(sid)["remaining_weight"] == 80
        restored = native.record_usage(sid, -3)
        assert (restored["remaining_weight"], restored["used_weight"]) == (83, 17)


def test_migrated_spool_lengths_follow_usage_and_filament_geometry():
    from contextlib import closing
    from math import pi

    with closing(sqlite3.connect(":memory:")) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2, "density": 1, "diameter": 2}],
                         spools=[{"id": 9, "filament_id": 2, "initial_weight": 100, "used_weight": 20,
                                  "remaining_weight": 80, "used_length": 1, "remaining_length": 2}])
        inventory = NativeInventory(db)
        changed = inventory.record_usage(9, 10)
        assert changed["used_length"] == pytest.approx(30000 / pi)
        assert changed["remaining_length"] == pytest.approx(70000 / pi)
        inventory.update_filament(2, {"density": 2})
        for doc in (inventory.get_spool(9), inventory.list_spools()[0], next(inventory.export_rows("spools"))):
            assert doc["used_length"] == pytest.approx(15000 / pi)
            assert doc["remaining_length"] == pytest.approx(35000 / pi)
        inventory.update_filament(2, {"density": 0})
        assert "used_length" not in inventory.get_spool(9)


def test_verify_staged_inventory_through_cli(tmp_path):
    script = Path(__file__).resolve().parents[2] / "tools" / "import-inventory.py"
    source, db = tmp_path / "source.json", tmp_path / "staged #1.db"
    records = {"vendors": [{"id": 3}], "filaments": [{"id": 4, "vendor": {"id": 3}}, {"id": 5}],
               "spools": [{"id": 12, "filament_id": 4, "archived": True, "extra": {"label": "lot"}}]}

    def run(*flags):
        source.write_text(json.dumps(records), encoding="utf-8")
        return subprocess.run([sys.executable, str(script), *flags, str(source), str(db)], capture_output=True)

    assert run("--verify").returncode != 0
    assert not db.exists()
    assert run().returncode == 0
    original = db.read_bytes()
    records["filaments"].reverse()
    records["spools"][0] = {"extra": {"label": "lot"}, "archived": True, "id": 12, "filament_id": 4}
    assert run("--verify").returncode == 0
    records["spools"][0]["archived"] = 1
    assert b"spool 12 fields differ" in run("--verify").stderr
    records["spools"][0]["archived"] = True
    records["spools"][0]["filament_id"] = 5
    assert b"relationships differ" in run("--verify").stderr
    records["spools"].clear()
    assert run("--verify").returncode != 0
    assert db.read_bytes() == original


# verify_snapshot as shipped in tag v0.7.7, file server/spoolwarden/inventory_database.py (lines 14-28), copied
# unchanged: a Hub on 0.7.7 must open every store this code makes.
V077_VERIFY_SNAPSHOT = '''
def verify_snapshot(db):
    db.execute("PRAGMA trusted_schema=OFF")
    tables = {"vendor": ("id", "payload"), "filament": ("id", "vendor_id", "payload"),
              "spool": ("id", "filament_id", "payload")}
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("unsupported native inventory version")
    schema = set(db.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
    if schema != {("table", name) for name in tables}:
        raise ValueError("unexpected native inventory schema")
    for name, columns in tables.items():
        actual = tuple(row[1] for row in db.execute(f"PRAGMA table_info({name})"))
        if actual != columns:
            raise ValueError("unexpected inventory columns")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("inventory database failed integrity checks")
'''


def v077_accepts(path):
    from contextlib import closing

    scope = {}
    exec(V077_VERIFY_SNAPSHOT, scope)
    with closing(sqlite3.connect(path)) as db:
        scope["verify_snapshot"](db)
        return True


def test_create_empty_makes_a_store_that_077_opens_and_is_empty(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import create_empty, is_empty

    path = tmp_path / "inventory.db"
    create_empty(path)
    assert v077_accepts(path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["inventory.db"]      # no temp file left behind
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(path)) as db:
        assert is_empty(db)
        native = NativeInventory(db)
        assert native.list_spools() == [] and native.list_vendors() == []
        assert native.create_vendor({"name": "First"})["id"] == 1
        assert not is_empty(db)
    assert v077_accepts(path)


@pytest.mark.parametrize("existing", ["inventory.db", "inventory.db-wal", "inventory.db-shm", "inventory.db-journal"])
def test_create_empty_never_touches_an_existing_file_or_sidecar(tmp_path, existing):
    from spoolwarden.inventory_database import create_empty

    (tmp_path / existing).write_bytes(b"keep me")
    with pytest.raises(FileExistsError):
        create_empty(tmp_path / "inventory.db")
    assert (tmp_path / existing).read_bytes() == b"keep me"
    assert [p.name for p in tmp_path.iterdir()] == [existing]


def test_is_empty_refuses_a_schema_that_is_not_v1():
    from spoolwarden.inventory_database import is_empty

    with sqlite3.connect(":memory:") as db:
        with pytest.raises(ValueError):
            is_empty(db)
        db.execute("CREATE TABLE vendor(id INTEGER PRIMARY KEY, payload TEXT)")
        with pytest.raises(ValueError):
            is_empty(db)


def test_import_into_an_initialized_empty_store_keeps_ids_and_077_opens_it(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import create_empty, is_empty

    path = tmp_path / "inventory.db"
    create_empty(path)
    records = dict(vendors=[{"id": 9, "name": "Vendor"}], filaments=[{"id": 21, "vendor": {"id": 9}}],
                   spools=[{"id": 73, "filament": {"id": 21}, "archived": True}])
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, **records)
        assert not is_empty(db)
        with pytest.raises(ValueError, match="empty"):
            import_inventory(db, **records)
        native = NativeInventory(db)
        assert native.create_vendor({"name": "Next"})["id"] == 10          # ids continue after the highest imported id
        assert native.get_spool(73)["archived"] is True
    assert v077_accepts(path)


def test_failed_import_leaves_the_initialized_store_empty_and_retryable(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import create_empty, is_empty

    path = tmp_path / "inventory.db"
    create_empty(path)
    with closing(sqlite3.connect(path)) as db:
        with pytest.raises((sqlite3.IntegrityError, ValueError)):
            import_inventory(db, vendors=[], filaments=[], spools=[{"id": 1, "filament_id": 5}])
        assert is_empty(db)
        import_inventory(db, vendors=[], filaments=[{"id": 5}], spools=[{"id": 1, "filament_id": 5}])
        assert not is_empty(db)


def _stocked(db):
    import_inventory(db, vendors=[{"id": 1, "name": "Beta"}, {"id": 2, "name": "alpha"}],
                     filaments=[{"id": 1, "vendor_id": 1, "name": "PLA"}, {"id": 2, "vendor_id": 2, "name": "ABS"}],
                     spools=[{"id": 1, "filament_id": 1, "initial_weight": 1000, "remaining_weight": 300,
                              "registered": "2026-01-02T00:00:00+00:00"},
                             {"id": 2, "filament_id": 2, "initial_weight": 1000, "remaining_weight": 900,
                              "registered": "2026-01-01T00:00:00+00:00", "last_used": "2026-03-01T00:00:00+00:00"},
                             {"id": 3, "filament_id": 2, "initial_weight": 1000, "remaining_weight": 100,
                              "archived": True}])
    return NativeInventory(db)


def test_page_counts_before_paging_sorts_and_hides_archived_spools():
    with sqlite3.connect(":memory:") as db:
        inv = _stocked(db)
        docs, total = inv.page("spool")
        assert ([d["id"] for d in docs], total) == ([1, 2], 2)
        assert docs[0]["filament"]["vendor"]["name"] == "Beta"                  # nested as get_spool
        assert inv.page("spool", allow_archived=True)[1] == 3
        docs, total = inv.page("spool", allow_archived=True, limit=1, offset=1, sort="id:desc")
        assert ([d["id"] for d in docs], total) == ([2], 3)
        assert [d["id"] for d in inv.page("spool", sort="remaining_weight:desc")[0]] == [2, 1]
        assert [d["id"] for d in inv.page("spool", sort="registered:asc")[0]] == [2, 1]
        assert [d["id"] for d in inv.page("spool", sort="last_used:desc")[0]] == [2, 1]
        assert [d["id"] for d in inv.page("spool", sort="name:asc,id:desc", allow_archived=True)[0]] == [3, 2, 1]
        assert [d["name"] for d in inv.page("vendor", sort="name:asc")[0]] == ["alpha", "Beta"]
        assert inv.page("filament", limit=0) == ([], 2)
        assert inv.page("vendor", offset=5) == ([], 2)


@pytest.mark.parametrize("arguments", [
    {"sort": "payload:asc"}, {"sort": "id:sideways"}, {"sort": "id:asc;DROP"}, {"limit": -1}, {"offset": -1},
    {"limit": "3"},
])
def test_page_refuses_unknown_sorts_and_bad_bounds(arguments):
    with sqlite3.connect(":memory:") as db:
        with pytest.raises(ValueError):
            _stocked(db).page("spool", **arguments)
    with sqlite3.connect(":memory:") as db:
        with pytest.raises(ValueError):
            _stocked(db).page("nothing")


def test_vendor_update_deletes_of_unused_records_and_archive_only_spools():
    from spoolwarden.inventory_database import InventoryInUse

    with sqlite3.connect(":memory:") as db:
        inv = _stocked(db)
        assert inv.update_vendor(1, {"name": "Renamed"})["name"] == "Renamed"
        assert inv.get_filament(1)["vendor"]["name"] == "Renamed"
        with pytest.raises(Exception) as refused:
            inv.update_vendor(1, {"id": 5})
        assert refused.value.status == 422
        with pytest.raises(InventoryInUse) as used:
            inv.delete_filament(2)                       # spools 2 and 3 (one archived) still use it
        assert (used.value.kind, used.value.id, used.value.used_by) == ("filament", 2, 2)
        with pytest.raises(InventoryInUse) as used:
            inv.delete_vendor(2)
        assert (used.value.kind, used.value.used_by) == ("vendor", 1)
        assert inv.archive_spool(1)["archived"] is True
        assert [d["id"] for d in inv.list_spools()] == [2]
        assert inv.archive_spool(1)["archived"] is True  # again: still archived, never deleted
        assert inv.get_spool(1)["archived"] is True
        extra = inv.create_filament({"name": "Spare"})
        inv.delete_filament(extra["id"])
        with pytest.raises(Exception) as missing:
            inv.get_filament(extra["id"])
        assert missing.value.status == 404
        lonely = inv.create_vendor({"name": "Lonely"})
        inv.delete_vendor(lonely["id"])
        assert [v["id"] for v in inv.list_vendors()] == [1, 2]
        for missing_call in (lambda: inv.delete_vendor(lonely["id"]), lambda: inv.archive_spool(99)):
            with pytest.raises(Exception) as gone:
                missing_call()
            assert gone.value.status == 404


def test_client_page_rules_filters_sort_and_paging():
    with sqlite3.connect(":memory:") as db:
        inv = _stocked(db)

        def ids(kind="spool", **kwargs):
            return [d["id"] for d in inv.page(kind, filters=kwargs.pop("filters", {}), **kwargs)[0]]

        assert ids(filters={"filament.name": "pl,ab"}) == [1, 2]                      # any case, contains, either
        assert ids(filters={"filament.name": '"pla"'}) == []                          # quoted: the whole value, same case
        assert ids(filters={"filament.name": '"PLA"'}) == [1]
        assert ids(filters={"filament.vendor.id": "1,2"}, allow_archived=True) == [1, 2, 3]
        assert ids(filters={"vendor_name": "alp"}) == [2]                              # the older name
        assert ids(filters={"location": ""}) == [1, 2]                                 # empty: has none
        assert ids(filters={"filament.name": "100%"}) == []                            # no wildcards from the client
        assert ids("filament", filters={"vendor.name": "beta"}) == [1]
        assert ids(sort="filament.vendor.name:desc,id:desc") == [2, 1]      # lower case after upper case
        assert ids(sort="last_used:asc") == [2, 1] and ids(sort="last_used:desc") == [2, 1]     # empty values last
        assert ids(limit=1, offset=1, sort="id:desc") == [1]
        assert ids(offset=1) == [1, 2] and ids(limit=-1, offset=-4) == [1, 2]            # offset needs a limit; negatives are ignored
        assert [d["name"] for d in inv.page("vendor", sort="name:asc", filters={})[0]] == ["Beta", "alpha"]    # same case order
        for bad, status in (({"sort": "nonsense:asc"}, 400), ({"sort": "id"}, 400), ({"sort": "id:up"}, 400),
                            ({"sort": "filament.vendor.id:asc,vendor.name:asc"}, 400),
                            ({"filters": {"filament.id": "x"}}, 422)):
            with pytest.raises(Exception) as refused:
                inv.page("spool", **{"filters": {}, **bad})
            assert refused.value.status == status, bad


def test_client_lookups_measure_and_record_shape():
    from spoolwarden.inventory_database import compat_record

    with sqlite3.connect(":memory:") as db:
        inv = _stocked(db)
        inv.update_spool(1, {"location": "Shelf"})
        inv.update_spool(2, {"location": "Bench", "lot_nr": "L7"})
        inv.update_spool(3, {"location": "Shelf"})
        assert inv.lookup("location") == ["Shelf", "Bench"]                           # first use order, archived included
        assert inv.lookup("lot-number") == ["L7"] and inv.lookup("material") == []
        inv.update_filament(1, {"spool_weight": 200, "weight": 1000})
        assert inv.measure(1, 700)["remaining_weight"] == 500                          # the weight includes the empty spool
        assert inv.get_spool(1)["last_used"] and inv.get_spool(1)["first_used"]
        assert inv.measure(1, 100)["used_weight"] == 1000                              # never above the initial weight
        for bad in ("x", float("nan"), None):
            with pytest.raises(Exception) as refused:
                inv.measure(1, bad)
            assert refused.value.status == 422
        shaped = compat_record("spool", inv.get_spool(2))
        assert shaped["archived"] is False and shaped["tags"] == [] and shaped["extra"] == {}
        assert shaped["filament"]["tags"] == [] and shaped["filament"]["vendor"]["extra"] == {}
        assert "vendor" not in compat_record("filament", {"id": 9, "vendor": None})


def test_compat_creation_stamps_registration_and_copies_the_empty_spool_weight():
    with sqlite3.connect(":memory:") as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        inv = NativeInventory(db, compat=True)
        assert "registered" in inv.create_vendor({"name": "V"})
        filament = inv.create_filament({"name": "F", "spool_weight": 150, "diameter": 1.75, "density": 1.2})
        assert "registered" in filament
        assert inv.create_spool({"filament_id": filament["id"]})["spool_weight"] == 150
        assert inv.create_spool({"filament_id": filament["id"], "spool_weight": 90})["spool_weight"] == 90
    with sqlite3.connect(":memory:") as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        plain = NativeInventory(db)
        assert "registered" not in plain.create_vendor({"name": "V"})                 # the internal service is unchanged

# V2 is an explicit feature migration, not a change to the default v1 store.
def _station_store(db):
    from spoolwarden.inventory_database import upgrade_station_receipts
    import_inventory(db, vendors=[], filaments=[{"id": 2, "weight": 1000, "spool_weight": 155}],
                     spools=[{"id": 9, "filament_id": 2, "remaining_weight": 745, "initial_weight": 1000,
                              "extra": {"nfc_id": json.dumps("a:b:c:d")}}])
    upgrade_station_receipts(db)
    return NativeInventory(db)


def test_explicit_station_receipt_migration_preserves_inventory_and_is_repeatable(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import upgrade_station_receipts, verify_snapshot, is_empty
    path = tmp_path / "receipt.db"
    with closing(sqlite3.connect(path)) as db:
        native = _station_store(db)
        before = native.get_spool(9)
        upgrade_station_receipts(db)
        assert NativeInventory(db).get_spool(9) == before
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        verify_snapshot(db, expected_version=2)
        with pytest.raises(ValueError):
            verify_snapshot(db, expected_version=1)
        with pytest.raises(ValueError):
            is_empty(db)
        with pytest.raises(ValueError, match="empty"):
            import_inventory(db, vendors=[], filaments=[], spools=[])
    with pytest.raises(ValueError, match="unsupported"):
        v077_accepts(path)


def test_station_weight_and_receipt_commit_once_and_survive_reopen(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest
    from spoolwarden.inventory_client import InventoryError
    path = tmp_path / "receipt.db"
    with closing(sqlite3.connect(path)) as db:
        native = _station_store(db)
        args = {"uid": "a:b:c:d", "spool_id": 9,
                "expected_digest": station_snapshot_digest(native.get_spool(9)), "remaining_g": 600}
        first = native.station_weight_receipt("station-a", "action-1", "a" * 64, **args)
        assert first == {"action_id": "action-1", "durable": True, "outcome": "effects_pending",
                         "spool_id": 9, "message": "Weight saved; follow-up pending."}
        assert native.get_spool(9)["remaining_weight"] == 600
        native.record_usage(9, 10)
    with closing(sqlite3.connect(path)) as db:
        native = NativeInventory(db)
        assert native.station_receipt("station-a", "action-1", "a" * 64) == first
        assert native.station_receipt("station-b", "action-1", "a" * 64) is None
        assert native.station_receipt("station-a", "action-1", "b" * 64) is None
        assert native.station_weight_receipt("station-a", "action-1", "a" * 64, **args) == first
        assert native.get_spool(9)["remaining_weight"] == 590
        with pytest.raises(InventoryError) as exc:
            native.station_weight_receipt("station-a", "action-1", "a" * 64, **{**args, "remaining_g": 500})
        assert exc.value.status == 409
        refused = native.station_weight_receipt("station-b", "action-1", "a" * 64, **args)
        assert refused["outcome"] == "rejected" and refused["durable"] is True
        assert native.get_spool(9)["remaining_weight"] == 590


def test_station_receipt_failure_rolls_back_the_actual_spool_write(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest
    with closing(sqlite3.connect(tmp_path / "receipt.db")) as db:
        native = _station_store(db)
        args = {"uid": "a:b:c:d", "spool_id": 9,
                "expected_digest": station_snapshot_digest(native.get_spool(9)), "remaining_g": 600}
        def deny_insert(code, table, *rest):
            return sqlite3.SQLITE_DENY if code == sqlite3.SQLITE_INSERT and table == "station_action_receipt" else sqlite3.SQLITE_OK
        db.set_authorizer(deny_insert)
        with pytest.raises(sqlite3.DatabaseError):
            native.station_weight_receipt("station-a", "action-1", "a" * 64, **args)
        db.set_authorizer(None)
        assert native.get_spool(9)["remaining_weight"] == 745
        assert native.station_receipt("station-a", "action-1", "a" * 64) is None
        assert native.station_weight_receipt("station-a", "action-1", "a" * 64, **args)["spool_id"] == 9


def test_concurrent_duplicate_station_actions_share_one_receipt(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest
    path = tmp_path / "receipt.db"
    with closing(sqlite3.connect(path)) as db:
        native = _station_store(db)
        args = {"uid": "a:b:c:d", "spool_id": 9,
                "expected_digest": station_snapshot_digest(native.get_spool(9)), "remaining_g": 600}
    def submit(_):
        with closing(sqlite3.connect(path, timeout=10)) as db:
            return NativeInventory(db).station_weight_receipt("station-a", "action-1", "a" * 64, **args)
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(submit, range(8)))
    assert all(r == replies[0] and r["outcome"] == "effects_pending" for r in replies)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM station_action_receipt").fetchone() == (1,)
        assert NativeInventory(db).get_spool(9)["remaining_weight"] == 600


def test_station_action_receipts_follow_the_sqlite_snapshot(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest, verify_snapshot, snapshot_header_version
    path, image = tmp_path / "receipt.db", tmp_path / "image.db"
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(image)) as dst:
        native = _station_store(db)
        native.station_weight_receipt("station-a", "action-1", "a" * 64, uid="a:b:c:d", spool_id=9,
                                      expected_digest=station_snapshot_digest(native.get_spool(9)), remaining_g=600)
        db.backup(dst)
        verify_snapshot(dst, expected_version=2)
        assert NativeInventory(dst).station_receipt("station-a", "action-1", "a" * 64)["spool_id"] == 9
        assert NativeInventory(dst).get_spool(9)["remaining_weight"] == 600
    with image.open("rb") as fh:
        assert snapshot_header_version(fh.read(100)) == 2

def test_station_receipt_rejects_an_over_capacity_review_without_clamping():
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest
    with closing(sqlite3.connect(":memory:")) as db:
        native = _station_store(db)
        receipt = native.station_weight_receipt("station-a", "action-1", "a" * 64,
            uid="a:b:c:d", spool_id=9, expected_digest=station_snapshot_digest(native.get_spool(9)),
            remaining_g=1001)
        assert receipt["outcome"] == "rejected"
        assert native.get_spool(9)["remaining_weight"] == 745
        assert native.station_receipt("station-a", "action-1", "a" * 64) == receipt

def _creation_plan():
    return {"vendor": {"values": {"name": "Maker", "empty_spool_weight": 155}},
            "filament": {"values": {"name": "Blue", "material": "PLA", "density": 1.24, "diameter": 1.75,
                                    "weight": 1000, "spool_weight": 155, "comment": "", "extra": {}}},
            "spool": {"initial_weight": 1000, "spool_weight": 155, "remaining_weight": 600,
                      "location": "Shelf", "comment": ""},
            "sealed": False}


def test_station_creation_commits_catalog_spool_tag_and_receipt_once(tmp_path):
    from contextlib import closing
    from spoolwarden import tags
    from spoolwarden.inventory_database import station_snapshot_digest, upgrade_station_receipts
    from spoolwarden.inventory_client import InventoryError
    path = tmp_path / "create.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        upgrade_station_receipts(db)
        inv = NativeInventory(db)
        args = {"uid": "a:b:c:d", "expected_digest": station_snapshot_digest(inv.station_catalog()),
                "plan": _creation_plan(), "intent_digest": "b"*64}
        first = inv.station_create_receipt("station-a", "create-1", "a"*64, **args)
        assert first["durable"] is True and first["outcome"] == "effects_pending"
        spool = inv.get_spool(first["spool_id"])
        assert tags.stored(spool) == "a:b:c:d" and spool["remaining_weight"] == 600
        assert spool["first_used"] and spool["filament"]["vendor"]["name"] == "Maker"
        assert len(inv.list_vendors()) == len(inv.list_filaments()) == len(inv.list_spools()) == 1
        inv.record_usage(first["spool_id"], 10)
    with closing(sqlite3.connect(path)) as db:
        inv = NativeInventory(db)
        assert inv.station_create_receipt("station-a", "create-1", "a"*64, **args) == first
        assert inv.station_receipt("station-a", "create-1", "a"*64) == first
        assert inv.get_spool(first["spool_id"])["remaining_weight"] == 590
        with pytest.raises(InventoryError) as exc:
            inv.station_create_receipt("station-a", "create-1", "a"*64, **{**args, "intent_digest": "c"*64})
        assert exc.value.status == 409
        assert len(inv.list_spools()) == 1


def test_station_creation_rolls_back_catalog_and_spool_when_receipt_insert_fails(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest, upgrade_station_receipts
    with closing(sqlite3.connect(tmp_path / "create.db")) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        upgrade_station_receipts(db)
        inv = NativeInventory(db)
        args = {"uid": "a:b:c:d", "expected_digest": station_snapshot_digest(inv.station_catalog()),
                "plan": _creation_plan(), "intent_digest": "b"*64}
        def deny(code, table, *rest):
            return sqlite3.SQLITE_DENY if code == sqlite3.SQLITE_INSERT and table == "station_action_receipt" else sqlite3.SQLITE_OK
        db.set_authorizer(deny)
        with pytest.raises(sqlite3.DatabaseError):
            inv.station_create_receipt("station-a", "create-1", "a"*64, **args)
        db.set_authorizer(None)
        assert inv.list_vendors() == inv.list_filaments() == inv.list_spools() == []
        assert inv.station_receipt("station-a", "create-1", "a"*64) is None
        assert inv.station_create_receipt("station-a", "create-1", "a"*64, **args)["outcome"] == "effects_pending"


def test_station_catalog_ignores_usage_but_fences_placement_and_archived_tag_conflicts(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest
    with closing(sqlite3.connect(tmp_path / "create.db")) as db:
        inv = _station_store(db)
        old = station_snapshot_digest(inv.station_catalog())
        inv.record_usage(9, 10)
        assert station_snapshot_digest(inv.station_catalog()) == old
        inv.update_spool(9, {"location": "Moved"})
        args = {"uid": "1:2:3:4", "expected_digest": old, "plan": _creation_plan(), "intent_digest": "b"*64}
        assert inv.station_create_receipt("station-a", "stale", "a"*64, **args)["outcome"] == "rejected"
        inv.archive_spool(9)
        args = {**args, "uid": "0a:0b:0c:0d", "expected_digest": station_snapshot_digest(inv.station_catalog())}
        assert inv.station_create_receipt("station-a", "occupied", "a"*64, **args)["outcome"] == "rejected"
        assert len(inv.list_spools(archived=True)) == 1
        assert not inv.list_vendors()

@pytest.mark.parametrize("remaining", [None, 600])
def test_station_return_atomic_checkout_clear_and_weight_semantics(tmp_path, remaining):
    from contextlib import closing
    from spoolwarden import inventory
    from spoolwarden.inventory_database import station_snapshot_digest
    with closing(sqlite3.connect(tmp_path / "return.db")) as db:
        inv = _station_store(db)
        spool = inv.get_spool(9)
        inv.update_spool(9, {"location": "Printer", "extra": {**spool["extra"],
                              **inventory.prev_extra("Shelf", "2026-01-01T00:00:00Z")}})
        args = {"uid": "a:b:c:d", "spool_id": 9, "expected_digest": station_snapshot_digest(inv.get_spool(9)),
                "catalog_digest": station_snapshot_digest(inv.station_catalog()), "intent_digest": "b"*64,
                "plan": {"location": "Shelf", "remaining_g": remaining}}
        first = inv.station_return_receipt("station-a", "return-1", "a"*64, **args)
        assert first["outcome"] == "effects_pending"
        final = inv.get_spool(9)
        assert final["location"] == "Shelf" and not inventory.checked_out(final)
        assert final["remaining_weight"] == (745 if remaining is None else remaining)
        inv.record_usage(9, 10)
        assert inv.station_return_receipt("station-a", "return-1", "a"*64, **args) == first
        assert inv.get_spool(9)["remaining_weight"] == (735 if remaining is None else 590)
        assert inv.station_return_receipt("station-a", "return-2", "a"*64, **args)["outcome"] == "rejected"


def test_station_return_rolls_back_when_receipt_cannot_commit(tmp_path):
    from contextlib import closing
    from spoolwarden import inventory
    from spoolwarden.inventory_database import station_snapshot_digest
    with closing(sqlite3.connect(tmp_path / "return.db")) as db:
        inv = _station_store(db)
        inv.update_spool(9, {"location": "Printer", "extra": {"nfc_id": json.dumps("a:b:c:d"),
                              **inventory.prev_extra("Shelf", "2026-01-01T00:00:00Z")}})
        before = inv.get_spool(9)
        args = {"uid": "a:b:c:d", "spool_id": 9, "expected_digest": station_snapshot_digest(before),
                "catalog_digest": station_snapshot_digest(inv.station_catalog()), "intent_digest": "b"*64,
                "plan": {"location": "Shelf", "remaining_g": 600}}
        def deny(code, table, *rest):
            return sqlite3.SQLITE_DENY if code == sqlite3.SQLITE_INSERT and table == "station_action_receipt" else sqlite3.SQLITE_OK
        db.set_authorizer(deny)
        with pytest.raises(sqlite3.DatabaseError):
            inv.station_return_receipt("station-a", "return-1", "a"*64, **args)
        db.set_authorizer(None)
        assert inv.get_spool(9) == before and inventory.checked_out(inv.get_spool(9))
        assert inv.station_receipt("station-a", "return-1", "a"*64) is None

def test_station_operator_fence_preserves_outcomes_and_blocks_delayed_writes(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import station_snapshot_digest
    from spoolwarden.inventory_client import InventoryError
    with closing(sqlite3.connect(tmp_path / "fence.db")) as db:
        inv = _station_store(db)
        args = {"uid": "a:b:c:d", "spool_id": 9, "expected_digest": station_snapshot_digest(inv.get_spool(9)),
                "remaining_g": 600, "intent_digest": "b"*64}
        fenced = inv.station_fence_receipt("station-a", "missing", "a"*64)
        assert fenced["durable"] is True and fenced["outcome"] == "rejected"
        assert inv.station_fence_receipt("station-a", "missing", "a"*64) == fenced
        with pytest.raises(InventoryError) as exc:
            inv.station_weight_receipt("station-a", "missing", "a"*64, **args)
        assert exc.value.status == 409 and inv.get_spool(9)["remaining_weight"] == 745
        assert inv.station_receipt("station-a", "missing", "a"*64) == fenced
        assert inv.station_receipt("station-b", "missing", "a"*64) is None
        with pytest.raises(InventoryError):
            inv.station_fence_receipt("station-a", "missing", "c"*64)
        committed = inv.station_weight_receipt("station-a", "committed", "a"*64, **args)
        assert committed["outcome"] == "effects_pending"
        assert inv.station_fence_receipt("station-a", "committed", "a"*64) == committed
        assert inv.get_spool(9)["remaining_weight"] == 600


def test_station_fence_and_submission_race_has_one_authoritative_outcome(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier
    from spoolwarden.inventory_database import station_snapshot_digest
    from spoolwarden.inventory_client import InventoryError
    path = tmp_path / "race.db"
    with closing(sqlite3.connect(path)) as db:
        inv = _station_store(db)
        args = {"uid": "a:b:c:d", "spool_id": 9, "expected_digest": station_snapshot_digest(inv.get_spool(9)),
                "remaining_g": 600, "intent_digest": "b"*64}
    ready = Barrier(2)
    def submit():
        with closing(sqlite3.connect(path, timeout=10)) as db:
            ready.wait(timeout=10)
            try:
                return NativeInventory(db).station_weight_receipt("station-a", "race", "a"*64, **args)
            except InventoryError as exc:
                assert exc.status == 409
                return None
    def fence():
        with closing(sqlite3.connect(path, timeout=10)) as db:
            ready.wait(timeout=10)
            return NativeInventory(db).station_fence_receipt("station-a", "race", "a"*64)
    with ThreadPoolExecutor(max_workers=2) as workers:
        submitted, fenced = workers.submit(submit), workers.submit(fence)
        first, result = submitted.result(timeout=15), fenced.result(timeout=15)
    with closing(sqlite3.connect(path)) as db:
        inv = NativeInventory(db)
        assert inv.station_receipt("station-a", "race", "a"*64) == result
        assert db.execute("SELECT COUNT(*) FROM station_action_receipt").fetchone() == (1,)
        if result["outcome"] == "rejected":
            assert first is None and inv.get_spool(9)["remaining_weight"] == 745
        else:
            assert first == result and inv.get_spool(9)["remaining_weight"] == 600

def test_station_receipt_maintenance_requires_reviewed_existing_store(tmp_path):
    from contextlib import closing
    from spoolwarden.native_inventory_service import upgrade_existing_receipts, _store_identity
    from spoolwarden.inventory_database import verify_snapshot
    path = tmp_path / "maintenance.db"
    with pytest.raises(OSError):
        upgrade_existing_receipts(path, "0"*64)
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 2}], spools=[{"id": 3, "filament_id": 2}])
        before = NativeInventory(db).get_spool(3)
    with pytest.raises(ValueError):
        upgrade_existing_receipts(path, "0"*64)
    with closing(sqlite3.connect(path)) as db:
        verify_snapshot(db, expected_version=1)
    upgrade_existing_receipts(path, _store_identity(path))
    upgrade_existing_receipts(path, _store_identity(path))
    with closing(sqlite3.connect(path)) as db:
        verify_snapshot(db, expected_version=2)
        assert NativeInventory(db).get_spool(3) == before



def test_station_effect_upgrade_preserves_v2_receipts_and_freezes_v3_evidence(tmp_path):
    from contextlib import closing
    from spoolwarden.inventory_database import (station_snapshot_digest, upgrade_station_effects,
                                               verify_snapshot, snapshot_header_version)
    authority = "a"*64
    with closing(sqlite3.connect(tmp_path / "live.db")) as db:
        inv = _station_store(db)
        old_args = dict(uid="a:b:c:d", spool_id=9,
                        expected_digest=station_snapshot_digest(inv.get_spool(9)), remaining_g=700)
        old = inv.station_weight_receipt("station-a", "old", authority, **old_args)
        upgrade_station_effects(db)
        upgrade_station_effects(db)
        verify_snapshot(db, expected_version=3)
        assert inv.station_weight_receipt("station-a", "old", authority, **old_args) == old
        assert inv.station_effects(authority) == {"effects": [], "next": None}
        args = {**old_args, "expected_digest": station_snapshot_digest(inv.get_spool(9)),
                "remaining_g": 650}
        receipt = inv.station_weight_receipt("station-a", "new", authority, **args)
        first = inv.station_effects(authority)["effects"]
        assert len(first) == 1 and first[0]["kind"] == "audit_weighed"
        assert first[0]["payload"]["before"]["remaining_weight"] == 700
        assert first[0]["payload"]["after"]["remaining_weight"] == 650
        assert first[0]["state"] == "pending"
        assert "nfc_id" not in json.dumps(first) and "a:b:c:d" not in json.dumps(first)
        inv.record_usage(9, 5)
        assert inv.station_weight_receipt("station-a", "new", authority, **args) == receipt
        assert inv.get_spool(9)["remaining_weight"] == 645
        assert inv.station_effects(authority)["effects"] == first
        assert inv.station_effects("b"*64)["effects"] == []
        with closing(sqlite3.connect(tmp_path / "backup.db")) as backup:
            db.backup(backup)
            verify_snapshot(backup, expected_version=3)
            assert NativeInventory(backup).station_effects(authority)["effects"] == first
    with (tmp_path / "backup.db").open("rb") as fh:
        assert snapshot_header_version(fh.read(100)) == 3


def test_station_effect_create_is_atomic_and_only_profile_queue_can_be_acknowledged():
    from contextlib import closing
    from spoolwarden.inventory_database import (station_snapshot_digest, upgrade_station_receipts,
                                               upgrade_station_effects)
    from spoolwarden.inventory_client import InventoryError
    authority = "a"*64
    with closing(sqlite3.connect(":memory:")) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        with pytest.raises(ValueError, match="v2"):
            upgrade_station_effects(db)
        upgrade_station_receipts(db)
        upgrade_station_effects(db)
        inv = NativeInventory(db)
        context = {"item": {"vendor": "Maker", "name": "Blue", "material": "PLA"},
                   "read_id": "read-1", "gross_g": 755}
        args = dict(uid="a:b:c:d", expected_digest=station_snapshot_digest(inv.station_catalog()),
                    plan=_creation_plan(), intent_digest="b"*64, context=context)
        def deny(code, table, *rest):
            return sqlite3.SQLITE_DENY if code == sqlite3.SQLITE_INSERT and table == "station_action_effect" else sqlite3.SQLITE_OK
        db.set_authorizer(deny)
        with pytest.raises(sqlite3.DatabaseError):
            inv.station_create_receipt("station-a", "create", authority, **args)
        db.set_authorizer(None)
        assert inv.list_vendors() == inv.list_filaments() == inv.list_spools() == []
        assert inv.station_receipt("station-a", "create", authority) is None
        assert inv.station_effects(authority)["effects"] == []
        result = inv.station_create_receipt("station-a", "create", authority, **args)
        first = inv.station_effects(authority, limit=2)
        second = inv.station_effects(authority, after=first["next"], limit=2)
        effects = first["effects"] + second["effects"]
        assert [e["kind"] for e in effects] == ["audit_added", "intake_history", "profile_lines", "profile_rebuild"]
        assert effects[1]["payload"]["read_id"] == "read-1"
        assert effects[1]["payload"]["gross_g"] == 755
        assert effects[1]["payload"]["item"] == context["item"]
        assert effects[1]["payload"]["after"]["id"] == result["spool_id"]
        assert "nfc_id" not in json.dumps(effects) and "a:b:c:d" not in json.dumps(effects)
        assert inv.station_create_receipt("station-a", "create", authority, **args) == result
        assert inv.station_effects(authority)["effects"] == effects
        seq = effects[-1]["seq"]
        with pytest.raises(InventoryError):
            inv.acknowledge_profile_requests(authority, [seq, effects[0]["seq"]])
        assert inv.station_effects(authority, kind="profile_rebuild", pending=True)["effects"] == [effects[-1]]
        with pytest.raises(InventoryError):
            inv.acknowledge_profile_requests("c"*64, [seq])
        assert inv.acknowledge_profile_requests(authority, [seq]) == {"queued": 1}
        assert inv.acknowledge_profile_requests(authority, [seq]) == {"queued": 1}
        assert inv.station_effects(authority, kind="profile_rebuild", pending=True)["effects"] == []
        assert len(inv.station_effects(authority, pending=True)["effects"]) == 3
        assert inv.station_receipt("station-a", "create", authority) == result


@pytest.mark.parametrize("remaining, expected", [
    (None, ["audit_returned", "printer_return"]),
    (600, ["audit_weighed", "audit_returned", "printer_return"]),
])
def test_station_return_effects_preserve_checkout_evidence(remaining, expected):
    from contextlib import closing
    from spoolwarden import inventory
    from spoolwarden.inventory_database import station_snapshot_digest, upgrade_station_effects

    with closing(sqlite3.connect(":memory:")) as db:
        inv = _station_store(db)
        upgrade_station_effects(db)
        spool = inv.get_spool(9)
        inv.update_spool(9, {"location": "Printer", "extra": {**spool["extra"],
                              **inventory.prev_extra("Shelf", "2026-01-01T00:00:00Z")}})
        args = {"uid": "a:b:c:d", "spool_id": 9,
                "expected_digest": station_snapshot_digest(inv.get_spool(9)),
                "catalog_digest": station_snapshot_digest(inv.station_catalog()), "intent_digest": "b"*64,
                "plan": {"location": "Shelf", "remaining_g": remaining}}
        receipt = inv.station_return_receipt("station-a", "return", "a"*64, **args)
        effects = inv.station_effects("a"*64)["effects"]
        assert receipt["outcome"] == "effects_pending"
        assert [e["kind"] for e in effects] == expected
        payload = effects[-1]["payload"]
        assert payload["before"]["location"] == "Printer" and payload["before"]["home"] == "Shelf"
        assert payload["after"]["location"] == "Shelf"
        assert payload["after"]["remaining_weight"] == (745 if remaining is None else remaining)
        assert inv.station_return_receipt("station-a", "return", "a"*64, **args) == receipt
        assert inv.station_effects("a"*64)["effects"] == effects
