"""F120: a Hub with Enterprise on keeps the conditions.xml of the day it was turned on, while its raised conditions live
on in the database. The move to the database takes the database's answer: it asks nobody, and what was cleared since
stays cleared. The files and rows are written as 0.8.2 wrote them: by the file store, by the import that turning
Enterprise on runs, and by `api.event_append`."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from spoolwarden.enterprise.store import activation, event_import
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.import_adapters import core, events

RUN = "3" * 32                                      # the run of these tests
WHEN = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)   # when the Hub raised its checks into the files
RAISED = ("label-reader.anthropic-key", "label-reader.not-installed", "weigh-station.answering")     # as in F120
ADAPTERS = tuple(a for a in events.ADAPTERS if a.codes[0] in ("O01", "O02", "O03", "O04b"))     # the event store's


@pytest.fixture
def source(tmp_path) -> core.Source:
    for name in ("etc", "state", "web", "inventory", "backups"):
        (tmp_path / name).mkdir()
    return core.Source(*(tmp_path / n for n in ("etc", "state", "web", "inventory", "backups")))


def _conditions(owner) -> dict[str, tuple]:
    rows = owner.execute("SELECT key, event_id, value_values FROM audit.condition").fetchall()
    return {key: (event_id, values) for key, event_id, values in rows}


def _hub_writes(service, kind: str, key: str, state: str, text: str) -> None:
    """One check event of the running Hub."""
    with service.write.task("maintenance") as tx:
        events_repo.append_via_api(
            tx, at=datetime.now(timezone.utc), kind=kind, severity="warn" if state == "raised" else "ok",
            subject=("hub", "", ""), actor=("hub", "", ""), condition=(f"check:{key}", state), data={"text": text})


def test_the_move_keeps_the_conditions_the_database_holds(pg_store, pg_role_conn, source):
    files = EventStore(source.state / "events")
    for key in RAISED:
        files.write("check.failed", {"type": "hub"}, "hub", {"text": "before"}, key=key, now=WHEN)
    with pg_role_conn("sw_owner", autocommit=True) as owner:
        assert event_import.import_from_files(owner, events_dir=source.state / "events") == 3
        service = pg_store["service"]
        for key in RAISED:                          # each check came right once
            _hub_writes(service, "check.ok", key, "cleared", "fine")
        for key in RAISED[:2]:                      # two of them need a look again, the third stays fine
            _hub_writes(service, "check.failed", key, "raised", "again")
        held = _conditions(owner)
        assert sorted(held) == [f"check:{key}" for key in RAISED[:2]]

        ci.open_run(owner, RUN, "cut-3", ADAPTERS)
        ci.import_all(owner, None, RUN, source, ADAPTERS)
        report = cv.validate(owner, RUN, source, ADAPTERS, trail=lambda connection: True)
        assert report.findings == []
        with owner.transaction(), owner.cursor() as cur:
            activation._release_waiting(cur, RUN)
        assert _conditions(owner) == held


def test_a_condition_newer_than_the_database_is_still_moved(pg_role_conn, source):
    files = EventStore(source.state / "events")         # Enterprise copied nothing: the file's record is the only one
    files.write("check.failed", {"type": "hub"}, "hub", {"text": "only in the file"}, key=RAISED[0], now=WHEN)
    with pg_role_conn("sw_owner", autocommit=True) as owner:
        ci.open_run(owner, RUN, "cut-3", ADAPTERS)
        ci.import_all(owner, None, RUN, source, ADAPTERS)
        assert cv.validate(owner, RUN, source, ADAPTERS, trail=lambda connection: True).findings == []
        with owner.transaction(), owner.cursor() as cur:
            activation._release_waiting(cur, RUN)
        assert list(_conditions(owner)) == [f"check:{RAISED[0]}"]
