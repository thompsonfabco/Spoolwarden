"""Seven answers of the Hub's commands and Checks name the true state and a step that works in it (a to g)."""
from __future__ import annotations

import argparse
import builtins
import http.server
import json
import os
import ssl
import threading
from types import SimpleNamespace

import pytest

from spoolwarden import cli, config, database_ask, enterprise_removal, moved_store, output, pairing, status
from spoolwarden.cli import cmd_datastore, context
from spoolwarden.enterprise import db_cli, secrets_store
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import (audit_spool, break_glass, cluster, conninfo, conversion_recovery, health,
                                          remote_restore, reverse_export)
from spoolwarden.enterprise.store.conversion_freeze import FreezeRefused
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.restore import command, situation

LOCAL_START = "sudo spoolwarden enterprise db start"     # today's words for a database on the Hub
UNIT = "postgresql@17-spoolwarden.service"               # the local cluster's unit, as a stand-in
FINISH = "sudo bash /etc/spoolwarden-export-trust/finish-purge.sh --purge"    # the command a removal mark names
posix = pytest.mark.skipif(os.name == "nt", reason="owners and links of a Linux Hub")    # Linux-only tests


def _settings(monkeypatch, mode: str | None) -> None:
    def load():
        if mode is None:
            raise OSError("database.xml cannot be read")
        return SimpleNamespace(mode=mode, dbname="spoolwarden")

    monkeypatch.setattr(conninfo, "load_config", load)


# ---------------------------------------------------------------- a: enterprise db status, database away

@pytest.mark.parametrize("mode, told", [("remote", "Check the database server and the network to it"), ("local", LOCAL_START),
                                        (None, "on the database's machine")])
def test_a_db_status_names_a_step_for_where_the_database_runs(monkeypatch, capsys, mode, told):
    _settings(monkeypatch, mode)

    def away():
        raise StoreUnavailable("no answer")

    monkeypatch.setattr(health, "status_row", away)
    monkeypatch.setattr(health, "db_panel_summary", away)
    monkeypatch.setattr(cluster, "cluster_info", lambda: None)
    monkeypatch.setattr(break_glass, "is_active", lambda: False)
    monkeypatch.setattr(audit_spool, "backlog_count", lambda **_k: 0)
    monkeypatch.setattr(audit_spool, "refused_count", lambda **_k: 0)
    assert db_cli._cmd_db_status(err_line=print) == 1
    said = " ".join(capsys.readouterr().out.split())
    assert told in said, said
    assert ("enterprise db start" in said) is (mode == "local"), said


# ---------------------------------------------------------------- b: a lock or statement limit

@pytest.mark.parametrize("reason", ["55P03", "LockNotAvailable", "57014", "QueryCanceled"])
def test_b_a_limit_does_not_speak_of_a_service_on_this_machine(reason):
    fix = database_ask.say_unread(reason)[1]
    assert "service" not in fix and "restart PostgreSQL on the database's machine" in fix, fix


# ---------------------------------------------------------------- c: rebind --archive --disaster

@pytest.mark.parametrize("disaster, yes", [(True, False), (True, True), (False, False), (False, True)])
def test_c_a_disaster_rebind_says_what_it_switches_off_before_it_asks(monkeypatch, capsys, disaster, yes):
    def rebind(database, archive, confirm, **kw):
        stop = confirm(remote_restore.Checked(database, "spoolwarden", kw["disaster"]))
        return stop or 0, [], None

    monkeypatch.setattr(remote_restore, "rebind", rebind)
    monkeypatch.setattr(output, "terminal", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda prompt="": print(prompt) or "bind")
    args = argparse.Namespace(database="new", archive="backup.zip", disaster=disaster, yes=yes, password_file=None)
    assert cmd_datastore._rebind_archive(args) == 0
    said = " ".join(capsys.readouterr().out.split())
    line = "Every service-account key and the SCIM token are invalidated and must be issued again."
    assert (line in said) is disaster, said
    if disaster:
        assert line in command._DISASTER_LINES
        assert yes or said.index(line) < said.index("Type bind"), said


# ---------------------------------------------------------------- d: a full removal that was cut off

@pytest.fixture
def mark(tmp_path, monkeypatch):
    path = tmp_path / "database-removed"
    monkeypatch.setattr(status, "_REMOVAL_MARK", path, raising=False)
    monkeypatch.setattr(status, "_ROOT_UID", os.getuid() if hasattr(os, "getuid") else 0, raising=False)
    return path


def _first_row():
    return next(iter(status.rows(config._merge(config.DEFAULTS, {}))))


def test_d_the_mark_is_in_the_folder_the_removal_writes_to():
    assert status._REMOVAL_MARK == reverse_export.TRUST_DIR / "database-removed"


@posix
def test_d_the_checks_begin_with_the_removal_and_its_command(mark, monkeypatch):
    mark.write_text(f"2026-01-01T00:00:00Z\nfinish with: old\nfinish with: {FINISH}\n", encoding="utf-8")
    row = _first_row()
    assert (row.key, row.group, row.state, row.fix) == ("hub.removal-unfinished", "Hub", status.FAIL, FINISH)
    assert "did not finish" in row.text

    def down():
        raise moved_store.Unreachable("no answer")

    monkeypatch.setattr(config, "load", down)
    assert next(iter(status.rows())).fix == FINISH


