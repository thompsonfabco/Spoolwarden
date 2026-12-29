"""A Hub with a remote database tells the truth: a refused rights check is told as one, the commands get the Hub's keys,
a unit with an older credential is named, and no advice is given that helps only a server on the Hub."""
from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import alerts_cli, cli, cli_credentials, database_ask, hostlayout, status
from spoolwarden.enterprise import db_cli
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.auth.signin import factor_dispatch
from spoolwarden.enterprise.store import conninfo, health, refused
from spoolwarden.enterprise.store.errors import RIGHTS_REASON, RoleCheckError, StoreUnavailable, Unreachable

ROLE = "sw_service_w"                                              # the role the refusal names
WHY = f"role {ROLE} has forbidden privilege(s): BYPASSRLS"         # the refused check's own words
PEOPLE = "the administrator must look at the database's rights"    # all a sign-in page reads
posix = pytest.mark.skipif(__import__("os").name == "nt", reason="the Hub's units are Linux only")    # Linux-only tests


def _rights() -> RoleCheckError:
    return RoleCheckError(WHY, check="role_privileges")


def _wrapped() -> Unreachable:
    """The refusal as a moved store raises it."""
    try:
        raise Unreachable(WHY) from _rights()
    except Unreachable as exc:
        return exc


def _told(text: str) -> None:
    text = " ".join(text.split())    # the terminal wraps its lines
    assert WHY in text and "answers" in text and "unavailable" not in text, text


def _people(text: str) -> None:
    assert PEOPLE in text.replace("&#x27;", "'").replace("&#39;", "'") and ROLE not in text, text


def test_the_database_commands_tell_the_role_and_the_right():
    for exc in (_rights(), _wrapped()):
        _told(db_cli.unavailable_message(exc))


def test_the_command_line_tells_a_refusal_as_one(capsys):
    assert cli._database_unreachable(_wrapped()) == 1
    got = capsys.readouterr()
    _told(got.out + got.err)


@pytest.mark.parametrize("error", ["outage", "rights"])
def test_events_says_what_the_database_did_without_a_traceback(monkeypatch, capsys, error):
    def fail(*_args):
        raise _wrapped() if error == "rights" else StoreUnavailable("no answer")

    monkeypatch.setattr(alerts_cli, "show", fail)
    assert alerts_cli.run_events(SimpleNamespace(kind=None, since=None, follow=False)) == 1
    got = capsys.readouterr()
    assert (WHY if error == "rights" else "database unreachable") in " ".join((got.out + got.err).split())


@pytest.mark.parametrize(("remote", "fix"), [(True, "can be reached from this Hub"), (False, "start PostgreSQL")])
def test_start_postgresql_is_said_only_of_the_hubs_own_server(monkeypatch, capsys, remote, fix):
    monkeypatch.setattr(conninfo, "load_config", lambda: SimpleNamespace(mode="remote" if remote else "local"))
    cli._database_unreachable(StoreUnavailable("no answer"))
    said = capsys.readouterr()
    text = " ".join((said.out + said.err).split())    # the terminal wraps its lines
    assert fix in text and ("start PostgreSQL" in text) is not remote


def test_a_reader_of_unread_rows_is_told_the_refusal():
    with database_ask.once():
        database_ask.missed(_rights())
        why, fix = database_ask.say_unread("role_privileges")
    _told(why)
    assert "NOBYPASSRLS" in fix


def test_the_status_row_of_a_moved_hub_tells_the_refusal(monkeypatch):
    def fail():
        raise _wrapped()

    monkeypatch.setattr(health, "status_row", fail)
    row = next(status.enterprise_db_rows({"modules": {"enterprise": True, "server": True}}))
    _told(row.text)
    assert "NOBYPASSRLS" in row.fix


def test_the_setup_helper_says_that_the_rights_were_refused():
    from spoolwarden.helper import server
    said = server._translate_store_error(_rights())
    assert said.status == 503 and said.extra["reason"] == RIGHTS_REASON and "unavailable" not in said.message


