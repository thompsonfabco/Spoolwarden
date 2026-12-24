"""T06-4, AT06-4 and AT06-9: the import is journalled, can be continued, can be dropped without a trace and never
writes the source. Stand-in adapters; the store adapters have their own tests (T06-1)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.import_adapters import core

RUN = "1" * 32                  # the run of these tests
SELECTION = "ops.inventory_selection"       # holds one seeded row; only the identity test uses it
TABLE = "ops.hub_usage_state"               # an empty table the stand-in adapters fill


def adapter(code: str, *items, table: str = TABLE) -> core.Adapter:
    return core.Adapter((code,), 1, (table,), lambda source: iter(items))


def row(key: str) -> core.Row:
    return core.Row(TABLE, ("address", key, ""), {"kind": "address", "printer": key, "name": "", "body": "{}"})


FIRST = adapter("A", row("a" * 64))                                                     # one inserted row
STAGED = adapter("B", core.Row("production.artifact_blob", ("d",), {"digest": "d", "data": b"\x00"}),
                 table="production.artifact_blob")                                      # one row that waits


@pytest.fixture
def source(tmp_path) -> core.Source:
    for name in ("etc", "state", "web", "inventory", "backups"):
        (tmp_path / name).mkdir()
    (tmp_path / "state" / "kept").write_bytes(b"source")
    return core.Source(*(tmp_path / n for n in ("etc", "state", "web", "inventory", "backups")))


@pytest.fixture
def connection(pg_db, pg_cluster):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as found:
        yield found


def count(connection, table: str) -> int:
    return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def tree(folder: Path) -> dict:
    return {str(p): p.read_bytes() for p in Path(folder).rglob("*") if p.is_file()}


def test_import_puts_rows_in_and_stages_the_shared_records(connection, source):
    adapters = (FIRST, STAGED)
    ci.open_run(connection, RUN, "cut-1", adapters)
    before = tree(source.state)
    done = ci.import_all(connection, None, RUN, source, adapters)
    assert done.rows == {"A": 1, "B": 1}
    assert count(connection, TABLE) == 1 and count(connection, "sw_meta.import_pending") == 1
    assert count(connection, "production.artifact_blob") == 0
    assert tree(source.state) == before


def test_an_interrupted_import_continues_without_doubling(connection, source):
    def broken(_source):
        yield row("b" * 64)
        raise OSError("disk full")

    second = core.Adapter(("C",), 1, (TABLE,), broken)
    ci.open_run(connection, RUN, "cut-1", (FIRST, second))
    with pytest.raises(OSError):
        ci.import_all(connection, None, RUN, source, (FIRST, second))
    assert count(connection, TABLE) == 1        # the broken domain left nothing
    done = ci.import_all(connection, None, RUN, source, (FIRST, adapter("C", row("b" * 64))))
    assert done.rows == {"A": 1, "C": 1} and count(connection, TABLE) == 2


def test_drop_leaves_the_target_as_it_was(connection, source):
    adapters = (FIRST, STAGED)
    ci.open_run(connection, RUN, "cut-1", adapters)
    ci.import_all(connection, None, RUN, source, adapters)
    ci.drop(connection, None, RUN)
    ci.drop(connection, None, RUN)        # a second drop does nothing
    assert count(connection, TABLE) == 0 and count(connection, "sw_meta.import_pending") == 0
    assert ci.current_run(connection) is None


def test_a_refusal_that_stops_commits_nothing_of_its_domain(connection, source):
    bad = adapter("C", row("b" * 64), core.Refused("C", "file 1", "damaged", stops=True))
    ci.open_run(connection, RUN, "cut-1", (bad,))
    with pytest.raises(ci.ImportStopped, match="damaged"):
        ci.import_all(connection, None, RUN, source, (bad,))
    assert count(connection, TABLE) == 0


def test_a_table_that_holds_rows_refuses_the_run(connection, source):
    connection.execute(f"INSERT INTO {TABLE} (kind, printer, body) VALUES ('address', 'c', 'x')")
    with pytest.raises(ci.ImportStopped, match="already holds rows"):
        ci.open_run(connection, RUN, "cut-1", (FIRST,))
    assert ci.current_run(connection) is None and count(connection, TABLE) == 1


def test_a_read_only_target_publishes_nothing(connection, source):
    ci.open_run(connection, RUN, "cut-1", (FIRST,))
    connection.execute("SET default_transaction_read_only = on")
    with pytest.raises(Exception, match="read-only"):
        ci.import_all(connection, None, RUN, source, (FIRST,))
    connection.execute("SET default_transaction_read_only = off")
    assert count(connection, TABLE) == 0


def test_secrets_go_through_the_helper_and_drop_removes_them(connection, source, monkeypatch):
    from spoolwarden.enterprise import secrets_store

    monkeypatch.setattr(secrets_store, "encrypt_secret", lambda name, value: "enc:v1:AAAA")     # the column takes sealed text only
    secret = core.Row("ops.sealed_secret", ("S08", ""), {"store": "S08", "key": "", core.SECRET_COLUMN: "v"})
    adapters = (adapter("S08", secret, table="ops.sealed_secret"),)
    ci.open_run(connection, RUN, "cut-1", adapters)
    with pytest.raises(ci.ImportStopped, match="helper"):
        ci.import_all(connection, None, RUN, source, adapters)
    assert ci.import_all(connection, connection, RUN, source, adapters).rows == {"S08": 1}
    assert count(connection, "ops.sealed_secret") == 1
    ci.drop(connection, connection, RUN)
    assert count(connection, "ops.sealed_secret") == 0


@pytest.mark.parametrize("codes, written", [(("S08",), 1), (("S08", "S09"), 1)])
def test_two_secrets_under_one_key_stop_the_import(connection, source, monkeypatch, codes, written):
    from spoolwarden.enterprise import secrets_store

    monkeypatch.setattr(secrets_store, "encrypt_secret", lambda name, value: "enc:v1:AAAA")
    secret = core.Row("ops.sealed_secret", ("S08", ""), {"store": "S08", "key": "", core.SECRET_COLUMN: "v"})
    items = (secret,) if len(codes) > 1 else (secret, secret)     # from two adapters, or twice from one
    adapters = tuple(adapter(code, *items, table="ops.sealed_secret") for code in codes)
    ci.open_run(connection, RUN, "cut-1", adapters)
    if len(codes) == 1:     # one adapter's second record is refused and reported; the import goes on
        done = ci.import_all(connection, connection, RUN, source, adapters)
        assert [r.reason for r in done.refused] == ["a second record with this key"]
    else:
        with pytest.raises(ci.ImportStopped, match="two secrets under one key"):
            ci.import_all(connection, connection, RUN, source, adapters)
    assert count(connection, "ops.sealed_secret") == written


def test_an_identity_is_bound_to_the_generation_and_drop_takes_it_back(connection, source):
    key = "d" * 64
    connection.execute(f"INSERT INTO {SELECTION} (selection_key, generation) VALUES (%s, 3)", (key,))
    identity = core.Row(SELECTION, (key,), {"selection_key": key, "imported_identity": "a" * 64})
    adapters = (core.Adapter(("I05",), 1, (SELECTION,), lambda s: iter([identity]), control=(SELECTION,)),)
    ci.open_run(connection, RUN, "cut-1", adapters)
    ci.import_all(connection, None, RUN, source, adapters)
    query = f"SELECT imported_generation FROM {SELECTION} WHERE selection_key = %s"
    assert connection.execute(query, (key,)).fetchone()[0] == 3
    ci.drop(connection, None, RUN)
    assert connection.execute(query, (key,)).fetchone()[0] is None


def test_a_frozen_run_is_imported_only_from_a_split_installation(connection, source):
    phases = []
    run = SimpleNamespace(run_id=RUN, cutover_id="cut-1", source=source, earlier=dm.HOME, set_phase=phases.append,
                          hashes_complete=True)
    (source.state.parent / "snapshot.xml").write_text(
        '<snapshot><entry name="state/kept" sha256="ab"/></snapshot>', encoding="utf-8")
    with pytest.raises(ci.ImportStopped, match="split"):
        ci.import_frozen(connection, None, run, (FIRST,))
    assert phases == [] and ci.current_run(connection) is None
    run.earlier = dm.LEGACY_SPLIT
    assert ci.import_frozen(connection, None, run, (FIRST,)).rows == {"A": 1}
    assert ci.import_frozen(connection, None, run, (FIRST,)).rows == {"A": 1}
    assert phases == ["import", "import"]
    assert connection.execute("SELECT source_hashes, hashes_complete FROM sw_meta.migration_run").fetchone() == (
        {"state/kept": "ab"}, True)


@pytest.mark.parametrize("ident, outcome", [(4, "pruned"), (5, "pruned"), (6, "named")])
def test_an_event_missing_below_the_retention_anchor_is_reported(ident, outcome):
    answers = {"chain_head": (10,), "audit.event WHERE": None, "prune_log": (5,)}

    class Answers:
        def execute(self, query, values=()):
            found = next(answer for part, answer in answers.items() if part in query)
            return SimpleNamespace(fetchone=lambda: found)

    done = ci.Imported()
    sink = ci._Sink(Answers(), RUN, FIRST, done)
    event = core.Row("audit.event", (ident,), {"id": ident})
    if outcome == "named":     # D787: nothing stops here, the validation's records name it
        assert not sink._event_is_missing(event) and done.pruned == []
    else:
        assert not sink._event_is_missing(event) and done.pruned == [ident]


def test_a_stop_hands_over_what_was_refused(connection, source):
    first = adapter("A", row("a"), core.Refused("A", "file 0", "old"))
    bad = adapter("C", core.Refused("C", "file 1", "damaged", stops=True))
    ci.open_run(connection, RUN, "cut-1", (first, bad))
    with pytest.raises(ci.ImportStopped) as stopped:
        ci.import_all(connection, None, RUN, source, (first, bad))
    assert [r.place for r in stopped.value.done.refused] == ["file 0", "file 1"]


def test_a_run_whose_drop_has_begun_is_not_continued(connection, source):
    ci.open_run(connection, RUN, "0" * 32, (FIRST,))
    with connection.transaction():
        ci._note(connection, RUN, ci.DROPPING, {})
    with pytest.raises(ci.ImportStopped, match="being dropped"):
        ci.import_all(connection, None, RUN, source, (FIRST,))
