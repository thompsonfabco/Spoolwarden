"""A switch on from the files asks the database first: what a restore left there stops it with nothing changed, and the
command it names settles that from exactly this state (D929)."""
from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, modules, safe_fs
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import cluster, server_ca
from spoolwarden.enterprise.store.restore import command, marks, situation
from test_w01_hold_ends import _database, _no_row
from test_w01_t08_3_pg import hub    # noqa: F401 - the fixture

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]


@pytest.fixture
def switch(hub, monkeypatch):    # noqa: F811
    """A Hub on its files with its local database, and `modules apply` switching Enterprise on; `ran` says how far the
    switch came and `saved` what the settings were given."""
    _no_row(hub)
    dm.record_path().unlink()
    with dm.record_lock():
        dm.write_record(dm.Record(mode=dm.LEGACY_SPLIT))
    dm.forget_cache()
    ran: list[str] = []
    saved: list[bool] = []

    def provision(**kwargs):
        if kwargs["before_bootstrap"] is not None:
            kwargs["before_bootstrap"]()
        ran.append("bootstrap")
        return SimpleNamespace(major=18), False

    monkeypatch.setattr(cluster, "provision_local_cluster", provision)
    monkeypatch.setattr(cluster, "read_database_config", lambda: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: ran.append("migrate"))
    monkeypatch.setattr(server_ca, "remove", lambda: None)
    for name in ("_ensure_service_spool_parent", "_ensure_root_audit_spool", "_relay_emptied_packages",
                 "_remake_empty_certificate", "_write_enterprise_db_dropins", "_regrant_web_access"):
        monkeypatch.setattr(executor, name, lambda *a, **k: None)
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: True)
    monkeypatch.setattr(modules, "save_enterprise", saved.append)

    def on() -> str:
        """The refusal's words, "" when the switch went through."""
        del ran[:], saved[:]
        ex = SimpleNamespace(root=Path("/"), dry=False, _run=None, pg_prep={})
        try:
            executor._enterprise_db(ex, "on")
        except executor.ApplyError as e:
            return f"{e} {e.fix}"
        return ""

    return SimpleNamespace(on=on, ran=ran, saved=saved, hub=hub)


def _databases(hub) -> list:    # noqa: F811
    """Every database of the Hub's with its mark."""
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        found = marks.read(admin)
        names = [row[0] for row in admin.execute("SELECT datname FROM pg_database ORDER BY 1").fetchall()]
    return [(name, found.get(name)) for name in names if name.startswith(hub.epg.dbname)]


def _mark(hub, suffix: str, mark: marks.Mark | None) -> None:    # noqa: F811
    with contextlib.closing(hub.raw("postgres", True)) as admin:
        marks.put(admin, hub.epg.dbname + suffix, mark)


def _stopped(switch, fix: str) -> None:
    record = dm.record_path().read_bytes()
    before = _databases(switch.hub)
    words = switch.on()
    assert "was not switched on" in words and f"run `sudo spoolwarden {fix}`" in words, words
    assert (switch.ran, switch.saved) == ([], [False])
    assert (_databases(switch.hub), dm.record_path().read_bytes()) == (before, record)


def _went_through(switch) -> None:
    assert switch.on() == ""
    assert (switch.ran, switch.saved) == (["bootstrap", "migrate"], [])


def test_nothing_of_a_restore_switches_on(switch):
    _went_through(switch)


def test_an_unfinished_restore_stops_it_until_abandoned(switch):
    hub = switch.hub
    with _database(hub, "_restore", marks.Mark("r1", marks.SCRATCH, marks.LOADED)):
        _mark(hub, "", marks.Mark("r1", marks.KEPT, marks.LOADED))    # as a restore stands before its swap
        _stopped(switch, "restore --abandon")
        said: list[str] = []
        assert command.abandon(out=said.append, run=lambda argv: 0) == 0, said
        assert [name for name, _ in _databases(hub)] == [hub.epg.dbname]
        _went_through(switch)


def test_a_kept_database_stops_it_until_dropped(switch):
    hub = switch.hub
    with _database(hub, "_before_restore", marks.Mark("r1", marks.KEPT, marks.DONE)):
        _mark(hub, "", marks.Mark("r1", marks.LIVE, marks.DONE))
        _stopped(switch, "restore --drop-kept")
        said: list[str] = []
        assert command.drop_kept(yes=True, out=said.append) == 0, said
        assert [name for name, _ in _databases(hub)] == [hub.epg.dbname], said
        _went_through(switch)


def test_a_kept_database_without_a_mark_is_left_and_stops_it(switch):
    with _database(switch.hub, "_before_restore", None):
        _stopped(switch, "datastore verify")
        said: list[str] = []
        assert command.drop_kept(yes=True, out=said.append) != 0
        assert len(_databases(switch.hub)) == 2, said


def test_a_server_that_cannot_be_asked_stops_it(switch, monkeypatch):
    def down(*_a, **_k):
        raise OSError("the server is down")

    monkeypatch.setattr(command, "connect", down)
    words = switch.on()
    assert "could not be asked" in words and "make PostgreSQL answer" in words, words
    assert (switch.ran, switch.saved) == ([], [False])


def test_a_hub_on_postgresql_is_not_asked(switch, monkeypatch):
    dm.record_path().unlink()
    record = SimpleNamespace(mode=dm.ENTERPRISE_PG)
    monkeypatch.setattr(dm, "read_mode", lambda *a, **k: record)
    monkeypatch.setattr(situation, "switch_on_stop", lambda: pytest.fail("asked"))
    _went_through(switch)


@pytest.mark.parametrize("made", [False, True])
def test_the_question_comes_before_the_bootstrap(monkeypatch, tmp_path, made):
    """A cluster made by this run holds nothing: it is not asked."""
    steps: list[str] = []
    info = SimpleNamespace(major=18, port=5432, running=True)
    there = iter((None, info) if made else (info, info))
    monkeypatch.setattr(cluster, "cluster_info", lambda **kw: next(there))
    for name in ("ensure_socket_group_and_dir", "mend_createcluster_conf", "warn_stray_main_clusters",
                 "write_marker", "set_start_conf", "_call_run",
                 "_include_conf_d"):
        monkeypatch.setattr(cluster, name, lambda *a, **k: None)
    monkeypatch.setattr(cluster, "choose_major", lambda **kw: 18)
    monkeypatch.setattr(cluster.pg_release, "packages", lambda major: [])
    monkeypatch.setattr(cluster, "_apply_managed_config", lambda *a, **k: (False, False, False))
    monkeypatch.setattr(cluster, "run_bootstrap", lambda *a, **k: steps.append("bootstrap"))
    monkeypatch.setattr(cluster, "write_local_database_xml", lambda *a, **k: False)
    cluster.provision_local_cluster(root=tmp_path, run=lambda *a, **k: None,
                                    before_bootstrap=lambda: steps.append("asked"))
    assert steps == (["bootstrap"] if made else ["asked", "bootstrap"])