def test_the_sign_in_answers_name_no_role():
    from spoolwarden.api import middleware
    from spoolwarden.setup_page import auth_gate
    from spoolwarden.web import auth, pages
    reply = json.loads(middleware._db_unavailable_response(_rights()).body)
    assert reply["reason"] == RIGHTS_REASON
    _people(json.dumps(reply))
    _people(auth_gate.db_unavailable_body(_rights())["message"])
    _people(auth_gate.db_unavailable_page_text(_rights()))
    _people(auth._db_unavailable_text(True))
    _people(pages.db_unavailable({}, "/", rights=True))


def test_the_web_units_sign_in_and_intake_answers_tell_the_refusal():
    from spoolwarden.web import app, auth
    from spoolwarden.web.intake.state import IntakeStateMixin
    _people(auth._db_page("/", _rights()).body.decode())
    _people(IntakeStateMixin._db_unavailable_json(_rights()).body.decode())
    body = json.dumps({"code": "ent_db_unavailable", "reason": RIGHTS_REASON}).encode()    # the Hub's 503
    error = urllib.error.HTTPError("http://hub", 503, "no", {}, io.BytesIO(body))
    assert app._approval_error_key(error) == "ent_db_rights_banner"


def test_a_sign_in_outcome_carries_that_the_rights_were_refused():
    assert factor_dispatch._store_refusal(_wrapped()).rights_refused
    assert not factor_dispatch._store_refusal(StoreUnavailable("no answer")).rights_refused
    said = SimpleNamespace(status=503, code="ent_db_unavailable", extra={"reason": RIGHTS_REASON},
                           datastore_fields=lambda: None, error="")
    assert helper_client.map_refusal_to_outcome(said).rights_refused


class _Catalogue:
    """A cursor over pg_roles: `flags` of one role, no memberships."""

    def __init__(self, user: str, flags: tuple) -> None:
        self.user, self.flags, self.row = user, flags, None    # the refused role, its pg_roles row, the last answer

    def execute(self, sql: str, params: tuple) -> None:
        if "rolcanlogin" in sql:
            self.row = self.flags if params[0] == self.user else (True, False, False, False, False, False)

    def fetchone(self):
        return self.row

    def fetchall(self):
        return []


@pytest.mark.parametrize(("flags", "check", "words"), [
    ((False, False, False, False, False, False), "login_off", "is not permitted to log in"),
    ((True, False, True, False, False, False), "role_privileges", "has forbidden privilege(s): CREATEROLE")])
def test_a_login_role_the_catalogue_shows_refused_is_named(flags, check, words):
    roles = dict(conninfo.DEFAULT_ROLES)    # the configured names
    found = refused.login_role_refused(_Catalogue(roles["owner"], flags), roles)
    assert found.check == check and str(found) == f"role {roles['owner']} {words}"
    assert refused.login_off(f'FATAL:  role "{roles["owner"]}" is not permitted to log in').check == "login_off"


def _snap(**over):
    from test_enterprise_pg_health import _base_snapshot
    return health._row_from_snapshot(_base_snapshot(**over))


def test_the_lock_limit_note_is_for_the_hubs_own_server_only():
    assert "notes" not in _snap(mode="remote", lock_limit=(64, 16))
    assert _snap(mode="local", lock_limit=(64, 16))["notes"]


def test_a_unit_with_an_older_credential_is_named_in_a_note():
    note = _snap(mode="remote", stale_units=hostlayout.HUB_UNIT)["notes"][0]
    assert note["state"] == "warn" and hostlayout.HUB_UNIT in note["text"] and "features apply" in note["fix"]


def test_a_switch_on_that_did_not_finish_is_told_as_that():
    from spoolwarden import datastore_mode as dm
    fields = dm.refusal_fields(dm.DatastoreRefused("recovery_required", "x", mode=dm.HOME, action=dm.HOME_PG_ACTION))
    row = _snap(connected=False, store_refusal=fields)
    assert "not in use" in row["text"] and "features apply" in row["fix"] and "owner" not in row["text"], row


