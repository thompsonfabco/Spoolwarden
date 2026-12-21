"""T06-5, AT06-5 and AT06-7: every planted difference is found and named before anything is sealed; a collision choice
is bound to the report it was made from. Stand-in adapters on an empty table."""
from __future__ import annotations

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
    return cv.validate(connection, RUN, source, adapters, trail=lambda: True)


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
