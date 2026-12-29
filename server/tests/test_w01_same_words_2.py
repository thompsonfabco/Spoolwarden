"""The places that still told a stopped move as one to wait for, or a busy Hub as silent or well."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_datastore_ready import bound_database  # noqa: F401 - a real database of its own
from test_setup_page import client, env  # noqa: F401
from test_w01_t06_3 import posix_only
from test_w01_t09_1 import real, rec, three  # noqa: F401 - fixtures

from spoolwarden import cli, csv_io, datastore_mode as dm, datastore_status as ds, history_cli, locations_cli, output, spools_cli
from spoolwarden.apply import executor
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import conversion_preflight

WAIT = dm.ACTIONS["migrating"]      # what only a move that really runs is told
WAYS = {                            # how the move stopped -> the action id of the way on
    "plain": ds.STOPPED, "abandon": f"{ds.STOPPED}.abandon", "resume": f"{ds.STOPPED}.resume"}
SPOOL_COMMANDS = [["spools"], ["spool", "show", "1"], ["activity"], ["usage"]]    # each needs the running Hub


def _stop(rec, way: str) -> str:
    """A move that stopped this way; gives the action that ends it (as in test_w01_same_words, a browser lane file)."""
    if way == "resume":
        rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
        ds.publish("activate", run="a" * 8)
    else:
        rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
        ds.publish("abandoning" if way == "abandon" else "import", run="a" * 8)
    return ds.ACTIONS[WAYS[way]]


def _words(capsys) -> str:
    out, err = capsys.readouterr()
    return " ".join((out + err).split())


def _exception_places(monkeypatch, capsys) -> dict[str, str]:
    """What the places say that read the refusal itself."""
    refused = dm.DatastoreRefused("migrating", "a store", mode=dm.MIGRATING)
    output.reset()
    locations_cli._save_refused(refused)
    locations = _words(capsys)

    def refuse():
        raise refused

    monkeypatch.setattr(conversion_preflight, "prepare_backup", refuse)
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    cmd_datastore._handle_prepare_backup(SimpleNamespace())
    prepare = _words(capsys)
    monkeypatch.setattr(csv_io, "rows_of_spools", lambda *a: [])    # no file is read
    sentence, fix, doc = history_cli._failure("spools", "", refused)
    fields = ds.refusal_fields(refused)     # what the database status rows carry
    return {"locations": locations, "prepare-backup": prepare, "log line": str(refused),
            "history import": f"{sentence} {fix} {doc}", "db status": f"{fields['message']} {fields['action']}"}


@posix_only
@pytest.mark.parametrize("way", sorted(WAYS))
def test_a_refusal_of_a_stopped_move_names_the_way_on(rec, monkeypatch, capsys, way):
    action = _stop(rec, way)
    for place, text in _exception_places(monkeypatch, capsys).items():
        assert action.lower()[1:] in text.lower() and WAIT not in text.lower(), (place, text)
    if way != "resume":     # verify names no move that stopped after the activation
        text = "\n".join(dm.verify()[1])
        assert f"fix: {action}" in text and ds.REASONS[ds.STOPPED] in text and WAIT not in text


@posix_only
def test_a_refusal_of_a_running_move_still_says_wait(rec, monkeypatch, capsys):
    rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
    with ds.running():
        ds.publish("import", run="a" * 8)
        for place, text in _exception_places(monkeypatch, capsys).items():
            assert "datastore migrate" not in text, (place, text)
        assert f"fix: {WAIT}" in dm.verify()[1]


@pytest.fixture
def no_hub(monkeypatch):
    """No Hub answers the command line."""
    monkeypatch.setattr(cli.context, "_server_api", lambda: None)
    monkeypatch.setattr(cli, "_server_api", lambda: None)


@posix_only
@pytest.mark.parametrize("way", ["abandon", "plain"])
@pytest.mark.parametrize("argv", SPOOL_COMMANDS, ids=" ".join)
def test_a_spool_command_names_the_way_on_of_a_stopped_move(rec, monkeypatch, capsys, no_hub, way, argv):
    action = _stop(rec, way)
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    cli.main(argv)
    text = _words(capsys)
    assert action in text and "start it:" not in text, text


@posix_only
@pytest.mark.parametrize("info, says", [
    ("", "the Hub is not running"), ("answered 503 pool_exhausted", "Enterprise database is busy")])
def test_a_spool_command_tells_a_stopped_hub_from_a_busy_one(rec, monkeypatch, capsys, info, says):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    silent = "does not answer (URLError)"      # nothing listens
    monkeypatch.setattr(executor, "https_local_refusal", lambda url, **_kw: f"{url} {info or silent}")
    output.reset()
    spools_cli.down()
    assert says in _words(capsys)


@posix_only
@pytest.mark.parametrize("info, reason", [
    ("answered 503", ds.UNANSWERED), ("answered 503 database_unreachable", "database_unreachable"),
    ("does not answer (TimeoutError)", ds.UNANSWERED)])
def test_datastore_show_is_not_all_well_when_only_the_readiness_check_answers(rec, monkeypatch, capsys, info, reason):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    monkeypatch.setattr(executor, "https_local_refusal",
                        lambda url, **_kw: "" if url.endswith("ready") else f"{url} {info}")
    assert cmd_datastore._handle_show(SimpleNamespace()) == 1
    assert f"not ready: {reason}:" in capsys.readouterr().out


@contextlib.contextmanager
def _used_up():
    """Every pooled connection of the Hub is taken, for real."""
    held = store.get("service")
    with contextlib.ExitStack() as taken:
        for connector in (held._read_connector, held._write_connector):
            for _ in range(connector._spec.max_size):
                taken.enter_context(connector.connection())
        yield


@posix_only
@pytest.mark.datastore_record      # it has a record of its own
def test_the_status_routes_say_busy_when_a_pool_is_really_used_up(three):
    with _used_up():    # no sign-in has been looked up yet: each one waits for a connection
        for name, ask in three.routes.items():
            code, body = ask()
            assert code == 200 and body.get("busy") is True and body["reason"] in ("", ds.UNANSWERED), (name, body)


@posix_only
@pytest.mark.datastore_record      # it has a record of its own
def test_datastore_show_is_not_all_well_with_a_real_used_up_pool(real, capsys):
    assert cmd_datastore._handle_show(SimpleNamespace()) == 0
    capsys.readouterr()
    with _used_up():
        code = cmd_datastore._handle_show(SimpleNamespace())
    out = capsys.readouterr().out
    assert code == 1 and ("busy: " in out or ds.REASONS[ds.UNANSWERED] in out), out