@posix
def test_a_unit_that_runs_with_an_older_password_is_found(tmp_path, monkeypatch):
    source = tmp_path / "service_w.pass"                  # the file as it is now
    source.write_bytes(b"new")
    held = tmp_path / "run" / hostlayout.HUB_UNIT         # what systemd gave the unit at its start
    held.mkdir(parents=True)
    (held / "db_w.pass").write_bytes(b"old")
    monkeypatch.setattr(cli_credentials, "UNIT_RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(cli_credentials, "unit_text", lambda unit: f"LoadCredential=db_w.pass:{source}\n")
    assert cli_credentials.stale_units() == [hostlayout.HUB_UNIT]
    (held / "db_w.pass").write_bytes(b"new")
    assert cli_credentials.stale_units() == []


@posix
def test_status_is_handed_the_units_root_found_and_no_other_command(monkeypatch):
    seen = []    # the environment handed to each exec
    monkeypatch.setattr(cli_credentials, "unit_text", lambda: "")
    monkeypatch.setattr(cli_credentials, "stale_units", lambda: [hostlayout.HUB_UNIT])
    monkeypatch.setattr(cli_credentials.os, "execvpe", lambda *a: seen.append(a[2]))
    for command in ("status", "events"):
        cli_credentials.main(["daemon", "--", "true", command])
    assert seen[0][cli_credentials.STALE_ENV] == hostlayout.HUB_UNIT and cli_credentials.STALE_ENV not in seen[1]
    monkeypatch.setenv(cli_credentials.STALE_ENV, hostlayout.HUB_UNIT)
    from spoolwarden.enterprise.store.health import probes
    assert probes._stale_units() == hostlayout.HUB_UNIT


def test_the_guide_says_what_the_hub_does():
    guide = (Path(__file__).resolve().parents[2] / "docs" / "enterprise.md").read_text(encoding="utf-8")
    assert "host:port:database:role:password" in guide                     # the form of a .pass file
    assert "Ubuntu's apport does not follow it" in guide                   # a crash report holds the passwords
    assert "After you change a password or renew a client certificate" in guide


@posix
@pytest.mark.parametrize("unit", [hostlayout.INVENTORY_UNIT, hostlayout.MOONRAKER_INVENTORY_UNIT])
def test_an_inventory_unit_with_an_older_password_is_found(tmp_path, monkeypatch, unit):
    source = tmp_path / "inventory_r.pass"                # the file as it is now
    source.write_bytes(b"new")
    held = tmp_path / "run" / unit                        # what systemd gave the unit at its start
    held.mkdir(parents=True)
    (held / "db_r.pass").write_bytes(b"old")
    monkeypatch.setattr(cli_credentials, "UNIT_RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(cli_credentials, "unit_text",
                        lambda name: f"LoadCredential=db_r.pass:{source}\n" if name == unit else "")
    assert cli_credentials.stale_units() == [unit]


def _failures() -> list:
    """The two ways features apply fails at the database: no answer, and a refused rights check."""
    return [(StoreUnavailable("connection refused"), "did not take the change: connection refused.", "features apply"),
            (_wrapped(), WHY, "NOBYPASSRLS")]


@pytest.mark.parametrize(("error", "words", "remedy"), _failures(), ids=["no-answer", "rights"])
def test_a_failed_apply_has_one_fix_line_and_it_is_the_errors_own(capsys, error, words, remedy):
    from spoolwarden.apply import executor
    failed = executor.database_failed(error)
    with pytest.raises(executor.ApplyError) as told:
        executor._fail(executor.Action("enterprise_db", "on"), failed)
    out = capsys.readouterr().out
    assert words in str(told.value) and out.count("fix:") == 1, out
    assert remedy in out and "enterprise db status" not in out + str(told.value), out


@pytest.mark.parametrize(("error", "words", "remedy"), _failures(), ids=["no-answer", "rights"])
def test_the_installer_says_a_database_failure_without_a_traceback(monkeypatch, error, words, remedy):
    from spoolwarden import config
    script = (Path(__file__).resolve().parents[2] / "install" / "install.sh").read_text(encoding="utf-8")
    program = script.split("\"$VENV/bin/python\" -I -c '\nimport os, sys\nfrom spoolwarden import config, modules", 1)[1]
    program = "import os, sys\nfrom spoolwarden import config, modules" + program.split("\n'\n", 1)[0]

    def fail():
        raise error if isinstance(error, OSError) else Unreachable(str(error))

    monkeypatch.setattr(config, "editing", lambda: SimpleNamespace(acquire=lambda: None))
    monkeypatch.setattr(config, "load_raw", fail)
    with pytest.raises(SystemExit) as stopped:
        exec(compile(program, "install.sh", "exec"), {})
    said = str(stopped.value)
    assert words in said and said.count("fix: ") == 1 and remedy in said, said
