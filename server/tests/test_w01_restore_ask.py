"""The setup page's helper may not become the database superuser's account, so it puts the restore's questions to a
unit of their own and says what the command says. The unit is stood in for here: its entry point runs in this process."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store.restore import ask, command
from spoolwarden.helper import server
from test_w01_restore_ways import _uploaded
from test_w01_t08_3_pg import hub  # noqa: F401 - hub is a fixture

pytestmark = pytest.mark.datastore_record     # the hub fixture binds a record of its own
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs os.geteuid: the Hub fixture names the test account as the trusted owner")    # the case on the `hub` fixture

# the page helper's unit
UNIT = next((Path(__file__).resolve().parents[2] / "install" / "systemd").glob("*-setup@.service"))


def _stand_in(monkeypatch, run):
    """`run` in place of starting a unit, for ask.py alone: the restore's own programs still run."""
    monkeypatch.setattr(ask, "subprocess", SimpleNamespace(run=run, DEVNULL=subprocess.DEVNULL,
                                                           TimeoutExpired=subprocess.TimeoutExpired))


@pytest.fixture
def confined(monkeypatch):
    """This process cannot connect itself; `runs` collects the units it starts instead, each answered at once."""
    runs: list[list[str]] = []

    def run(cmd, **_kw):
        runs.append(cmd)
        out = io.StringIO()
        with monkeypatch.context() as inside, contextlib.redirect_stdout(out):
            inside.setattr(ask, "can_ask_here", lambda: True)     # the question's unit may connect
            inside.setattr(ask, "_answering", False)              # set by the entry point, restored after it
            code = server.main(cmd[cmd.index(ask.ARGUMENT):])
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), "")

    monkeypatch.setattr(ask, "can_ask_here", lambda: False)
    _stand_in(monkeypatch, run)
    return runs


@posix_only
def test_a_kept_database_is_told_from_the_page(hub, confined):
    path = hub.make()
    hub.change_since()
    rc, said = hub.restore(path)
    assert rc == 0, said
    found = _uploaded(hub)
    del confined[:]
    assert command.page_refusal(found) == ("settings_restore_pg_kept", "")
    assert [c[c.index(ask.ARGUMENT) + 1] for c in confined] == [ask.NAMES]


def test_an_unfinished_restore_is_answered_by_the_unit(monkeypatch, confined):
    if os.name == "nt":    # a Windows Hub has no record and asks nothing: stand in for a Linux Hub
        monkeypatch.setattr(dm, "windows", lambda: False)
        monkeypatch.setattr(dm, "read_mode", lambda: dm.ModeState(dm.HOME))
    monkeypatch.setattr(dm, "_restore_journal_there", lambda _p: True)
    monkeypatch.setattr(ask, "held_text", lambda traces: f"asked, traces {traces}")
    assert dm.restore_held_text() == "asked, traces True"


@pytest.mark.parametrize("failure", [OSError("no systemd-run"), subprocess.TimeoutExpired("systemd-run", 1)])
def test_without_an_answer_the_hold_says_only_that(monkeypatch, failure):
    def run(*_a, **_kw):
        raise failure

    _stand_in(monkeypatch, run)
    for traces in (True, False):
        said = ask.held_text(traces)
        assert "cannot be asked from this page" in said and "datastore verify" in said
        assert "PostgreSQL does not answer" not in said
        assert (dm.REASONS[dm.RESTORE_INTERRUPTED] in said) == traces


def test_the_units_answer_is_passed_on(monkeypatch):
    seen: list[list[str]] = []

    def run(cmd, **_kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, '{"held": "the way on"}\n', "")

    _stand_in(monkeypatch, run)
    assert ask.held_text(True) == "the way on"
    cmd = seen[0]
    assert cmd[0] == "systemd-run" and cmd[-6:] == [sys.executable, "-I", "-m", "spoolwarden.helper", ask.ARGUMENT,
                                                   ask.HELD]


def test_only_the_question_has_the_right_to_change_account():
    """The page helper's unit gets no new right; the question's unit gets that one and reading, and writes nothing."""
    helper = UNIT.read_text(encoding="utf-8")
    assert "CAP_SETUID" not in helper and "CAP_SETGID" not in helper
    assert "CapabilityBoundingSet=CAP_SETUID CAP_SETGID CAP_DAC_READ_SEARCH" in ask.UNIT_PROPERTIES
    assert "ProtectSystem=strict" in ask.UNIT_PROPERTIES
    assert not [p for p in ask.UNIT_PROPERTIES if p.startswith("ReadWritePaths")]
