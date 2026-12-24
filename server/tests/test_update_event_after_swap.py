"""The updater writes `hub.updated` after the program files are another release's: everything the writing needs is
loaded before the swap (a rollback to 0.8.2 printed a traceback and lost the event)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import spoolwarden
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import config, events, release, updates, webhooks
from test_release import make_tarball
from test_updates import Runner, _cfg, env, key, srv  # noqa: F401  (fixtures)

PROGRAM = Path(spoolwarden.__file__).parent  # the program folder the copies are made of
DRIVER = Path(__file__).parent / "update_event_driver.py"  # runs the updater from the copy


def _older_program(dest: Path) -> Path:
    """A program folder of an earlier release: its `webhooks` has no `check_delivery`."""
    shutil.copytree(PROGRAM, dest, ignore=shutil.ignore_patterns("__pycache__"))
    path = dest / "webhooks.py"
    text = path.read_text(encoding="utf-8")
    assert "def check_delivery(" in text
    path.write_text(text.replace("def check_delivery(", "def _not_there_yet("), encoding="utf-8")
    return dest


def _swap_under_updater(tmp_path: Path, srv, op: str, store: str) -> subprocess.CompletedProcess:
    prog = tmp_path / "prog"  # the folder the updater runs from
    shutil.copytree(PROGRAM, prog / "spoolwarden", ignore=shutil.ignore_patterns("__pycache__"))
    older = _older_program(tmp_path / "older")
    latest = srv.by_ver[srv.latest]
    childenv = dict(os.environ)
    childenv["PYTHONPATH"] = os.pathsep.join([str(prog), *filter(None, [childenv.get("PYTHONPATH")])])
    return subprocess.run([sys.executable, str(DRIVER), str(prog), str(older), op, release.PUBKEY, latest.api, store],
                          env=childenv, cwd=tmp_path, capture_output=True, text=True, timeout=120)


def _check(done: subprocess.CompletedProcess, op: str) -> None:
    assert done.returncode == 0, done.stderr
    told = json.loads(done.stdout.splitlines()[-1])
    assert told["rc"] == 0 and told["swapped"], done.stdout + done.stderr
    assert "Traceback" not in done.stderr and "not written" not in done.stderr, done.stderr
    assert "Webhook queue" not in done.stderr, done.stderr
    assert told["late"] == []                      # nothing of the program is read from the other release's files
    newest = events.store().read(kinds=["hub.updated"])["events"][-1]["data"]
    assert (newest["to"], newest["rollback"]) == (("1.0.0", "true") if op == "rollback" else ("1.2.0", "false")), newest


def _prepare(env, srv, op: str) -> None:
    """A Hub on 1.1.0 with 1.0.0 kept (rollback), or one that finds 1.2.0 (update)."""
    srv.add("1.0.0")
    srv.add("1.1.0", tarball=make_tarball("1.1.0"))
    cfg = _cfg(env)
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    if op == "update":
        srv.add("1.2.0")


@pytest.mark.parametrize("op", ["rollback", "update"])
def test_the_event_is_written_over_another_releases_files(env, srv, key, tmp_path, op):
    _prepare(env, srv, op)
    webhooks._db("O20").close()             # a webhook queue exists, so the event is offered to it
    _check(_swap_under_updater(tmp_path, srv, op, "files"), op)


@pytest.mark.parametrize("op", ["rollback", "update"])
def test_the_event_is_written_to_the_database_over_another_releases_files(env, moved_pg, srv, key, tmp_path,
                                                                        monkeypatch, op):
    monkeypatch.setattr(updates, "_schema_fits", lambda target: True)       # the target's schema has its own tests
    monkeypatch.setattr(updates, "_mode_unfit_text", lambda target: None)
    _prepare(env, srv, op)
    _check(_swap_under_updater(tmp_path, srv, op, "database"), op)
