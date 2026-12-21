"""D457 on the four interfaces: the inventory changes the Hub kept before a restore and never sent to the restored
inventory are counted in the status (`spoolwarden status`, the setup console's Checks, and `GET /api/hub`, which the
phone web app and the Android app read), with a way to mark them as seen (the Checks button and
`spoolwarden inventory not-sent seen`). A database that does not answer is never a count of 0 and never breaks the
status. HOME and LEGACY_SPLIT show nothing, as before."""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_setup_page import Helper, client, env, make, post  # noqa: F401

from spoolwarden import datastore_mode, hub_ready, hub_view, moved_store, output, status
from spoolwarden.cli import cmd_inventory, context, help_text
from spoolwarden.enterprise import rbac
from spoolwarden.inventory import outbox

SERVER = Path(status.__file__).parent       # the spoolwarden package
STRINGS = SERVER.parent.parent / "strings"  # the en, de and ru catalogues
KEYS = ("check_not_sent", "check_not_sent_fix", "check_not_sent_unknown", "check_not_sent_unknown_fix",
        "check_not_sent_seen", "check_not_sent_marked", "check_not_sent_none")    # the catalogue keys D457 added


class Outbox:
    """A stand-in for the outbox's two calls: a count, or the error the database gives, and the marks made."""

    def __init__(self, count=0, error=None):
        self.count = count      # the unseen requests the database holds
        self.error = error      # raised by every call when set (the database is away)
        self.marked = 0         # how many times mark_seen ran

    def not_sent_count(self):
        if self.error is not None:
            raise self.error
        return self.count

    def mark_seen(self):
        if self.error is not None:
            raise self.error
        self.marked += 1
        self.count = 0


@pytest.fixture
def box(monkeypatch):
    fake = Outbox()
    monkeypatch.setattr(outbox, "not_sent_count", fake.not_sent_count)
    monkeypatch.setattr(outbox, "mark_seen", fake.mark_seen)
    return fake


def _away():
    return moved_store.Unreachable("the database does not answer", reason="unreachable")


# ---------- the status row ----------

def test_no_row_when_nothing_waits(box):
    assert list(status.not_sent_rows()) == []


def test_a_count_is_a_row_that_needs_a_look_with_the_seen_action(box):
    box.count = 3
    rows = list(status.not_sent_rows())
    assert len(rows) == 1
    row = rows[0]
    assert row.state == status.FAIL and row.group == "Hub" and row.key == status.NOT_SENT_KEY
    assert row.action == status.NOT_SENT_ACTION == "inventory_not_sent_seen"
    assert row.text.startswith("3 ") and "restore" in row.text
    assert "inventory not-sent seen" in row.fix and "{command}" not in row.fix


def test_an_unreachable_database_is_a_row_never_a_silent_zero(box):
    box.error = _away()
    rows = list(status.not_sent_rows())
    assert [(r.state, r.key) for r in rows] == [(status.FAIL, status.NOT_SENT_KEY)]
    assert "could not count" in rows[0].text and "unreachable" in rows[0].text
    assert rows[0].action == ""      # nothing to mark while the count is unknown


def test_any_other_database_error_does_not_break_the_status(box):
    box.error = RuntimeError("boom")
    rows = list(status.not_sent_rows())
    assert len(rows) == 1 and rows[0].state == status.FAIL and "RuntimeError" in rows[0].text


def test_a_mode_refusal_is_the_usual_refusal_row(box):
    box.error = datastore_mode.DatastoreRefused("recovery_required")
    rows = list(status.not_sent_rows())
    assert len(rows) == 1 and isinstance(rows[0], status.RefusalRow) and rows[0].key == status.NOT_SENT_KEY


@pytest.mark.parametrize("mode", [datastore_mode.HOME, datastore_mode.LEGACY_SPLIT])
def test_home_and_legacy_split_show_nothing_and_never_open_the_database(monkeypatch, mode):
    monkeypatch.setattr(datastore_mode, "read_mode", lambda *a, **k: datastore_mode.ModeState(mode))

    def opened(*a, **k):
        raise AssertionError("the database was opened")
    monkeypatch.setattr(moved_store, "read", opened)
    monkeypatch.setattr(moved_store, "write", opened)
    assert outbox.not_sent_count() == 0
    assert list(status.not_sent_rows()) == []


def test_the_row_comes_after_the_restore_readiness_rows():
    """`hub_ready` stops at the first row that is not a core row: the new row never holds a restored Hub back."""
    assert not hub_ready._core(status.NOT_SENT_KEY)
    src = (SERVER / "status.py").read_text(encoding="utf-8")
    body = src[src.index("def inventory_rows("):src.index("def not_sent_rows(")]
    assert body.index("yield from not_sent_rows()") > body.index("hub.inventory-unfinished")


# ---------- the apps' data: GET /api/hub (phone web app, Android) ----------

def test_the_hub_answer_carries_the_count_and_the_way_to_mark_it(box, monkeypatch):
    box.count = 2
    monkeypatch.setattr(status, "collect", lambda cfg, client_factory=None: list(status.not_sent_rows()))
    checks = hub_view.checks({})
    assert len(checks) == 1
    assert checks[0]["state"] == "look" and checks[0]["text"].startswith("2 ")
    assert "inventory not-sent seen" in checks[0]["fix"] and "Checks" in checks[0]["fix"]


