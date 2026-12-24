"""T06-8, D687 (B): one sound event history, written by the files and by the database, converts; a break in either is
still found; what retention removed is counted and printed; on the two filled Hubs with a real PostgreSQL."""
from __future__ import annotations

import argparse
import fnmatch
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from spoolwarden import config
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise.store import activation_archive
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store import event_import, import_registry
from spoolwarden.enterprise.store.health import pg_checks
from spoolwarden.enterprise.store.repos import events as repo
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.import_adapters import core, events
from spoolwarden.inventory import import_look

RUN = "8" * 32                                  # the run of these tests
FIXTURES = ("split_enterprise", "home_turned_enterprise")     # the two filled source Hubs
OLD = datetime.now(timezone.utc) - timedelta(days=800)         # a time retention has long passed


@pytest.fixture
def connection(pg_db, pg_cluster):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as found:
        yield found


@pytest.fixture(autouse=True)
def no_late_note(monkeypatch):
    """A history runs in one process, so a `db-high.xml` the throttle held back would be written while a later step
    reads the files. On a Hub the conversion is a process of its own and holds none."""
    repo.reset_high_note_throttle()
    monkeypatch.setattr(repo, "flush_db_high_note", lambda: None)
    yield
    repo.reset_high_note_throttle()


@pytest.fixture
def superuser(pg_db, pg_cluster):
    """For what no product code does: planted damage, and a database event made old."""
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as found:
        found.execute("SET session_replication_role = replica")
        yield found


class History:
    """One Hub's events, written by the product: the file store while Enterprise is off, the database while it is on."""

    def __init__(self, hub, connection):
        paths = config.paths()
        self.connection = connection                        # the database owner
        self.folder = paths.state / "events"                # the file store
        self.source = core.Source(paths.etc, paths.state, paths.web, hub.inventory, paths.backups)

    def filed(self, now: datetime | None = None) -> int:
        """One chained event written by the file store."""
        return EventStore(self.folder).write("device.paired", {"type": "hub", "id": "x"}, {"type": "hub"},
                                             {"kind": "phone"}, now=now)["id"]

    def stored(self) -> int:
        """One chained event written by the database."""
        return self.connection.execute(
            "SELECT api.event_append(now(), 'device.paired', 'info', ARRAY['hub','x','X'], ARRAY['hub','',''], NULL,"
            " NULL, ARRAY['kind'], ARRAY['phone'], NULL)").fetchone()[0]

    def on(self) -> None:
        event_import.import_from_files(self.connection, events_dir=self.folder)

    def off(self) -> None:
        event_import.carry_to_files(conn=self.connection, events_dir=self.folder)

    def retention(self) -> int:
        """Drop the oldest month with the owner's retention job; answers the last id it removed."""
        name = self.connection.execute("SELECT min(tableoid::regclass::text) FROM audit.event").fetchone()[0]
        assert pg_checks._prune_audit_partition(self.connection, "audit", "event", name.split(".")[-1], 365,
                                                datetime.now(timezone.utc))
        return self.connection.execute("SELECT max(below_id) FROM audit.prune_log").fetchone()[0]

    def convert(self) -> tuple[ci.Imported, cv.Report]:
        """The events' part of a conversion: the import, then the validation with the database's own trail check."""
        ci.open_run(self.connection, RUN, "cut-8", events.ADAPTERS)
        done = ci.import_all(self.connection, self.connection, RUN, self.source, events.ADAPTERS)
        return done, cv.validate(self.connection, RUN, self.source, events.ADAPTERS)


@pytest.fixture(params=FIXTURES)
def history(request, connection) -> History:
    hub = request.getfixturevalue(request.param)
    found = History(hub, connection)
    if request.param == "home_turned_enterprise":
        found.off()         # its file events were made before Enterprise: the file store goes on past the database
    return found


def chain_findings(report) -> list[str]:
    return [f"{f.table} {f.kind} {f.key}" for f in report.findings if f.table == "audit.event"]


