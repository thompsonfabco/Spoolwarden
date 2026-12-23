"""`status` answers its rows while the database does not (plan T02; end to end in at02/endpoint_cases.py)."""
import pytest

from spoolwarden import config, getting_started, moved_store, output, pairing, rename_discard, status
from spoolwarden.cli import cmd_core, context


def _away(*_args, **_kwargs):
    raise moved_store.Unreachable("no database")


def test_status_rows_answer_without_the_database(monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    short = {**{k: v for k, v in config.DEFAULTS.items() if k != "server_name"}, "modules": {"server": True}, "inventory_backend": "native"}   # no server_name, as at a start
    monkeypatch.setattr(config, "load", _away)
    monkeypatch.setattr(config, "load_short", lambda own=None: dict(short))
    monkeypatch.setattr(pairing, "devices", _away)
    monkeypatch.setattr(context, "_reads_today", _away)
    monkeypatch.setattr("spoolwarden.cli._reads_today", _away)
    rows = {row.key: row for row in status.rows()}
    assert "hub.datastore-mode" in rows and "hub.display-name" not in rows
    for key in ("devices.paired", "label-reader.reads-today"):
        assert rows[key].state == status.FAIL and "database does not answer" in rows[key].text


def test_renames_are_not_guessed_without_the_database(monkeypatch):
    monkeypatch.setattr(status, "_converted", lambda: True)
    monkeypatch.setattr(moved_store, "read", _away)
    monkeypatch.setattr(rename_discard, "unfinished", lambda: pytest.fail("the plan was read without the database"))
    row, = status.rename_rows()
    assert row.key == "hub.renames" and row.state == status.FAIL and "database does not answer" in row.text


def test_settings_that_read_are_used(monkeypatch):
    monkeypatch.setattr(config, "load", lambda: {"server_name": "Hub"})
    monkeypatch.setattr(config, "load_short", lambda own=None: pytest.fail("the short settings were read"))
    assert status.checks_settings() == ({"server_name": "Hub"}, False)


def test_status_text_has_header_and_rows_without_the_database(monkeypatch, capsys):
    monkeypatch.setattr(config, "load", _away)
    monkeypatch.setattr(config, "load_short", lambda own=None: {"modules": {"server": True}})
    monkeypatch.setattr(status, "rows", lambda cfg, **_kw: iter([status.Row(status.FAIL, "row without database", group="Hub")]))
    monkeypatch.setattr(getting_started, "view", lambda *_a, **_kw: pytest.fail("start steps claimed without the database"))
    monkeypatch.setattr(context, "_is_root", lambda: True)
    assert cmd_core.cmd_status(None) == output.FAILED
    text = capsys.readouterr().out
    assert "Spoolwarden" in text and "row without database" in text
