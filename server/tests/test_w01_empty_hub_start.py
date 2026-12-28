"""A new, empty Hub that has started (and run a nightly backup) is still empty: it moves to PostgreSQL when
Enterprise is first switched on. The events here are written by the program's own code."""
from __future__ import annotations

import os
import threading

import pytest

from spoolwarden import __main__ as hub_main, event_sink
from spoolwarden.apply import executor
from spoolwarden.backup import __main__ as nightly
from spoolwarden.enterprise.store import cluster, conversion_preflight, import_registry
from spoolwarden.import_adapters import core
from spoolwarden.web import slots
from test_w01_t07_8 import _first_install, _phone, _spool

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux mode record")  # the census reads a Linux mode record


def _start(monkeypatch=None, version: str | None = None) -> None:
    """What the Hub does at a start (__main__._report_start), waited for."""
    if version:
        monkeypatch.setattr(hub_main, "__version__", version)
    hub_main._report_start()
    for thread in threading.enumerate():
        if thread.name == "hub-started":
            thread.join(15)


def _finished(kind: str = "true") -> None:
    assert nightly.main(["event-finished", "2026-12-28.tar.gz", "12345", "false", kind]) == 0


def _failed() -> None:
    assert nightly.main(["event-failed", "no space left on the disk", "true"]) == 0


def _install(tmp_path, monkeypatch, *, before=None, after=None, enterprise: bool = False) -> core.Source:
    """A first install; `before` runs ahead of the web unit's pairing, `after` behind it."""
    if before is not None:
        pair = slots.pair_token

        def pair_later(*args, **kwargs):
            before()
            return pair(*args, **kwargs)

        monkeypatch.setattr(slots, "pair_token", pair_later)
    add = None if after is None else (lambda _source: after())
    source = _first_install(tmp_path, monkeypatch, enterprise=enterprise, add=add)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    return source


def _kinds(source) -> list[str]:
    found: list[str] = []
    for adapter in import_registry.ADAPTERS:
        core.run(adapter, source, lambda row: row.table == "audit.event" and found.append(row.values["kind"]))
    return found


def _three_starts(monkeypatch) -> None:
    _start(monkeypatch, "0.8.90")
    _start(monkeypatch, "0.9.0")
    _start(monkeypatch, "0.9.0")


EMPTY = {    # case -> what _install gets: the events of an untouched Hub
    "one-start": lambda mp: {"after": _start},
    "three-starts-two-versions": lambda mp: {"after": lambda: _three_starts(mp)},
    "start-before-pairing": lambda mp: {"before": _start},
    "starts-both-sides": lambda mp: {"before": _start, "after": _start},
    "nightly-in-between": lambda mp: {"before": _start, "after": lambda: (_finished(), _failed(), _start())},
    "nightly-only": lambda mp: {"after": _finished},
}


@pytest.mark.parametrize("case", list(EMPTY))
def test_what_the_hub_writes_by_itself_leaves_it_empty(tmp_path, monkeypatch, case):
    source = _install(tmp_path, monkeypatch, **EMPTY[case](monkeypatch))
    assert {"hub.started", "backup.finished"} & set(_kinds(source)), "the Hub's own events were not written"
    assert not conversion_preflight.read_sources(source)[0]
    assert executor._fresh_census() is not None


def _other_subject() -> None:
    event_sink.emit_stored("hub.started", {"type": "device", "id": "0123456789ab", "name": "phone"},
                           {"version": "0.9.0"})


def _by_a_person() -> None:
    with event_sink.acting({"type": "device", "id": "0123456789ab", "name": "phone"}):
        event_sink.emit_stored("hub.started", "hub", {"version": "0.9.0"})


def _settings_change() -> None:
    event_sink.emit_stored("settings.changed", "hub", {"group": "backup", "names": "backup.keep_days"})


DATA = {    # case -> what the owner did beside a start
    "a-phone": _phone, "a-spool": _spool, "a-settings-change": lambda _s: _settings_change(),
    "another-subject": lambda _s: _other_subject(),
    "a-person": lambda _s: _by_a_person(), "a-backup-made-by-hand": lambda _s: _finished("false"),
}


@pytest.mark.parametrize("case", list(DATA))
def test_the_owners_records_beside_a_start_are_still_data(tmp_path, monkeypatch, case):
    def add(source):
        _start()
        DATA[case](source)

    source = _first_install(tmp_path, monkeypatch, enterprise=False, add=add)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    assert conversion_preflight.read_sources(source)[0]
    assert executor._fresh_census() is None


# a real hub.started row with one thing changed, as the program's own emit would not write it
CHANGED = {
    "a-foreign-field": {"value_names": ["version", "note"], "value_values": ["0.9.0", "x"]},
    "another-field": {"value_names": ["note"]}, "an-empty-value": {"value_values": [""]},
    "another-subject": {"subject_id": "0123456789ab"}, "another-actor": {"actor_type": "user"},
    "a-named-actor": {"actor_name": "Sam"}, "another-severity": {"severity": "warn"},
    "a-condition": {"condition_key": "x"}, "an-undo": {"undo_of": 1}, "another-kind": {"kind": "hub.updated"},
}


@pytest.mark.parametrize("case", list(CHANGED))
def test_only_the_exact_row_is_the_hubs_own(tmp_path, monkeypatch, case):
    source = _install(tmp_path, monkeypatch, after=_start)
    rows: list = []
    for adapter in import_registry.ADAPTERS:
        core.run(adapter, source, lambda row: row.values.get("kind") == "hub.started" and rows.append(row))
    real, seeded = rows[0], import_registry.Seeded(source)
    assert seeded.row(real)
    assert not seeded.row(core.Row(real.table, real.key, {**real.values, **CHANGED[case]}))


def test_the_move_keeps_the_events_and_asks_for_no_backup(tmp_path, monkeypatch, pg_db, pg_cluster):
    """The held events go into audit.event with the rest, and the preflight does not take them for the owner's."""
    import psycopg

    source = _install(tmp_path, monkeypatch, before=_start, after=lambda: (_finished(), _failed(), _start()))
    owner = {"conninfo": pg_cluster.conninfo(dbname=pg_db, user="sw_owner")}
    monkeypatch.setattr(cluster, "_owner_connect_kwargs", lambda _cfg=None: owner)
    cluster.migrate_and_import_events(db_cfg={}, events_dir=source.state / "events", run_self_check=False)
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as connection:
        kinds = [row[0] for row in connection.execute("SELECT kind FROM audit.event ORDER BY id")]
        database = conversion_preflight.read_database(connection, {})
        connection.rollback()
    assert sorted(kinds) == ["backup.failed", "backup.finished", "device.paired", "hub.started", "hub.started"]
    monkeypatch.setattr(conversion_preflight, "_database_facts", lambda: (False, database, ""))
    monkeypatch.setattr(conversion_preflight, "newest_backup", lambda: None)
    assert [r for r in conversion_preflight.check(source).refusals if r.code.startswith("backup")] == []
