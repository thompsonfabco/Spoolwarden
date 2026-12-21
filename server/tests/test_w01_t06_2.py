"""T06-2, AT06-2 and the missing-role part of AT06-11: every refusal names its reason and action, and the check
writes nothing."""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import conversion_preflight as cp
from spoolwarden.import_adapters import core

NOW = 1_800_000_000.0       # the check's clock
SCHEMA = max(int(p.name[:4]) for p in (Path(cp.__file__).parent / "migrations").glob("*.sql"))     # the newest
MAJORS = (16, 17, 18)       # the supported server versions

GOOD_DB = cp.Database(major=17, owner="sw_owner", expected_owner="sw_owner", encoding="UTF8", collation="C.UTF-8",
                      schema=SCHEMA, cutover_row=False, records=5)          # a database that passes
GOOD = cp.Facts(mode=dm.LEGACY_SPLIT, database=GOOD_DB, source_bytes=1 << 20, free_bytes=10 << 30,
                backup=cp.Backup(NOW - 60, True))                           # a Hub that passes


def codes(facts: cp.Facts) -> list[str]:
    report = cp.evaluate(facts, now=NOW, schema=SCHEMA, majors=MAJORS)
    assert all(r.message and r.action for r in report.refusals)
    return [r.code for r in report.refusals]


def db(**changes) -> cp.Facts:
    return dataclasses.replace(GOOD, database=dataclasses.replace(GOOD_DB, **changes))


def test_a_ready_split_installation_is_admitted():
    report = cp.evaluate(GOOD, now=NOW, schema=SCHEMA, majors=MAJORS)
    assert report.ok and report.writers == dm.freeze_units()


@pytest.mark.parametrize("facts, expected", [
    (db(major=15), "pg_version"),
    (db(owner="postgres"), "owner"),
    (dataclasses.replace(GOOD, free_bytes=1 << 20), "space"),
    (db(collation="en_US.UTF-8"), "locale"),
    (db(encoding="SQL_ASCII"), "locale"),
    (dataclasses.replace(GOOD, backup=cp.Backup(NOW - cp.MAX_BACKUP_AGE - 1, True)), "backup_old"),
    (dataclasses.replace(GOOD, backup=None), "backup"),
    (dataclasses.replace(GOOD, backup=cp.Backup(NOW - 60, False)), "backup_database"),
    (dataclasses.replace(GOOD, seals=("/etc/spoolwarden/x.sealed",)), "seal"),
    (db(cutover_row=True), "cutover_row"),
    (dataclasses.replace(GOOD, mode=dm.HOME), "home"),
    (dataclasses.replace(GOOD, mode=dm.ENTERPRISE_PG), "mode"),
    (dataclasses.replace(GOOD, database=None, database_note="OperationalError"), "database"),
    (db(schema=SCHEMA - 1), "schema"),
    (db(missing_tables=("sw_meta.import_pending",)), "schema"),
    (db(leftovers=("inventory.spool",)), "leftovers"),
])
def test_each_unsupported_input_has_its_own_refusal(facts, expected):
    assert codes(facts) == [expected]


def test_missing_remote_roles_name_the_administrator_script():
    facts = dataclasses.replace(db(missing_roles=("sw_inventory_r", "sw_inventory_w")), remote=True)
    report = cp.evaluate(facts, now=NOW, schema=SCHEMA, majors=MAJORS)
    assert [r.code for r in report.refusals] == ["roles"]
    assert "dba-script" in report.refusals[0].action and "sw_inventory_w" in report.refusals[0].message


def test_a_source_with_nothing_to_lose_needs_no_backup():
    facts = dataclasses.replace(db(records=0), user_data=False, backup=None)
    assert codes(facts) == []
    assert codes(dataclasses.replace(facts, user_data=True)) == ["backup"]


def test_user_data_is_a_row_an_install_does_not_seed():
    def adapter(*items):
        return core.Adapter(("X",), 1, ("s.control", "s.data"), lambda source: iter(items), control=("s.control",))

    source = None       # these adapters read nothing
    seeded = core.Row("s.control", (1,), {})
    assert not cp.read_sources(source, [adapter(seeded)])[0]
    assert cp.read_sources(source, [adapter(seeded, core.Row("s.data", (1,), {}))])[0]
    found, stopping, listed = cp.read_sources(source, [adapter(core.Refused("X", "file 1", "damaged"))])
    assert found and not stopping and listed == ("X file 1: damaged",)
    stopping = cp.read_sources(source, [adapter(core.Refused("I01", "inventory.db", "damaged"))])[1]
    assert [r.code for r in stopping] == ["record"]


