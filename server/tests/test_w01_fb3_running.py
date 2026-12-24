"""D805: a move that runs is told as running, with "wait" and no command; the command comes once it has stopped. The
status, the public answers, the refusal pages' words, /api/ready, `datastore show` and the status row."""
from __future__ import annotations

import argparse
import asyncio
import json

import pytest
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_setup_page import client, env  # noqa: F401
from test_w01_t06_3 import posix_only

from spoolwarden import datastore_mode as dm, datastore_status as ds, readiness, status
from spoolwarden.api import routes_core
from spoolwarden.cli import cmd_datastore

pytestmark = posix_only     # flock and a root-like record folder
RESUME = "datastore migrate --resume"      # what a stopped move is told, and a running one never


@pytest.fixture
def rec(tmp_path):
    """A record folder of the test's own, put back before the database harness looks at the record."""
    path = tmp_path / "authority" / dm.RECORD_NAME
    with pytest.MonkeyPatch.context() as own:
        own.setattr(dm, "record_path", lambda: path)
        dm.forget_cache()
        dm.ensure_folder()
        yield path
    dm.forget_cache()


def _record(mode, generation=1, **fields) -> None:
    with dm.record_lock():
        dm.write_record(dm.Record(mode, generation=generation, **fields))


def _moving(rec) -> None:
    _record(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)


def _row():
    return next(row for row in status.datastore_rows() if row.key == "hub.datastore-mode")


def _show(capsys) -> str:
    cmd_datastore._handle_show(argparse.Namespace())
    return capsys.readouterr().out


def _ready_action(monkeypatch) -> str:
    monkeypatch.setattr(readiness, "probe", lambda: {"ready": False, "reason": "migrating", "action": "wait"})
    reply = asyncio.run(routes_core.ready(None))
    return json.loads(reply.body)["action"]


def test_a_running_move_is_waited_for_and_names_no_command(rec, monkeypatch, capsys):
    _moving(rec)
    with ds.running():
        ds.publish("import", run="a" * 8, done=3, total=10)
        for answer in (ds.view(), ds.withheld(), ds.unanswered()):
            assert (answer["reason"], answer["action"]) == ("migrating", "wait for the move to end")
        assert ds.stopped_move("migrating") is None and _ready_action(monkeypatch) == "wait"
        row = _row()
        assert row.state == status.INFO and RESUME not in row.fix
        shown = _show(capsys)
        assert "fix: wait for the move to end" in shown and "sudo" not in shown


def test_a_stopped_move_is_told_the_command_everywhere(rec, monkeypatch, capsys):
    _moving(rec)
    with ds.running():
        ds.publish("import", run="a" * 8, done=3, total=10)
    for answer in (ds.view(), ds.withheld(), ds.unanswered()):
        assert answer["reason"] == ds.STOPPED and RESUME in answer["action"]
    assert RESUME in ds.stopped_move("migrating")[1] and RESUME in _ready_action(monkeypatch)
    assert ds.stopped_move("recovery_required") is None
    row = _row()
    assert row.state == status.FAIL and RESUME in row.fix
    shown = _show(capsys)
    assert RESUME in shown and "wait for the move" not in shown


def test_a_silent_hub_during_the_last_steps_of_a_move_is_the_move(rec):
    """The record names the target already and the run waits for the Hub."""
    _record(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    with ds.running():
        ds.publish("archive", run="a" * 8)
        assert ds.view(ready=lambda: None)["reason"] == "migrating"
        assert ds.unanswered()["reason"] == "migrating"
        ds.publish("finished", run="a" * 8)
        assert ds.unanswered()["reason"] == ds.UNANSWERED


def test_the_setup_page_that_cannot_open_tells_a_stopped_move(app, rec):
    reader = client(app)
    _moving(rec)
    with ds.running():
        ds.publish("import", run="a" * 8, done=3, total=10)
        assert RESUME not in reader.get("/setup").text
    reply = reader.get("/setup")
    assert reply.status_code == 503 and f"<code>sudo spoolwarden {RESUME}</code>" in reply.text


@pytest.mark.parametrize("running", [True, False])
def test_the_public_answer_says_running_or_stopped_in_one_word_and_nothing_more(rec, running):
    """D813: a client that is not signed in learns that the move runs or has stopped, no phase, time or path."""
    _moving(rec)
    with ds.running():
        ds.publish("import", run="a" * 8, done=3, total=10)
        answer = ds.withheld() if running else None
    answer = answer or ds.withheld()
    assert set(answer) == {"format", "available", "mode", "reason", "action", "action_id"}
    assert answer["reason"] == ("migrating" if running else "conversion_stopped")
