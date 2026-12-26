"""The Security group of `spoolwarden config`: the rows of the Security table, shown and changed as on the Hub page."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import types

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import cli, config, event_sink, moved_store, security_view, setting_keys, trusted
from spoolwarden.cli import cmd_config, context
from spoolwarden.cli.config_items import _ITEMS
from spoolwarden.cli.config_menu import _ConfigMenu
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.policy import store as policy_store
from spoolwarden.enterprise.store.errors import StoreUnavailable

MODULES = {"server": True, "web": True, "updates": True}  # the features of the test Hub: every Security row applies
PASSPHRASE = "orange-otter-lantern"  # a passphrase that must never be printed or recorded
LABELS = ["Trusted computers", "Home network ranges", "Names for this page", "Allow changes from the public address",
          "Web passphrase", "Alerts to phones while the web app is closed", "How often to check for updates"]  # table order


@pytest.fixture(autouse=True)
def hub(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "bk"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "bk"))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({**NATIVE, "modules": dict(MODULES)})
    helper_client.set_transport(lambda req: {"ok": True, "enabled": trusted.enabled(), "trusted": False})
    yield tmp_path
    helper_client.set_transport(None)


@pytest.fixture
def records(monkeypatch):
    """The audit lines and events written, and the applies started."""
    got = types.SimpleNamespace(audit=[], events=[], applies=[])
    monkeypatch.setattr(context, "_hub_audit", got.audit.append)
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, subject, data, **kw: got.events.append((kind, data)))
    monkeypatch.setattr(context, "_plan_error", lambda cfg, saved=None: None)
    monkeypatch.setattr(context, "_run_apply", lambda pairing=True: got.applies.append(1) or 0)
    return got


def run(monkeypatch, script: str, *command) -> int:
    monkeypatch.setattr(sys, "stdin", io.StringIO(script))
    return cli.main([*(command or ("config",)), "--numbered"])


def said(text: str) -> str:
    return " ".join(text.split())


def view() -> dict:
    return {r["id"]: r.get("value", r["state"]) for r in security_view.rows()}


def enterprise(monkeypatch, policy=None):
    """Enterprise sign-in applies; `policy` answers for the store, else multi-user sign-in is on."""
    monkeypatch.setattr("spoolwarden.enterprise.auth_enabled", lambda *a, **k: True)
    monkeypatch.setattr("spoolwarden.enterprise.policy.get_toggles", policy or (lambda: {"multiuser_login": True}))


class Ui:
    """The least a `_ConfigMenu.save` asks of its screen."""

    def __init__(self):
        self.lines, self.errors = [], []  # what was said, and what was refused

    def say(self, text):
        self.lines.append(text)

    def error(self, text):
        self.errors.append(text)

    def yesno(self, question):
        return True

    def suspended(self):
        return contextlib.nullcontext()


def test_group_8_is_security_and_holds_the_rows_in_the_tables_order(monkeypatch, capsys):
    assert run(monkeypatch, "8\nq\n7\nq\nq\n") == 0
    out = capsys.readouterr().out
    rows = [ln for ln in out.split("Settings > Security")[0].splitlines() if ln[:4].strip().isdigit()]
    assert len(rows) == 12 and rows[7].split("  ")[2].strip() == "Security"
    security, network = out.split("Settings > Security")[1].split("Settings > Network and addresses")
    assert [security.index(x) for x in LABELS] == sorted(security.index(x) for x in LABELS)
    for command in ("sudo spoolwarden setup-code --new", "sudo spoolwarden backup password", "inventory api-clients list"):
        assert command in said(security)
    network = network.split("Number")[0]
    assert "Names for this page" not in network and "Allow changes from" not in network


def test_config_show_gives_the_group_in_words_and_in_json(monkeypatch, capsys):
    assert cli.main(["config", "show"]) == 0
    out = said(capsys.readouterr().out)
    assert all(x in out for x in LABELS) and "Trusted computers on" in out
    assert cli.main(["config", "show", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    groups = {g["group"]: g["items"] for g in doc["groups"]}
    assert [r["label"] for r in groups["Security"]] == LABELS
    values = {r["label"]: r["value"] for r in groups["Security"]}
    assert values["Trusted computers"] is True and values["Alerts to phones while the web app is closed"] is False
    assert values["How often to check for updates"] == "daily" and values["Web passphrase"] == {"set": False}
    assert not {"Names for this page", "Allow changes from the public address"} & {
        r["label"] for r in groups["Network and addresses"]}


def test_each_row_changed_in_the_menu_is_what_is_stored_and_what_the_view_says(monkeypatch, capsys, records,
                                                                              secret_terminal):
    written = []
    monkeypatch.setattr(context, "write_passphrase", written.append)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSPHRASE)
    trusted.add("Office PC", "192.0.2.4")
    script = "8\n1\ny\n2\n192.168.0.0/16\n3\nmyhub.lan\n4\ny\n5\n6\ny\n7\n2\nq\ns\nq\n"
    assert run(monkeypatch, script) == 0
    out = capsys.readouterr()
    cfg = config.load()
    assert trusted.enabled() is False and trusted.listing() == []
    assert cfg["web"]["lan"] == ["192.168.0.0/16"] and cfg["setup"]["hosts"] == ["myhub.lan"]
    assert cfg["web"]["printer_changes"] is True and cfg["web"]["push"] is True and cfg["updates"]["schedule"] == "weekly"
    assert written == [PASSPHRASE] and records.applies == [1]
    now = view()
    assert now["trusted"] is False and now["lan"] == {"count": 1} and now["hosts"] == {"count": 1}
    assert now["public_changes"] is True and now["push"] is True and now["update_schedule"] == "weekly"
    text = said(out.out)
    assert setting_keys.RESTART_PUSH in text and setting_keys.NEXT_CHECK in text
    keys = ["trusted.enabled", "web.lan", "setup.hosts", "web.public_changes", "web_passphrase", "web.push", "updates.schedule"]
    assert records.audit == [f"setting {k} changed" for k in keys]
    assert [(kind, data["names"]) for kind, data in records.events] == [("settings.changed", k) for k in keys]
    assert PASSPHRASE not in out.out + out.err + repr(records.audit) + repr(records.events)
    assert "myhub.lan" not in repr(records.audit) + repr(records.events)


@pytest.mark.parametrize("value, saved", [("192.168.0.0/16", True), ("", False), ("0.0.0.0/0", False), ("not-a-range", False)])
def test_web_lan_is_set_at_the_command_line(value, saved, capsys, records):
    before = config.load()["web"]["lan"]
    assert cli.main(["config", "set", "web.lan", value]) == (0 if saved else 2)
    assert config.load()["web"]["lan"] == ([value] if saved else before)
    assert records.applies == ([1] if saved else []) and len(records.audit) == int(saved)


def test_a_no_to_the_question_changes_nothing(monkeypatch, capsys, records):
    trusted.add("Office PC", "192.0.2.4")
    assert run(monkeypatch, "8\n1\nn\n6\nn\nq\nq\n") == 0
    assert "Turn trusted computers off?" in said(capsys.readouterr().out)
    assert trusted.enabled() and len(trusted.listing()) == 1
    assert not config.load().get("web", {}).get("push") and records.audit == []


def test_a_switch_the_enterprise_policy_decides_cannot_be_turned_on(monkeypatch, capsys, records):
    trusted.set_enabled(False)
    enterprise(monkeypatch)
    assert run(monkeypatch, "8\n1\nq\ns\nq\n") == 0
    assert "Set by Enterprise policy" in capsys.readouterr().out and not trusted.enabled()
    assert cli.main(["config", "show"]) == 0
    assert "Trusted computers Set by Enterprise policy" in said(capsys.readouterr().out)


@pytest.mark.datastore_record
@pytest.mark.parametrize("sign_in", [True, False], ids=["sign-in-on", "sign-in-off"])
def test_roots_command_line_reads_the_policy_of_an_enterprise_database(sign_in, epg_root, tmp_path, monkeypatch, capsys,
                                                                       records):
    monkeypatch.setattr(helper_client, "root_process", lambda: True)
    monkeypatch.setattr(moved_store, "_NAMED", "helper")      # what a process of user root is taken for
    monkeypatch.setattr(policy_store, "_is_root", lambda: True)
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc-ident"))     # the folder that holds the database's login
    config.save({**NATIVE, "modules": {**MODULES, "enterprise": True}})
    with epg_root.connect() as db:     # the filled database's storage list is a stand-in that `config show` refuses
        db.execute("DELETE FROM ops.storage_layout")
    policy = policy_store.load_policy(apply_break_glass=False)
    policy["toggles"]["multiuser_login"] = sign_in
    policy_store.save_policy(policy)
    assert cli.main(["config", "show"]) == 0
    shown = "Set by Enterprise policy" if sign_in else "on"
    assert f"Trusted computers {shown}" in said(capsys.readouterr().out)
    assert run(monkeypatch, "8\n1\nq\ns\nq\n" if sign_in else "8\n1\ny\nq\ns\nq\n") == 0
    assert trusted.enabled() is sign_in      # governed: nothing to change; else the switch is saved as off


def test_a_policy_switched_on_while_the_menu_was_open_refuses_the_change(monkeypatch, records):
    trusted.set_enabled(False)
    session = _ConfigMenu(config.load(), Ui())
    session.staged["trusted"] = True
    enterprise(monkeypatch)
    session.save()
    assert not trusted.enabled() and "Set by Enterprise policy" in session.ui.errors[0] and records.audit == []


def test_with_the_store_away_the_switch_is_not_known_and_not_changed(monkeypatch, capsys, records):
    def away():
        raise StoreUnavailable("the database does not answer")

    enterprise(monkeypatch, away)
    assert run(monkeypatch, "8\n1\nq\nq\n") == 0
    assert "Not known" in capsys.readouterr().out and trusted.enabled()


def test_a_switch_file_this_account_cannot_read_is_not_known(monkeypatch, hub, capsys):
    monkeypatch.setattr(trusted, "_path", lambda: hub / "etc")      # a folder: it is there and cannot be read
    assert cli.main(["config", "show"]) == 0
    assert "Trusted computers Not known" in said(capsys.readouterr().out)


def test_what_the_page_saved_while_the_menu_was_open_stays(records):
    session = _ConfigMenu(config.load(), Ui())
    session.stage(_ITEMS["push"], True)
    config.save({**config.load(), "setup": {"hosts": ["page.lan"]}, "web": {"printer_changes": True}})
    session.save()
    cfg = config.load()
    assert cfg["setup"]["hosts"] == ["page.lan"] and cfg["web"]["printer_changes"] is True and cfg["web"]["push"] is True
    assert records.audit == ["setting web.push changed"]


def test_every_config_set_key_is_listed_once():
    keys = cmd_config._set_keys()
    assert len(keys) == len(set(keys))
    assert {"web.lan", "web.push", "updates.schedule", "setup.hosts", "web.public_changes", "web.printer_changes"} <= set(keys)
    assert None not in keys and "web_passphrase" not in keys
