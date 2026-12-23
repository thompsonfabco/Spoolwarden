"""F91 in ENTERPRISE_PG: the records of an import's saves are rows of `intake.save_record`, and an import stopped at any
step is finished once by the same import."""
from __future__ import annotations

import itertools

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import csv_io
from spoolwarden.inventory import import_once, mutations, save_records, save_replay
from test_import_once import FILE, IMPORT, PART, RULES, Killed
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t04_8b_3 import client  # noqa: F401  (fixture)


@pytest.fixture
def sm(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(import_once, "PART", PART)
    monkeypatch.setattr(save_replay, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    save_records._kept.clear()
    yield client
    save_records._kept.clear()


def _import(sm, data=FILE, dry_run=False):
    return csv_io.import_spools(sm, data, dry_run=dry_run, rules=RULES, import_id=IMPORT)


def _cut(sm, monkeypatch, at: int) -> None:
    """The Hub ends at the `at`-th step: before or after a request that writes, or before or after a record is stored."""
    steps = itertools.count(1)

    def tick(method="POST", *_):
        if method != "GET" and next(steps) == at:
            raise Killed()
    real = save_records.store

    def store(rec):
        tick()
        real(rec)
        tick()
    monkeypatch.setattr(save_records, "store", store)
    sm.before = sm.after = tick


@pytest.mark.parametrize("at", [1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 14, 16, 18, 20, 22, 24])
def test_an_import_stopped_at_a_step_is_finished_once(sm, monkeypatch, at):
    with monkeypatch.context() as stop:
        _cut(sm, stop, at)
        with pytest.raises(Killed):
            _import(sm)
    sm.before = sm.after = lambda *a: None
    save_records._kept.clear()
    there = len(sm.get("spool"))
    assert _import(sm, dry_run=True)["before"] == there
    assert _import(sm)["add"] == 5 - there
    assert len(sm.get("spool")) == 5 and _import(sm)["add"] == 0 and len(sm.get("spool")) == 5
    assert len(save_records.keys()) == 3


def test_a_changed_file_under_the_same_id_is_refused(sm):
    _import(sm)
    with pytest.raises(csv_io.CsvError) as refused:
        _import(sm, FILE.replace("Red", "Blue"))
    assert refused.value.code == "csv_import_changed" and len(sm.get("spool")) == 5