ORDERS = {      # Enterprise off, on and off again, with chained events on each side
    "files after a database event": ("stored", "off", "filed", "filed"),
    "on again": ("off", "filed", "on", "stored", "off", "filed"),
    "twice": ("stored", "off", "filed", "on", "stored", "stored", "off", "filed", "on", "stored", "off", "filed"),
    "left on": ("stored", "off", "filed", "on", "stored"),
}


@pytest.mark.parametrize("order", ORDERS)
def test_a_sound_history_of_both_writers_converts(history, order):
    history.off()
    history.on()
    for step in ORDERS[order]:
        getattr(history, step)()
    done, report = history.convert()
    assert report.ok, cv.describe(report)


def _mixed(history) -> list[int]:
    """database, off, three file events: the file events' ids."""
    history.off()
    history.on()
    history.stored()
    history.off()
    return [history.filed() for _ in range(3)]


def _edit(history, ident: int, change) -> None:
    """Apply `change` to the text of the file event `ident`, in the month file that holds it."""
    for path in sorted(history.folder.glob("*.xml")):
        text = path.read_text(encoding="utf-8")
        found = re.search(rf'[ \t]*<(\w+) [^>]*\bid="{ident}"[^>]*?(/>|>.*?</\1>)\s*', text, re.DOTALL)
        if found:
            path.write_text(text[:found.start()] + change(found[0]) + text[found.end():], encoding="utf-8", newline="\n")
            return
    raise AssertionError(f"event {ident} is in no month file")


DAMAGE = {      # each to the middle one of the three file events
    "changed": lambda block: block.replace("phone", "tablet"),
    "missing": lambda block: "",
    "doubled": lambda block: block + block,
}


@pytest.mark.parametrize("damage", [*DAMAGE, "moved"])
def test_damage_to_a_file_event_is_found_and_named(history, damage):
    first, middle, last = _mixed(history)
    if damage == "moved":
        _edit(history, middle, lambda block: block.replace(f'id="{middle}"', f'id="{last + 5}"'))
    else:
        _edit(history, middle, DAMAGE[damage])
    done, report = history.convert()
    named = chain_findings(report) + [f"{r.place} {r.reason}" for r in done.refused]
    after = f"audit.event chain [{last}]"      # the event that no longer follows the one before it
    expected = {        # what the run must say of each
        "changed": [after, f"id {middle} the event fails its hash-chain check"],
        "missing": [after],
        "doubled": ["a second record with this key"],
        "moved": [after, f"id {last + 5} the event fails its hash-chain check"],
    }[damage]
    assert all(any(text in line for line in named) for text in expected), named


@pytest.mark.parametrize("damage", [
    "UPDATE audit.event SET value_values = ARRAY['tablet'] WHERE id = %s",
    "DELETE FROM audit.event WHERE id = %s",
    "UPDATE audit.event SET id = id + 500 WHERE id = %s",
    "INSERT INTO audit.event SELECT (jsonb_populate_record(e, jsonb_build_object('id', id + 500))).* FROM audit.event e"
    " WHERE id = %s",
], ids=("changed", "missing", "moved", "doubled"))
def test_damage_to_a_database_event_the_files_follow_is_found(history, superuser, damage):
    history.off()
    history.on()
    ident = history.stored()
    history.off()
    history.filed()
    superuser.execute(damage, (ident,))
    _done, report = history.convert()
    assert chain_findings(report)


def _removed_in_files(history) -> int:
    """File events long past retention, imported and then removed from the database; a later one follows them."""
    history.off()
    history.on()
    history.off()
    for _ in range(3):
        history.filed(now=OLD)
    history.on()
    last = history.retention()
    history.off()
    history.filed()
    return last


def test_a_history_with_retention_converts_and_lists_what_it_removed(history, connection):
    last = _removed_in_files(history)
    done, report = history.convert()
    assert report.ok, cv.describe(report)
    assert max(done.pruned) == last and ci.journalled_pruned(connection, RUN) == done.pruned


def _events_answer(history, tmp_path) -> list:
    report = import_look.look(history.connection, history.source, run_id=RUN, work=tmp_path / "look",
                              questions=tuple(q for q in import_look.QUESTIONS if q.name == "events"))
    return report.differences


