"""F91 in ENTERPRISE_PG: the records of an import's saves are rows of `intake.save_record`, and an import stopped at any
step is finished once by the same import."""
from __future__ import annotations

import itertools

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import csv_io
from spoolwarden.inventory import import_once, mutations, save_records, save_replay
from test_import_once import FILE, IMPORT, PART, RULES, Killed, folders  # noqa: F401  (`folders`: a fixture)
from test_import_once import (  # noqa: F401  (run again here, with this module's `sm`)
    test_a_changed_file_is_another_import, test_a_refusal_part_way_tells_count_and_row,
    test_a_refused_placement_in_a_later_part_tells_what_was_added, test_a_removed_spool_leaves_the_import_done,
    test_a_repeat_beside_another_one_counts_only_its_own_spools, test_a_second_import_that_stopped_is_finished_by_a_plain_repeat,
    test_a_stopped_command_gives_its_document, test_a_stopped_import_whose_first_record_is_pruned_is_still_finished,
    test_a_stopped_import_is_finished_without_making_a_removed_spool_again, test_a_whole_import_is_never_added_again_by_itself,
    test_a_count_too_large_is_refused_before_the_parts_are_asked, test_a_lost_answer_of_the_hub_says_that_spools_may_be_added,
    test_a_stopped_second_import_tells_each_client_how_to_finish_it, test_a_weight_that_is_no_number_is_the_rows_problem,
    test_after_the_records_are_pruned_nothing_is_added_by_itself, test_one_spool_is_not_told_as_spools,
    test_the_answer_tells_how_often_and_when_the_file_was_imported, test_the_command_adds_nothing_after_the_keeper_finished_it,
    test_the_command_as_root_runs_it_adds_the_file_once, test_with_the_hub_stopped_the_command_says_so_and_adds_nothing,
    test_the_count_and_row_are_right_when_the_inventory_fails_inside_a_part, test_the_word_alone_asks_for_it_too)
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
