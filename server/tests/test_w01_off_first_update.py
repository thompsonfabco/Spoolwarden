"""A Hub whose settings say Enterprise is off keeps its cluster stopped: it is not held for a database that cannot be
asked, neither at the first update nor by a hold written that way (D929). Settings that say on, or nothing, hold."""
from __future__ import annotations

import contextlib

import pytest

from spoolwarden import config, datastore_mode as dm, safe_fs
from spoolwarden.enterprise.store.restore import command, marks
from spoolwarden.enterprise.store.restore import journal as restore_journal
from test_w01_hold_ends import _boot, _database, _held_unasked, _no_row
from test_w01_t08_3_pg import hub    # noqa: F401 - the fixture

pytestmark = [pytest.mark.datastore_record,     # the epg fixture binds a record of its own
              pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")]


def _settings(state: str) -> None:
    """Write the settings files as `state` says: Enterprise "off" or "on", "missing" or "damaged" ones, ones without a
    `modules` dict ("no-modules", "null-modules"), or "off" ones of a Hub marked as moved to PostgreSQL ("moved")."""
    etc = config.paths().etc
    for path in (etc / "config.xml", etc / "config.json"):
        path.unlink(missing_ok=True)
    if state in ("off", "on", "moved"):
        cfg = config.load()
        cfg["modules"] = {"inventory": True, "enterprise": state == "on"}
        config.save(cfg)
        if state == "moved":
            (etc / config.SPLIT_MARKER).write_text("", encoding="utf-8")
        else:    # the fixture's Hub is bound, so the save marked it; one from 0.8.2 has no mark
            (etc / config.SPLIT_MARKER).unlink(missing_ok=True)
    elif state in ("no-modules", "null-modules"):
        (etc / "config.json").write_text('{"modules": null}' if state == "null-modules" else '{"web": {}}',
                                         encoding="utf-8")
    elif state == "damaged":
        (etc / "config.xml").write_text("<config", encoding="utf-8")
        (etc / "config.json").write_text('{"modules": {"enterprise": false}}', encoding="utf-8")


def _stopped(monkeypatch) -> None:
    """The cluster as switching Enterprise off leaves it."""
    def down(*_a, **_k):
        raise OSError("the server is down")

    monkeypatch.setattr(command, "connect", down)
    monkeypatch.setattr(dm, "probe_database", lambda _xml: (dm.DB_NO_ANSWER, "the server is down"))


def test_the_first_update_takes_the_files(hub, monkeypatch):    # noqa: F811
    _settings("off")
    dm.record_path().unlink()
    _stopped(monkeypatch)
    now = _boot()
    assert (now.mode, now.reason) == (dm.LEGACY_SPLIT, "")
    assert dm.restore_held_text() == ""


@pytest.mark.parametrize("state", ["on", "missing", "damaged", "no-modules", "null-modules", "moved"])
def test_settings_that_do_not_say_off_still_hold(hub, monkeypatch, state):    # noqa: F811
    _settings(state)
    held = _held_unasked(monkeypatch)
    _stopped(monkeypatch)
    assert _boot() == held


def test_a_journal_still_holds(hub, monkeypatch):    # noqa: F811
    _settings("off")
    dm.record_path().unlink()
    restore_journal.path().write_text("damaged", encoding="utf-8")
    _stopped(monkeypatch)
    now = _boot()
    assert (now.mode, now.reason) == (dm.RECOVERY_REQUIRED, dm.RESTORE_INTERRUPTED)


def test_a_mark_holds_a_server_that_answers(hub):    # noqa: F811
    _settings("off")
    _no_row(hub)
    dm.record_path().unlink()
    with _database(hub, "_restore", marks.Mark("r1", marks.SCRATCH, marks.NEW)):
        now = _boot()
    assert (now.mode, now.reason) == (dm.RECOVERY_REQUIRED, dm.RESTORE_INTERRUPTED)


@pytest.mark.parametrize("way", ["check-start", "revalidate"])
def test_a_hold_already_written_ends(hub, monkeypatch, way):    # noqa: F811
    _settings("off")
    files = {path: path.read_bytes() for path in config.paths().etc.glob("config.*")}
    _settings("on")
    _held_unasked(monkeypatch)
    for path, data in files.items():    # switched off under the hold, which refuses a save
        path.write_bytes(data)
    _stopped(monkeypatch)
    dm.forget_cache()
    if way == "check-start":
        dm.check_start()
    else:
        dm.revalidate()
    dm.forget_cache()
    now = dm.read_mode().record
    assert (now.mode, now.reason, now.generation) == (dm.LEGACY_SPLIT, "", 2)
