"""`update` after an update that was cut on a Hub on PostgreSQL: one command finishes it, whichever migration was
being applied when it was cut."""
from __future__ import annotations

import sys

import pytest

import sw_pg
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import apply, cli, config, database_ask, datastore_mode, modules, readiness, updates
from spoolwarden.apply import Action
from spoolwarden.cli import cmd_core, context
from spoolwarden.enterprise.store import migrate
from test_enterprise_pg_migrations import _fresh_owner_db

_LATEST = migrate.schema_requirement()[0]    # the schema this program needs
_OLD = 77                                    # the schema of the release before it
_COMMAND = "sudo spoolwarden update"         # the one command every place names


@pytest.fixture
def pg_db(pg_cluster, pg_template_db, tmp_path, monkeypatch):
    """A database as the earlier release left it, in place of the harness's clone at the latest schema."""
    from spoolwarden.enterprise.auth import helper_client
    from spoolwarden.enterprise.store import reset_for_tests

    with _fresh_owner_db(pg_cluster) as (name, owner):
        assert migrate.run_migrations(owner, to_version=_OLD, pre_dump=False) == _OLD
        etc = tmp_path / "etc"
        etc.mkdir(exist_ok=True)
        monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
        sw_pg.write_database_xml(etc, pg_cluster, name)
        monkeypatch.setattr(helper_client, "root_process", lambda: True)
        try:
            yield name
        finally:
            reset_for_tests()


@pytest.fixture
def pg_store(pg_db):
    """No store is opened before the test: the harness's own opens all of them, which this schema refuses."""
    return {}


@pytest.fixture
def hub(moved_pg, pg_cluster, pg_db, monkeypatch):
    """The Hub of that database: `update` as root, the units and the checks after them stubbed, the migrations real."""
    return _stubbed(pg_cluster, pg_db, monkeypatch)


@pytest.fixture
def split_hub(pg_cluster, pg_db, monkeypatch):
    """The same database behind a Hub with split stores (the settings in files), as an old dump put back leaves it."""
    cfg = config.load()
    cfg.setdefault("modules", {}).update(server=True, enterprise=True)
    modules.native_settings(cfg)    # no earlier inventory to move first
    config.save(cfg)
    return _stubbed(pg_cluster, pg_db, monkeypatch)


def _stubbed(pg_cluster, pg_db, monkeypatch):
    """(a reader of the schema version, the action lists handed to apply.execute)."""
    import psycopg

    def execute(actions, **_kw):
        if Action("enterprise_db", "on") in actions:    # what the executor's step does to the schema
            with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner")) as conn:
                migrate.run_migrations(conn, pre_dump=False)
        applied.append(list(actions))

    applied: list[list] = []    # the action lists handed to apply.execute, in order
    monkeypatch.setattr(apply, "execute", execute)
    monkeypatch.setattr(apply, "finish", lambda cfg, **_kw: None)
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(updates, "_require_root", lambda: True)
    monkeypatch.setattr(cmd_core, "_confirm_update", lambda *a, **k: pytest.fail("asked a release server"))

    def schema() -> int:
        with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as conn:
            return conn.execute("SELECT version FROM ops.schema_state").fetchone()[0]

    return schema, applied


def _cut_during(version: int, pg_cluster, pg_db, monkeypatch) -> None:
    """Run the update's migration and stop the process's work while migration `version` is being applied."""
    import psycopg

    every = migrate.discover_migrations()    # the real files, before one of them is replaced
    cut = [m if m.version != version else type(m)(**{**vars(m), "sql": "SELECT pg_terminate_backend(pg_backend_pid())"})
           for m in every]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *a: cut)
        conn = psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"))
        try:
            conn.execute("SET ROLE sw_owner")
            conn.commit()
            with pytest.raises(psycopg.Error):
                migrate.run_migrations(conn, pre_dump=False)
        finally:
            conn.close()