@pytest.mark.parametrize("where", ["in the files", "in the database only", "in neither"])
def test_the_last_id_retention_removed_counts_as_removed(history, connection, superuser, tmp_path, where):
    if where == "in the files":
        last = _removed_in_files(history)
    else:       # the newest event of the old month is one only the database wrote
        history.off()
        history.on()
        history.off()
        history.filed(now=OLD)
        history.on()
        ident = history.stored()
        superuser.execute("UPDATE audit.event SET stored_at = o.stored_at, at = o.at FROM (SELECT stored_at, at"
                          " FROM audit.event ORDER BY stored_at LIMIT 1) o WHERE id = %s", (ident,))
        last = history.retention()
        assert last == ident
        history.stored()
        history.off()
        history.filed()
    ci.open_run(connection, RUN, "cut-8", events.ADAPTERS)
    ci.import_all(connection, connection, RUN, history.source, events.ADAPTERS)
    if where == "in neither":
        superuser.execute("UPDATE audit.chain_head SET pruned_below = pruned_below + 1")
    assert _events_answer(history, tmp_path) == []


def test_the_command_prints_the_events_retention_removed(monkeypatch, capsys):
    from spoolwarden.cli import context

    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(cmd_datastore.demo, "stop", lambda: None)
    monkeypatch.setattr(recovery, "start", lambda **kw: ci.Imported(pruned=[7, 3, 5], holes=["events 8 to 9"]))
    monkeypatch.setattr(activation_archive, "finish", lambda: [])
    monkeypatch.setattr(context, "_run_apply", lambda **kw: 0)     # Enterprise is saved off here: no real set-up of this host
    args = argparse.Namespace(abandon=False, resume=False, resolve=None, keep=None, row=None, yes=True)
    assert cmd_datastore._handle_migrate(args) == 0
    out = capsys.readouterr().out
    assert "Removed by retention, so not imported: 3 events, ids 3 to 7." in out
    assert "Recorded in the event trail: events 8 to 9." in out


# ---- what an adapter leaves out

LEFT_OUT = {        # a file of a store that no adapter reads (a pattern of its path below the Hub's root) -> why
    "*.lock": "a lock, it holds no data",
    "etc/cert.pem": "the Hub's certificate stays in its file in every mode",
    "etc/key.pem": "the certificate's key stays in its file in every mode",
    "etc/config.json": "the Hub's own settings are read from the files in every mode",
    "etc/config.xml": "the Hub's own settings are read from the files in every mode",
    "etc/enterprise/database.xml": "how the Hub reaches the database",
    "state/events/db-high.xml": "the database's own note for the file store; the event import reads it itself",
}


@pytest.mark.skipif(sys.platform == "win32", reason="on Windows the adapters read by path and never call core.open_binary, "
                    "which this test watches")
@pytest.mark.parametrize("name", FIXTURES)
def test_each_file_of_a_store_is_imported_or_named_with_its_reason(request, name, monkeypatch):
    hub = request.getfixturevalue(name)
    paths = config.paths()
    source = core.Source(paths.etc, paths.state, paths.web, hub.inventory, paths.backups)
    stores = [source.etc, source.state, source.web, source.inventory, source.backups]
    files = sorted({path for top in stores if top and top.is_dir() for path in top.rglob("*") if path.is_file()})
    read: set[Path] = set()         # every file an adapter opened
    opened = core.open_binary

    def noted(path):
        read.add(Path(path))
        return opened(path)

    monkeypatch.setattr(core, "open_binary", noted)
    for adapter in import_registry.ADAPTERS:
        with core.anchored(source):
            core.run(adapter, source, lambda row: None)
    unnamed = [str(path.relative_to(paths.etc.parent)) for path in files if path not in read
               and not any(fnmatch.fnmatch(path.relative_to(paths.etc.parent).as_posix(), p) for p in LEFT_OUT)]
    assert unnamed == [], "imported by no adapter and named in no list"
    assert len(read & set(files)) > 10, "the adapters' reads were not seen"