def test_the_hub_answer_says_when_the_count_is_unknown(box, monkeypatch):
    box.error = _away()
    monkeypatch.setattr(status, "collect", lambda cfg, client_factory=None: list(status.not_sent_rows()))
    checks = hub_view.checks({})
    assert [c["state"] for c in checks] == ["look"] and "could not count" in checks[0]["text"]


# ---------- the setup console: the Checks button ----------

@pytest.fixture
def app(env):  # noqa: F811
    return make(env, Helper())


def test_the_button_marks_them_seen(app, box):
    box.count = 4
    r = post(client(app), "inventory/not-sent/seen")
    assert r.status_code == 200 and r.json() == {"marked": 4}
    assert box.marked == 1 and box.count == 0


def test_nothing_to_mark_marks_nothing(app, box):
    r = post(client(app), "inventory/not-sent/seen")
    assert r.status_code == 200 and r.json() == {"marked": 0} and box.marked == 0


def test_the_button_needs_the_code(app, box):
    box.count = 1
    assert post(client(app), "inventory/not-sent/seen", code=None).status_code == 403
    assert box.marked == 0


def test_an_unreachable_database_is_a_503_not_a_success(app, box):
    box.error = _away()
    r = post(client(app), "inventory/not-sent/seen")
    assert r.status_code == 503 and box.marked == 0


def test_the_route_uses_the_settings_permission_of_its_neighbours():
    assert rbac.route_permission("POST", "/setup/api/inventory/not-sent/seen") == ("system.settings", rbac.RW)
    assert rbac.route_permission("POST", "/setup/api/inventory/currency") == ("system.settings", rbac.RW)


def test_the_checks_page_has_the_button():
    src = (SERVER / "setup_static" / "setup_overview.js").read_text(encoding="utf-8")
    assert 'r.action === "inventory_not_sent_seen"' in src
    assert '"inventory/not-sent/seen"' in src and 'SW.t("check_not_sent_seen")' in src and 'SW.t("check_not_sent_marked")' in src


# ---------- the command line ----------

@pytest.fixture
def audit(monkeypatch):
    said = []
    monkeypatch.setattr(context, "_hub_audit", said.append)
    return said


def test_cli_shows_the_count(box, audit, capsys):
    box.count = 5
    assert cmd_inventory.cmd_not_sent(False) == 0
    out = capsys.readouterr().out
    assert "5 " in out and "inventory not-sent seen" in out
    assert box.marked == 0 and audit == []


def test_cli_marks_them_seen(box, audit, capsys):
    box.count = 2
    assert cmd_inventory.cmd_not_sent(True) == 0
    assert box.marked == 1 and len(audit) == 1 and "2 " in audit[0]
    assert "Marked as seen" in capsys.readouterr().out


def test_cli_with_nothing_waiting(box, audit, capsys):
    assert cmd_inventory.cmd_not_sent(True) == 0
    assert box.marked == 0 and audit == []
    assert "No inventory change" in capsys.readouterr().out


@pytest.mark.parametrize("seen", [False, True])
def test_cli_fails_when_the_database_is_away(box, audit, capsys, seen):
    box.error = _away()
    assert cmd_inventory.cmd_not_sent(seen) == output.FAILED
    got = capsys.readouterr()
    assert "could not count" in got.err and "No inventory change" not in got.out
    assert box.marked == 0 and audit == []


def test_cli_commands_are_registered_and_in_the_help_table():
    paths = {c.path for c in cmd_inventory.COMMANDS}
    assert ("inventory", "not-sent") in paths and ("inventory", "not-sent", "seen") in paths
    table = " ".join(row[0] for row in help_text._COMMAND_TABLE)
    assert "`inventory not-sent`" in table and "`inventory not-sent seen`" in table


# ---------- the texts ----------

@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_every_text_is_in_every_language_with_the_same_placeholders(lang):
    english = json.loads((STRINGS / "en.json").read_text(encoding="utf-8"))
    catalogue = json.loads((STRINGS / f"{lang}.json").read_text(encoding="utf-8"))
    for key in KEYS:
        assert isinstance(catalogue.get(key), str) and catalogue[key].strip(), (lang, key)
        assert set(re.findall(r"\{(\w+)\}", catalogue[key])) == set(re.findall(r"\{(\w+)\}", english[key])), (lang, key)
    assert "inventory not-sent seen" in catalogue["check_not_sent_fix"]       # the command is never translated


def test_the_fallbacks_in_the_code_are_the_english_texts():
    english = json.loads((STRINGS / "en.json").read_text(encoding="utf-8"))
    src = (SERVER / "status.py").read_text(encoding="utf-8") + (SERVER / "cli" / "cmd_inventory.py").read_text(encoding="utf-8")
    for key, fallback in re.findall(r'catalogue_text\("(check_not_sent\w*)", "([^"]*)"', src):
        assert english[key] == fallback, key


def test_no_hidden_state_in_the_row_dict(box):
    box.count = 1
    (row,) = status.row_dicts(status.not_sent_rows())
    assert set(row) == {"state", "text", "fix", "action", "group", "key"}
    assert SimpleNamespace(**row).action == "inventory_not_sent_seen"