def test_the_source_size_leaves_out_the_backups(tmp_path):
    for name, data in (("etc/a", b"12"), ("state/b", b"345"), ("state/backups/c", b"6" * 100)):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)
    source = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "none",
                         tmp_path / "state" / "backups")
    assert cp.source_size(source) == 5


def test_a_backup_with_the_database_needs_a_password(tmp_path, monkeypatch):
    from spoolwarden.backup import archive
    from spoolwarden.backup.policy import BackupError

    monkeypatch.setattr(archive, "read_password", lambda: None)
    monkeypatch.setattr(archive, "_modules_here", lambda: [])
    with pytest.raises(BackupError, match="password"):
        archive.create(tmp_path / "out", database=True)
    assert not list((tmp_path / "out").iterdir())


def test_the_database_read_finds_a_leftover_row_and_writes_nothing(pg_db, pg_cluster):
    import psycopg

    conninfo = pg_cluster.conninfo(dbname=pg_db, user="postgres")
    with psycopg.connect(conninfo, autocommit=True) as admin:
        before = admin.execute("SELECT pg_current_xact_id_if_assigned()").fetchone()
        with psycopg.connect(conninfo) as connection:
            connection.read_only = True
            found = cp.read_database(connection, {})
            connection.rollback()
        assert admin.execute("SELECT pg_current_xact_id_if_assigned()").fetchone() == before
    assert found.schema == SCHEMA and not found.cutover_row and not found.missing_roles
    assert not found.missing_tables      # migrations 0049 and 0050 made them
    assert found.records == 0


def _source(tmp_path) -> core.Source:
    (tmp_path / "state").mkdir()
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "none", None)


def _files(folder) -> dict:
    return {p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_no_unfinished_work_in_an_empty_state(tmp_path):
    assert cp.unfinished_work(_source(tmp_path)) == ()


def test_a_damaged_save_record_is_named_and_left_in_place(tmp_path):
    source = _source(tmp_path)
    folder = source.state / "intake-saves"
    folder.mkdir()
    (folder / ("a" * 64 + ".xml")).write_bytes(b"not a record")
    (folder / ("b" * 64 + ".xml.unreadable")).write_bytes(b"not a record")
    before = _files(source.state)
    found = cp.unfinished_work(source)
    assert [r.code for r in found] == ["save_damaged", "save_damaged"] and "a" * 64 in found[0].message
    assert _files(source.state) == before


def test_an_unfinished_printer_rename_names_the_command(tmp_path):
    source = _source(tmp_path)
    (source.state / cp.PRINTER_RENAME).write_text(
        '{"serial": "S1", "old": "A", "new": "B", "authority": "x", "moves": []}', encoding="utf-8")
    [found] = cp.unfinished_work(source)
    assert found.code == "printer_rename" and 'printer rename S1 "B"' in found.action


def test_a_refused_storage_list_stops_the_conversion(tmp_path):
    source = _source(tmp_path)
    (source.state / "storage.xml").write_text("<storage", encoding="utf-8")
    assert [r.code for r in cp.unfinished_work(source)] == ["storage"]


def test_unfinished_work_is_in_the_report():
    facts = dataclasses.replace(GOOD, unfinished=(cp.Refusal("save_unfinished", "found", "do"),))
    assert codes(facts) == ["save_unfinished"]


def test_discarding_an_unreadable_printer_rename_keeps_a_copy(tmp_path, monkeypatch):
    from spoolwarden import rename_discard

    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path))
    (tmp_path / cp.PRINTER_RENAME).write_text("[]", encoding="utf-8")
    (item,) = rename_discard.unfinished()
    assert (item.kind, item.token) == ("printer", rename_discard.UNREADABLE)
    _, copy = rename_discard.discard(item.kind, item.token)
    assert not (tmp_path / cp.PRINTER_RENAME).exists()
    with open(copy, encoding="utf-8") as kept:
        assert kept.read() == "[]"
    assert rename_discard.unfinished() == []


