"""T08-2: a loaded database is swapped in only when it is what the manifest says, and starts no sends."""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.enterprise.store.restore import target as restore_target

MIGRATIONS = ((1, "first", "ab"),)    # the made-up applied list


class Database:
    """Two tables' counts behind the two calls `prove` makes of the connection."""

    def __init__(self, counts):
        self.counts = counts            # "schema.table" -> rows
        self.asked = ""                 # the table of the last count

    def transaction(self):
        return nullcontext()

    def cursor(self):
        return nullcontext(self)

    def execute(self, statement, params=None):
        text = statement if isinstance(statement, str) else statement.as_string(None)    # a composed statement
        self.asked = text.split("FROM ")[1].replace('"', "")

    def fetchone(self):
        return (self.counts[self.asked],)


@pytest.fixture(autouse=True)
def reads(monkeypatch):
    monkeypatch.setattr(restore_target, "_query_dump_origin", lambda cur: (MIGRATIONS, "spool", ""))
    monkeypatch.setattr(restore_target, "table_digest", lambda cur, schema, table: f"d-{schema}.{table}")
    monkeypatch.setattr(restore_target, "restore_data_tables", lambda: frozenset({"ops.a", "ops.b"}))


def _manifest(**over):
    values = {"row_counts": {"ops.a": 2, "ops.b": 0}, "table_digests": {"ops.a": "d-ops.a", "ops.b": "d-ops.b"},
              "migrations": MIGRATIONS}
    return SimpleNamespace(**{**values, **over})


def test_a_database_that_matches_is_accepted():
    restore_target.prove(Database({"ops.a": 2, "ops.b": 0}), _manifest(), {"ops.a", "ops.b"})


@pytest.mark.parametrize("counts,over,code", [
    ({"ops.a": 1, "ops.b": 0}, {}, "contents"),
    ({"ops.a": 2, "ops.b": 0}, {"table_digests": {"ops.a": "other", "ops.b": "d-ops.b"}}, "contents"),
    ({"ops.a": 2, "ops.b": 0}, {"migrations": ()}, "migrations"),
    ({"ops.a": 2, "ops.b": 0}, {"table_digests": {}}, "manifest")])
def test_a_difference_is_refused(counts, over, code):
    with pytest.raises(restore_journal.Refused) as refused:
        restore_target.prove(Database(counts), _manifest(**over), {"ops.a", "ops.b"})
    assert refused.value.code == code


def test_a_catalogue_the_load_does_not_fill_is_not_compared_and_an_unnamed_table_is_refused():
    restore_target.prove(Database({"ops.a": 2}), _manifest(), {"ops.a"})
    with pytest.raises(restore_journal.Refused) as refused:
        restore_target.prove(Database({"ops.a": 2}), _manifest(), {"ops.a", "ops.unnamed"})
    assert refused.value.code == "manifest"


def test_the_owner_is_told_each_rule_and_subscription_with_its_address():
    told = restore_target.Inert([], ["https://192.0.2.1/a"], [("u1", "", "https://192.0.2.2/b")]).lines()
    assert "192.0.2.1/a" in told[0] and "u1" in told[1] and "192.0.2.2/b" in told[1]


def test_a_table_with_rows_and_no_data_in_the_dump_is_refused():
    with pytest.raises(restore_journal.Refused) as refused:
        restore_target.prove(Database({"ops.a": 2}), _manifest(row_counts={"ops.a": 2, "ops.b": 3}), {"ops.a"})
    assert refused.value.code == "contents" and "ops.b" in refused.value.message


def test_the_owner_is_told_to_fetch_the_library_again():
    assert "profile library" in restore_target.Inert([], [], [], True).lines()[0]
    assert restore_target.Inert([], [], []).lines() == []


def test_the_owner_is_told_to_send_the_system_profiles_again():
    assert "Bambu Studio's system profiles" in restore_target.Inert([], [], [], system=True).lines()[0]
    assert "system_hash" in restore_target._SYSTEM_META
    assert not any(name.startswith("orca_") for name in restore_target._SYSTEM_META)    # Orca's are in the backup
    assert "rolled the library back" in restore_target.Inert([], [], [], rolled_back=True).lines()[0]
