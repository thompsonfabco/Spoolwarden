"""Words for a remote database server, and what `datastore rebind --archive --disaster` says before it binds."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden import database_ask
from spoolwarden.cli import cmd_datastore, context
from spoolwarden.enterprise import db_cli
from spoolwarden.enterprise.store import conninfo, health, remote_restore
from spoolwarden.enterprise.store.errors import StoreUnavailable


def _database_at(monkeypatch, remote: bool) -> None:
    """database.xml read, naming another machine's server or the Hub's own cluster."""
    monkeypatch.setattr(conninfo, "load_config", lambda *a: SimpleNamespace(mode="remote" if remote else "local"))


@pytest.mark.parametrize("remote", [True, False])
def test_only_the_hubs_own_database_is_said_to_be_restarted(monkeypatch, remote):
    _database_at(monkeypatch, remote)
    for reason in ("55P03", "57014"):
        assert ("restart the database service" in database_ask.say_unread(reason)[1]) is not remote
        assert ("administrator" in database_ask.say_unread(reason)[1]) is remote


@pytest.mark.parametrize("remote", [True, False])
def test_status_says_db_start_for_the_hubs_own_database_only(monkeypatch, capsys, remote):
    def away():
        raise StoreUnavailable("away", reason="no_answer")

    _database_at(monkeypatch, remote)
    monkeypatch.setattr(health, "status_row", away)
    monkeypatch.setattr(health, "db_panel_summary", away)
    db_cli._cmd_db_status(err_line=print)
    assert ("enterprise db start" in capsys.readouterr().out) is not remote


@pytest.mark.parametrize("disaster", [True, False])
def test_a_disaster_rebind_says_the_keys_and_the_token_are_gone(monkeypatch, capsys, disaster):
    def rebind(database, archive, confirm, **_kw):
        confirm(SimpleNamespace(database=database, bound="old", disaster=disaster))
        return 0, [], None

    monkeypatch.setattr(remote_restore, "rebind", rebind)
    monkeypatch.setattr(context, "_confirm", lambda *a, **k: 0)
    args = SimpleNamespace(database="new", archive="a.zip", disaster=disaster, yes=True, password_file=None)
    cmd_datastore._rebind_archive(args)
    assert ("SCIM token" in capsys.readouterr().out) is disaster