def test_discard_removes_only_the_plan_that_was_shown(tmp_path, monkeypatch):
    from spoolwarden import rename_discard

    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path))
    monkeypatch.setattr(rename_discard, "_positions", lambda: {1: "B slot 1", 2: "A slot 2"})
    (tmp_path / cp.PRINTER_RENAME).write_text(
        '{"serial": "S1", "old": "A", "new": "B", "authority": "x",'
        ' "moves": [[1, "A slot 1", "B slot 1"], [2, "A slot 2", "B slot 2"]]}', encoding="utf-8")
    (item,) = rename_discard.unfinished()
    assert item.left == ("spool 2 stays at 'A slot 2'",)
    assert item.moved == ("spool 1 is at 'B slot 1' and needs a place by hand",)
    with pytest.raises(rename_discard.Changed):
        rename_discard.discard(item.kind, "another")
    assert (tmp_path / cp.PRINTER_RENAME).exists()
    assert rename_discard.discard(item.kind, item.token)[1] is None
    assert not (tmp_path / cp.PRINTER_RENAME).exists()


@pytest.mark.parametrize("changes, expected", [
    ({"backend": "another"}, "inventory_backend"),
    ({"inventory_file": False}, "inventory_missing"),
    ({"backup": cp.Backup(NOW + 3600, True)}, "backup_future"),
    ({"backup": cp.Backup(NOW - 60, True, "missing")}, "backup_inventory"),
])
def test_inventory_and_backup_refusals(changes, expected):
    assert codes(dataclasses.replace(GOOD, **changes)) == [expected]


def test_an_unset_inventory_backend_is_the_outside_one(tmp_path, monkeypatch):
    source = _source(tmp_path)
    monkeypatch.setattr(cp.config, "load", dict)
    monkeypatch.setattr(cp, "read_sources", lambda s, **kw: (False, (), ()))
    monkeypatch.setattr(cp, "_database_facts", lambda: (False, GOOD_DB, ""))
    monkeypatch.setattr(cp, "newest_backup", lambda: None)
    monkeypatch.setattr(dm, "find_seals", list)
    assert cp.gather(source).backend != cp.NATIVE


def test_a_save_and_a_stopped_print_are_refused_once():
    stopped = core.Refused("I27", "s1", cp.STOPPED_PRINT + " before its amounts were known")
    save = core.Refused("I30", "save 1", "unfinished", stops=True)
    adapter = core.Adapter(("X",), 1, ("s.data",), lambda source: iter([stopped, save]))
    assert [r.message for r in cp.read_sources(None, [adapter])[1]] == [f"s1 cannot be imported: {stopped.reason}."]


def test_the_database_is_asked_with_the_settings_parameters(pg_db, pg_cluster, monkeypatch):
    from types import SimpleNamespace

    import psycopg

    from spoolwarden.enterprise.store import conninfo

    params = psycopg.conninfo.conninfo_to_dict(pg_cluster.conninfo(dbname=pg_db, user="postgres"))
    params["connect_timeout"] = "10"        # build_conninfo_params always sets it
    monkeypatch.setattr(conninfo, "load_config", lambda: SimpleNamespace(mode="local", roles={}))
    monkeypatch.setattr(conninfo, "build_conninfo_params", lambda cfg, role: dict(params))
    remote, database, note = cp._database_facts()
    assert (remote, note) == (False, "") and database.schema == SCHEMA


def test_the_backup_search_stops_at_old_files_once_a_fresh_one_is_found(monkeypatch):
    import time
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from spoolwarden.backup import archive, assurance, policy

    now = time.time()
    files = [SimpleNamespace(name="new", at=now), SimpleNamespace(name="old", at=now - 3 * cp.MAX_BACKUP_AGE)]
    opened = []

    def inspect(name):
        opened.append(name)
        return {"created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z"), "integrity": "verified",
                "host": "h", "enterprise": False, "inventory": ""}

    monkeypatch.setattr(archive, "listing", lambda: files)
    monkeypatch.setattr(assurance, "inspect_retained", inspect)
    monkeypatch.setattr(policy, "host", lambda: "h")
    assert cp.newest_backup() is not None and opened == ["new"]
