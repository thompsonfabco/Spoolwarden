"""T06-5, AT06-5 and AT06-7: every planted difference is found and named before anything is sealed; a collision choice
is bound to the report it was made from. Stand-in adapters on an empty table."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.import_adapters import core

RUN = "2" * 32                      # the run of these tests
TABLE = "ops.hub_usage_state"       # an empty table the stand-in adapter fills
STAGED = "production.artifact_blob"     # a table whose rows wait for the activation


def row(name: str) -> core.Row:
    return core.Row(TABLE, ("address", name, ""), {"kind": "address", "printer": name, "name": "", "body": "{}"})


ADAPTERS = (core.Adapter(("A",), 1, (TABLE,), lambda source: iter([row("a"), row("b")])),)     # two rows


@pytest.fixture
def source(tmp_path) -> core.Source:
    for name in ("etc", "state", "web", "inventory", "backups"):
        (tmp_path / name).mkdir()
    return core.Source(*(tmp_path / n for n in ("etc", "state", "web", "inventory", "backups")))


@pytest.fixture
def connection(pg_db, pg_cluster):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as found:
        yield found


def imported(connection, source, adapters=ADAPTERS):
    ci.open_run(connection, RUN, "cut-2", adapters)
    ci.import_all(connection, None, RUN, source, adapters)


def check(connection, source, adapters=ADAPTERS):
    return cv.validate(connection, RUN, source, adapters, trail=lambda connection: True)


def kinds(report) -> list[tuple[str, str]]:
    return [(f.table, f.kind) for f in report.findings]


def test_a_complete_import_passes(connection, source):
    imported(connection, source)
    assert check(connection, source).ok


@pytest.mark.parametrize("damage, expected", [
    (f"DELETE FROM {TABLE} WHERE printer = 'a'", "missing"),
    (f"UPDATE {TABLE} SET body = 'x' WHERE printer = 'a'", "differs"),
    (f"INSERT INTO {TABLE} (kind, printer, body) VALUES ('address', 'z', 'x')", "extra"),
])
def test_a_planted_difference_names_the_table(connection, source, damage, expected):
    imported(connection, source)
    connection.execute(damage)
    assert kinds(check(connection, source)) == [(TABLE, expected)]


def test_a_changed_staged_payload_is_found(connection, source):
    blob = core.Row(STAGED, ("d" * 64,), {"digest": "d" * 64, "byte_length": 1, "chunk_count": 1})
    adapters = (core.Adapter(("O40",), 1, (STAGED,), lambda s: iter([blob])),)
    imported(connection, source, adapters)
    connection.execute("UPDATE sw_meta.import_pending SET payload = '{}'")
    assert kinds(check(connection, source, adapters)) == [(STAGED, "differs")]


def test_a_broken_file_chain_is_found():
    found = cv._Check(None, RUN)
    found.chain = [(1, b"0", b"1"), (2, b"1", b"2"), (3, b"x", b"3")]
    found.file_chain()
    assert [(f.kind, f.key) for f in found.findings] == [("chain", "[3]")]


def test_a_choice_is_bound_to_the_current_report_and_respects_append_only(connection, source):
    imported(connection, source)
    collision = ["A", "ops.some", "[1]", "s", "t"]
    connection.execute("UPDATE sw_meta.migration_run SET report_revision = 1, domains = domains || %s",
                       ('{"_report": [["A", "ops.some", "[1]", "s", "t"]]}',))
    with pytest.raises(cv.ChoiceRefused, match="not the current"):
        cv.resolve(connection, RUN, 2, collision[1], collision[2], "existing")
    with pytest.raises(cv.ChoiceRefused, match="only takes new"):
        cv.resolve(connection, RUN, 1, "audit.condition", "[1]", "source")
    cv.resolve(connection, RUN, 1, collision[1], collision[2], "existing")
    (choice,) = connection.execute("SELECT choices FROM sw_meta.migration_run").fetchone()[0]
    assert (choice["source"], choice["target"], choice["revision"], choice["keep"]) == ("s", "t", 1, "existing")
    ci.drop(connection, None, RUN)
    assert connection.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0] == 0


def test_a_table_the_source_has_nothing_for_must_be_empty(connection, source):
    adapters = (core.Adapter(("A",), 1, (TABLE,), lambda s: iter([])),)
    imported(connection, source, adapters)
    connection.execute(f"INSERT INTO {TABLE} (kind, printer, body) VALUES ('address', 'z', 'x')")
    assert kinds(check(connection, source, adapters)) == [(TABLE, "extra")]


BLOB = core.Row(STAGED, ("d" * 64,), {"digest": "d" * 64, "byte_length": 1, "chunk_count": 1})     # one waiting row
BLOBS = (core.Adapter(("O40",), 1, (STAGED,), lambda s: iter([BLOB])),)                            # its adapter


def test_a_waiting_row_the_source_does_not_have_is_found(connection, source):
    imported(connection, source, BLOBS)
    connection.execute("INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
                       " SELECT run_id, target_table, 'other', seq + 1, payload, digest FROM sw_meta.import_pending")
    assert kinds(check(connection, source, BLOBS)) == [(STAGED, "extra")]


def test_a_row_enterprise_already_holds_differently_is_a_collision(connection, source):
    connection.execute(f"INSERT INTO {STAGED} (digest, byte_length, chunk_count) VALUES (%s, 2, 1)", ("d" * 64,))
    imported(connection, source, BLOBS)
    report = check(connection, source, BLOBS)
    assert kinds(report) == [(STAGED, "collision")]
    cv.resolve(connection, RUN, report.revision, STAGED, report.findings[0].key, "existing")
    assert check(connection, source, BLOBS).ok


def test_the_trail_is_checked_while_the_record_says_migrating(connection, monkeypatch, pg_role_conn):
    from spoolwarden import datastore_mode as dm

    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.MIGRATING))
    assert cv._database_trail(connection)
    month = datetime.now(timezone.utc).replace(day=1)
    following = (month + timedelta(days=32)).replace(day=1)
    connection.execute(f"CREATE TABLE IF NOT EXISTS audit.event_y{month:%Y}m{month:%m} PARTITION OF audit.event"
                       f" FOR VALUES FROM ('{month:%Y-%m}-01 00:00:00+00') TO ('{following:%Y-%m}-01 00:00:00+00')")
    with pg_role_conn("postgres", autocommit=True) as planted:
        planted.execute("SET session_replication_role = replica")     # only the row, no projection triggers
        planted.execute("INSERT INTO audit.event (id, at, kind, severity, subject_type, actor_type, security,"
                        " chain_version) VALUES (1, now(), 'auth.login', 'info', 'hub', 'user', false, 2)")
    assert not cv._database_trail(connection)     # a security kind without a hash


@pytest.mark.parametrize("spools", [[1, 2], []])
def test_an_array_column_is_compared_by_its_own_type(connection, source, spools):
    sessions = "monitoring.drying_session"       # spool_ids is bigint[]; psycopg types small numbers smaller

    def read(_source):
        return iter([core.Row(sessions, ("s", "a", "1"), {
            "scope": "s", "authority": "a", "id": "1", "spool_ids": spools, "state": "running",
            "started_at": datetime(2026, 1, 1, tzinfo=timezone.utc)})])

    adapters = (core.Adapter(("A",), 1, (sessions,), read),)
    imported(connection, source, adapters)
    assert check(connection, source, adapters).ok
    connection.execute(f"UPDATE {sessions} SET spool_ids = '{{2,1}}'")
    assert kinds(check(connection, source, adapters)) == [(sessions, "differs")]