@pytest.mark.parametrize("version", range(_OLD + 1, _LATEST + 1))
def test_a_cut_in_a_migration_is_finished_by_the_one_command(version, hub, pg_cluster, pg_db, monkeypatch, capsys):
    schema, applied = hub
    updates._write_state(failed=updates.current_version(), previous="0.7.0")    # written before anything is changed
    _cut_during(version, pg_cluster, pg_db, monkeypatch)
    assert schema() == _OLD

    assert cli.main(["update"]) == 0, capsys.readouterr()
    assert schema() == _LATEST and len(applied) == 2    # the database first, then the whole setup
    state = updates._read_state()
    assert not state.get("failed") and state.get("previous") == "0.7.0"
    assert "The Hub is back" in capsys.readouterr().out
    assert config.load() is not None


def test_a_cut_after_the_migrations_is_finished_by_the_one_command(hub, pg_cluster, pg_db, capsys):
    import psycopg

    schema, applied = hub
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner")) as conn:
        migrate.run_migrations(conn, pre_dump=False)
    updates._write_state(failed=updates.current_version())
    assert cli.main(["update"]) == 0, capsys.readouterr()
    assert len(applied) == 1 and not updates._read_state().get("failed")


def test_a_schema_behind_is_finished_even_with_no_record_of_the_update(hub, capsys):
    schema, _applied = hub
    assert cli.main(["update"]) == 0, capsys.readouterr()
    assert schema() == _LATEST


def _record_stand_in(pg_cluster, pg_db, monkeypatch) -> None:
    """A host record bound to the database, held in memory and given to every read."""
    import psycopg
    import sw_epg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as connection:
        system = str(connection.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0])
        record = datastore_mode.transition(None, datastore_mode.ENTERPRISE_PG, database_name=pg_db, system_identifier=system,
                                           cutover_id=sw_epg.CUTOVER_ID, epoch=1)
        connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, %s, %s)",
                           (sw_epg.CUTOVER_ID, record.generation, record.epoch))
    state = datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG, record=record)    # what every read answers
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: state)


def test_every_place_names_the_one_command(hub, pg_cluster, pg_db, monkeypatch, capsys):
    """The ready page, `status` and a command that only reads."""
    if datastore_mode.windows():    # the readiness check holds the database against a host record, which a Windows Hub lacks
        _record_stand_in(pg_cluster, pg_db, monkeypatch)
    body = readiness.probe()
    assert _COMMAND in str(body), body
    cli.main(["status"])
    said = capsys.readouterr()
    text = said.out + said.err
    assert _COMMAND in text and "db migrate" not in text, text
    assert _COMMAND in database_ask._UNREAD["schema_incompatible"][1]


@pytest.mark.datastore_legacy_split
def test_update_brings_an_old_schema_up_on_split_stores(split_hub, capsys):
    schema, applied = split_hub
    assert config.load()["modules"]["enterprise"] is True    # the files load whatever the schema is
    assert cli.main(["update"]) == 0, capsys.readouterr()
    said = capsys.readouterr().out
    assert schema() == _LATEST and Action("enterprise_db", "on") in applied[-1]
    assert "database is older" in said and "did not finish" not in said and "The Hub is back" in said
    assert not cmd_core._database_behind(config.load())    # the next `update` asks the release server again


def test_status_names_an_update_cut_after_its_migrations(hub, pg_cluster, pg_db, monkeypatch):
    import psycopg

    from spoolwarden import status

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner")) as conn:
        migrate.run_migrations(conn, pre_dump=False)
    monkeypatch.setattr(updates, "_installer_runs", lambda: False)    # other installs may run on the test host
    updates._write_state(failed=updates.current_version())
    rows = {row.key: row for row in status.rows(config.load(), live_key=False)}
    row = rows["hub.update-unfinished"]
    assert row.state == status.FAIL and _COMMAND in row.fix and updates.current_version() in row.text