@posix
@pytest.mark.parametrize("odd", ["link", "owner", "no line", "too large", "not text", "control"])
def test_d_an_odd_mark_names_no_command(mark, tmp_path, monkeypatch, odd):
    text = f"finish with: {FINISH}\n"
    if odd == "link":
        (tmp_path / "other").write_text(text, encoding="utf-8")
        mark.symlink_to(tmp_path / "other")
    elif odd == "too large":
        mark.write_text(text + "x" * (64 * 1024), encoding="utf-8")
    elif odd == "not text":
        mark.write_bytes(b"\xff\n" + text.encode())
    else:
        mark.write_text({"no line": "removed\n", "control": "finish with: a\x1b[2J\n"}.get(odd, text), encoding="utf-8")
    if odd == "owner":
        monkeypatch.setattr(status, "_ROOT_UID", os.getuid() + 1)
    row = _first_row()
    assert (row.key, row.fix) == ("hub.removal-unfinished", "") and "did not finish" in row.text


def test_d_without_a_mark_there_is_no_row(mark):
    assert list(status._removal_rows()) == [] and _first_row().key != "hub.removal-unfinished"


# ---------------------------------------------------------------- e: every database connection is taken

@pytest.fixture
def hub_answers(tmp_path):
    """A Hub's HTTPS address on this machine; set `.answer` to (status, body). Returns its port and setter."""
    pairing.make_cert("localhost", ["127.0.0.1"], tmp_path / "tls")
    state = SimpleNamespace(answer=(200, {}))

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code, body = state.answer
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "tls" / "cert.pem", tmp_path / "tls" / "key.pem")
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.port = server.server_address[1]
    yield state
    server.shutdown()
    server.server_close()
    thread.join(5)


def _api_row(monkeypatch, port: int):
    monkeypatch.setattr(cli, "_no_systemd", lambda: False)
    monkeypatch.setattr(status.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="active\n", returncode=0))
    cfg = config._merge(config.DEFAULTS, {"port": port})
    return next(row for row in status.rows(cfg) if row.key == "hub.api")


def _down(reason: str) -> dict:
    return {"error": "ent_db_unavailable", "reason": reason, "message": "no"}


@pytest.mark.parametrize("reason", ["pool_exhausted", "conflict"])
def test_e_a_busy_hub_gives_the_busy_row_that_raises_no_alert(monkeypatch, hub_answers, reason):
    hub_answers.answer = (503, _down(reason))
    row = _api_row(monkeypatch, hub_answers.port)
    assert isinstance(row, status.UnreadRow)
    assert (row.text, row.fix) == ("Enterprise database is busy. Try again.", "try again in a moment")


@pytest.mark.parametrize("code, body, answering", [(503, _down("refused"), False), (503, {"error": "other"}, False),
                                                   (503, ["no"], False), (500, _down("pool_exhausted"), False),
                                                   (200, {}, True)])
def test_e_other_answers_give_todays_rows(monkeypatch, hub_answers, code, body, answering):
    hub_answers.answer = (code, body)
    row = _api_row(monkeypatch, hub_answers.port)
    assert f"Spoolwarden API {'answering' if answering else 'not answering'}" in row.text


def test_e_a_refused_connection_gives_todays_row(monkeypatch, hub_answers):
    import socket

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    assert "not answering" in _api_row(monkeypatch, port).text


def test_e_the_other_caller_gets_the_same_answer(hub_answers):
    hub_answers.answer = (503, _down("pool_exhausted"))
    assert context._api_answers(hub_answers.port) == (False, f"https://127.0.0.1:{hub_answers.port}/api/info")
    assert context._server_api() is None


# ---------------------------------------------------------------- f: a held Hub, what keeps PostgreSQL from being asked

def _held(monkeypatch, error: Exception) -> str:
    _settings(monkeypatch, "local")
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(situation, "_unit_to_start", lambda: UNIT)

    def connect(*_a):
        raise error

    return situation.advice(connect)


def test_f_a_missing_driver_names_the_installer(monkeypatch):
    said = _held(monkeypatch, ModuleNotFoundError("No module named 'psycopg'"))
    assert "run the installer again: the PostgreSQL client is missing" in said, said
    assert "systemctl" not in said, said


def test_f_a_refused_connection_names_the_unit(monkeypatch):
    said = _held(monkeypatch, OSError("connection refused"))
    assert f"make it answer (`sudo systemctl start {UNIT}`)" in said, said


# ---------------------------------------------------------------- g: migrate, "Go on without them?"

@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("terminal, code", [(False, 2), (True, 5)])
def test_g_migrate_ends_as_every_unanswered_question(monkeypatch, capsys, resume, terminal, code):
    def run(*_a, confirm, **_k):
        if not confirm(["S01 a.xml: damaged"]):
            raise FreezeRefused("left_out", "these records would be left out and were not accepted")

    monkeypatch.setattr(conversion_recovery, "start", run)
    monkeypatch.setattr(conversion_recovery, "resume", run)
    monkeypatch.setattr(secrets_store, "check_may_make_key", lambda: None)
    monkeypatch.setattr(enterprise_removal, "settle", lambda: "")
    monkeypatch.setattr(cmd_datastore, "_require_root", lambda: True)
    monkeypatch.setattr(output, "terminal", lambda: terminal)
    monkeypatch.setattr(builtins, "input", lambda prompt="": "n")
    args = argparse.Namespace(resume=resume, abandon=False, resolve=None, keep=None, row=None, yes=False)
    assert cmd_datastore._handle_migrate(args) == code
    said = " ".join(capsys.readouterr().err.split())
    assert "were not accepted" in said and "The Hub is as it was." in said, said
