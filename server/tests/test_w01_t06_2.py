"""T06-2, AT06-2 and the missing-role part of AT06-11: every refusal names its reason and action, and the check
writes nothing."""
from __future__ import annotations

import dataclasses

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import conversion_preflight as cp
from spoolwarden.import_adapters import core

NOW = 1_800_000_000.0       # the check's clock
SCHEMA = 69                 # the schema the release expects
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
    assert not cp.has_user_data(source, [adapter(seeded)])
    assert cp.has_user_data(source, [adapter(seeded, core.Row("s.data", (1,), {}))])
    assert cp.has_user_data(source, [adapter(core.Refused("X", "file 1", "damaged"))])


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
    assert "sw_meta.import_pending" in found.missing_tables      # its migration is T06-4's
    assert found.records == 0
