"""NI-6: the inventory commands of the command line, each against a fresh Hub and a migrated Hub. Builder 1's
interfaces (run_pending, remove_old_data, the report, the fail-closed state) are fakes."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import cli, config, demo, getting_started, inventory_backends, inventory_migration, pairing
from spoolwarden.cli import cmd_inventory
from spoolwarden.setup_console import inventory_state
import ni6_fakes
from ni6_fakes import Inv


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k, d in (("ETC", "etc"), ("STATE", "state"), ("OPT", "opt"), ("BACKUPS", "bk")):
        monkeypatch.setenv(f"FK_{k}", str(tmp_path / d))
        (tmp_path / d).mkdir()
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    monkeypatch.setattr(pairing, "local_ips", lambda: ["192.0.2.10"])
    monkeypatch.setattr(inventory_state, "OLD_DATA_DIR", tmp_path / "no-such-folder")
    return tmp_path


def run(capsys, argv):
    try:
        rc = cli.main(argv)
    except SystemExit as e:
        rc = e.code
    got = capsys.readouterr()
    return rc, got.out, got.err


@pytest.fixture
def inv(monkeypatch):
    fake = Inv()
    monkeypatch.setattr(cmd_inventory, "_client", lambda: fake)
    return fake


class Report:
    """A stand-in for `ImportReport`."""

    printers_pending = (SimpleNamespace(printer_id="v", name="Voron", server=None, reason="elsewhere"),)      # still on another address

    def to_dict(self):
        return {"finished": "2026-12-07T10:00:00", "counts": {"vendors": 2, "filaments": 3, "spools": 9},
                "anomalies": {"null_initial_weight": [4, 5], "used_over_initial": [], "shared_nfc": []},
                "printers_pending": [{"name": "Voron"}], "notes": ["API imports cannot see deleted ids"]}


# ---------- import --pending, klipper-compat --pending ----------

@pytest.mark.parametrize("argv", [["inventory", "import", "--pending", "--yes"], ["klipper-compat", "--pending", "--yes"]])
def test_the_pending_commands_return_the_status_of_the_run(capsys, monkeypatch, argv):
    ran = []
    monkeypatch.setattr(inventory_migration, "run_pending", lambda: ran.append(1) or 7, raising=False)
    assert run(capsys, argv)[0] == 7 and ran == [1]


def test_a_pending_command_asks_first_and_says_what_it_needs(capsys, monkeypatch):
    ran = []
    monkeypatch.setattr(inventory_migration, "run_pending", lambda: ran.append(1) or 0, raising=False)
    rc, out, err = run(capsys, ["inventory", "import", "--pending"])
    assert rc != 0 and ran == [] and "--yes" in err                      # no terminal to ask on
    rc, out, err = run(capsys, ["inventory", "import"])
    assert rc == 2 and "--pending" in err
    rc, out, err = run(capsys, ["klipper-compat"])
    assert rc == 2 and "--pending" in err


def test_a_pending_command_needs_root(capsys, monkeypatch):
    monkeypatch.setenv("FK_NO_SYSTEMD", "0")
    monkeypatch.setattr(cli.context, "_is_root", lambda: False)
    monkeypatch.setattr(cli.context.os, "geteuid", lambda: 1000, raising=False)       # Windows has none: the check is the same everywhere
    monkeypatch.setattr(inventory_migration, "run_pending", lambda: 0, raising=False)
    rc, out, err = run(capsys, ["inventory", "import", "--pending", "--yes"])
    assert rc == 3 and "sudo" in err


# ---------- old-data ----------

def test_old_data_on_a_fresh_hub_says_there_is_none(capsys, monkeypatch):
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: [], raising=False)
    rc, out, _ = run(capsys, ["inventory", "old-data"])
    assert rc == 0 and "No old inventory data" in out


def test_old_data_on_a_migrated_hub_lists_name_date_and_size(capsys, monkeypatch, env):
    folder = env / "old"
    folder.mkdir()
    (folder / "f").write_bytes(b"x" * 3000)
    monkeypatch.setattr(inventory_state, "OLD_DATA_DIR", folder)
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: [SimpleNamespace(
        path=Path("/var/lib/x/inventory.db.aside-2026-12-07"), kind="store", date="2026-12-07", size=2048)], raising=False)
    rc, out, _ = run(capsys, ["inventory", "old-data"])
    assert rc == 0 and "inventory.db.aside-2026-12-07" in out and "2.0 kB" in out and "old  folder" in out and "/var/lib/x" not in out
    assert "old-data remove" in out
    doc = json.loads(run(capsys, ["--json", "inventory", "old-data"])[1])
    assert [d["name"] for d in doc["old_data"]] == ["inventory.db.aside-2026-12-07", "old"]


def test_old_data_remove_needs_the_typed_word_or_yes(capsys, monkeypatch):
    ran = []
    monkeypatch.setattr(inventory_migration, "remove_old_data", lambda: ran.append(1) or 0, raising=False)
    rc, _, err = run(capsys, ["inventory", "old-data", "remove"])
    assert rc != 0 and ran == [] and "--yes" in err
    assert run(capsys, ["inventory", "old-data", "remove", "--yes"])[0] == 0 and ran == [1]


def test_old_data_remove_returns_the_failure_of_the_final_archive(capsys, monkeypatch):
    monkeypatch.setattr(inventory_migration, "remove_old_data", lambda: 1, raising=False)
    assert run(capsys, ["inventory", "old-data", "remove", "--yes"])[0] == 1


# ---------- report ----------

def test_report_of_a_fresh_hub(capsys, monkeypatch):
    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: None, raising=False)
    rc, out, _ = run(capsys, ["inventory", "report"])
    assert rc == 0 and "no import report" in out


def test_report_of_a_migrated_hub(capsys, monkeypatch):
    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: Report(), raising=False)
    rc, out, _ = run(capsys, ["inventory", "report"])
    assert rc == 0 and "2 vendors, 3 filaments, 9 spools" in out and "no starting weight: 2" in out
    assert "Voron" in out and "klipper-compat --follow --yes" in out and "--pending" not in out and "deleted ids" in out


@pytest.mark.parametrize("listener_on, shown", [(True, False), (False, True)])
def test_report_lists_a_listener_off_printer_only_while_the_listener_is_off(capsys, monkeypatch, listener_on, shown):
    """the recorded entry is read as it stands now: a listener that runs again is no longer a reason to warn."""
    from spoolwarden import moonraker_takeover

    class Later(Report):
        printers_pending = (SimpleNamespace(printer_id="k", name="Klippy", server=None, reason="listener_off"),)

        def to_dict(self):      # as the real report's: the list recorded at the cutover
            return {**super().to_dict(), "printers_pending": [{"name": "Klippy", "reason": "listener_off"}]}

    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: Later(), raising=False)
    monkeypatch.setattr(moonraker_takeover, "_listener_is_on", lambda cfg: listener_on)
    out = run(capsys, ["inventory", "report"])[1]
    assert ("Klippy" in out and "klipper-compat --follow --yes" in out) is shown


@pytest.mark.parametrize("registered", [True, False])
def test_follow_refreshes_the_report_so_the_status_row_clears(capsys, monkeypatch, registered):
    """D5-B2: `klipper-compat --follow --yes` rewrites the report's printers list, so status stops failing on a printer it resolved."""
    import dataclasses
    from spoolwarden import moonraker_takeover as takeover

    @dataclasses.dataclass(frozen=True)
    class Stored:       # the report as the file holds it
        printers_pending: tuple

    held = {"report": Stored((SimpleNamespace(printer_id="v", name="Voron", server=None, reason="elsewhere"),))}
    resolved = []       # set once --follow ran: the printer now reports to this Hub
    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: held["report"], raising=False)
    monkeypatch.setattr(inventory_migration, "_write_report", lambda r: held.update(report=r))
    monkeypatch.setattr(inventory_migration, "_printers_pending", lambda cfg: () if resolved else held["report"].printers_pending)
    monkeypatch.setattr(takeover, "follow_now", lambda cfg: resolved.append(1) or (
        SimpleNamespace(policy=SimpleNamespace(clients=["v"]), skipped=[], instructions=[]) if registered else None))
    assert len(inventory_state.printers_pending()) == 1
    assert run(capsys, ["klipper-compat", "--follow", "--yes"])[0] == 0
    assert inventory_state.printers_pending() == []


# ---------- fields, currency, vendor, delete ----------

def test_fields_list_and_set(capsys, inv):
    rc, out, _ = run(capsys, ["inventory", "fields", "list", "spool"])
    assert rc == 0 and "nfc_id  NFC  text  order 0" in out and inv.calls == [("GET", "field/spool")]
    assert run(capsys, ["inventory", "fields", "set", "filament", "dryer", "--name", "Dryer", "--order", "3"])[0] == 1   # a new key needs --type
    assert run(capsys, ["inventory", "fields", "set", "filament", "dryer", "--name", "Dryer", "--order", "3", "--type", "text"])[0] == 0
    assert inv.calls[-1] == ("POST", "field/filament/dryer", {"name": "Dryer", "order": 3, "field_type": "text"})
    assert run(capsys, ["inventory", "fields", "set", "spool", "nfc_id", "--name", "Tag"])[0] == 0                       # an existing key needs none
    assert run(capsys, ["inventory", "fields", "list", "printer"])[0] == 2


def test_fields_set_reports_a_refusal(capsys, inv):
    inv.error = ni6_fakes.refusal("POST", "field/spool/x", 400, {"message": "type change"})
    rc, _, err = run(capsys, ["inventory", "fields", "set", "spool", "x", "--name", "X"])
    assert rc == 1 and "not saved" in err


@pytest.mark.parametrize("argv, cmd, where", [
    (["inventory", "fields", "set", "spool", "x", "--name", "X"], "spoolwarden inventory fields list spool", "field list"),
    (["inventory", "set", "currency", "eur"], None, "Currency"),
    (["inventory", "vendor", "edit", "4", "--name", "Acme 2"], None, "vendor")])
def test_a_save_whose_answer_was_lost_says_the_result_is_unknown_and_how_to_look(capsys, inv, argv, cmd, where):
    inv.error = ni6_fakes.ClientError("no answer", status=None, unsure=True)
    rc, _, err = run(capsys, argv)
    assert rc == 1 and "The result is unknown" in err and "may have been stored" in err and where in err
    assert "not saved" not in err and "not changed" not in err
    assert cmd is None or cmd in err


def test_a_delete_whose_answer_was_lost_says_the_result_is_unknown_and_how_to_look(capsys, inv):
    inv.error = ni6_fakes.ClientError("no answer", status=None, unsure=True)
    rc, _, err = run(capsys, ["inventory", "delete", "vendor", "1", "--yes"])
    assert rc == 1 and "The result is unknown" in err and "may have been stored" in err and "vendor list" in err
    assert "was not deleted" not in err


def test_set_currency(capsys, inv):
    assert run(capsys, ["inventory", "set", "currency", "eur"])[0] == 0
    assert inv.calls == [("POST", "setting/currency", {"value": '"EUR"'})]
    assert run(capsys, ["inventory", "set", "currency", "euros"])[0] == 2


def test_vendor_edit(capsys, inv):
    assert run(capsys, ["inventory", "vendor", "edit", "4", "--name", "Acme 2"])[0] == 0
    assert inv.calls == [("PATCH", "vendor/4", {"name": "Acme 2"})]
    assert run(capsys, ["inventory", "vendor", "edit", "4"])[0] == 2
    inv.error = ni6_fakes.refusal("PATCH", "vendor/9", 404)
    rc, _, err = run(capsys, ["inventory", "vendor", "edit", "9", "--name", "x"])
    assert rc == 1 and "no such vendor" in err


def test_delete_an_unused_record_and_refuse_a_used_one(capsys, inv):
    assert run(capsys, ["inventory", "delete", "filament", "5", "--yes"])[0] == 0 and inv.calls == [("DELETE", "filament/5")]
    inv.used = 2
    rc, _, err = run(capsys, ["inventory", "delete", "vendor", "1", "--yes"])
    assert rc == 1 and "still used" in err
    assert run(capsys, ["inventory", "delete", "vendor", "1"])[0] != 0          # asks first: no terminal


# ---------- demo start, status ----------

def test_demo_start_on_an_empty_hub_and_on_one_with_data(capsys, monkeypatch):
    started = []
    monkeypatch.setattr(demo, "start", lambda *a, **k: started.append(1) or {"demo": True})
    rc, out, _ = run(capsys, ["demo", "start"])
    assert rc == 0 and started == [1] and "demo is on" in out
    assert "demo off" not in out and "Hub console" in out          # no such command: the leave is in the console and the web app

    def refuse(*a, **k):
        raise demo.NotEmpty()
    monkeypatch.setattr(demo, "start", refuse)
    rc, _, err = run(capsys, ["demo", "start"])
    assert rc == 1 and err


def _status(capsys, monkeypatch, *, has_spools, fail=None):
    cfg = config.load()
    cfg["modules"] = {n: True for n in ("server",)}
    config.save(cfg)
    monkeypatch.setattr(getting_started, "_has_spools", lambda c: has_spools)
    monkeypatch.setattr(inventory_backends, "fail_closed", lambda c: fail, raising=False)
    ni6_fakes.answers(monkeypatch)
    from spoolwarden import firstrun
    firstrun.install_first()
    return run(capsys, ["status"])[1]


def test_status_of_a_fresh_hub_prints_the_ways_to_start(capsys, monkeypatch):
    monkeypatch.setattr(demo, "MOUNTABLE", True)
    out = _status(capsys, monkeypatch, has_spools=False)
    assert "Add your first spool: sudo spoolwarden add" in out
    assert "Try with sample data: sudo spoolwarden demo start" in out
    assert not ni6_fakes.names_the_old_backend(out.split("\nHub\n")[0])          # the Getting started block names no old backend and offers no import
    assert "inventory import" not in out


def test_status_offers_no_sample_data_while_the_demo_cannot_start(capsys, monkeypatch):
    monkeypatch.setattr(demo, "MOUNTABLE", False)
    out = _status(capsys, monkeypatch, has_spools=False)
    assert "Add your first spool: sudo spoolwarden add" in out
    assert "demo start" not in out and "sample data" not in out


def test_the_first_run_texts_name_no_old_backend_in_any_language():
    for path in sorted((Path(__file__).resolve().parents[2] / "strings").glob("*.json")):
        texts = json.loads(path.read_text(encoding="utf-8"))
        assert not [k for k in texts if k.startswith("first_run_") and ni6_fakes.names_the_old_backend(texts[k])], path.name


def test_status_of_a_migrated_hub_prints_the_recovery_line(capsys, monkeypatch):
    line = "This Hub has the 0.8 program, but its settings still name the old backend. Go back to 0.7.7 with: get.sh --version 0.7.7"
    out = _status(capsys, monkeypatch, has_spools=True, fail=SimpleNamespace(case=ni6_fakes.CASE_OLD_CONFIG, text="The update did not finish.", fix=line))
    assert "Try with sample data" not in out and "The update did not finish." in out and "Go back to 0.7.7" in out
    out = _status(capsys, monkeypatch, has_spools=True, fail=SimpleNamespace(case="native_off", text="Not running.", fix="sudo spoolwarden modules apply"))
    assert "sudo spoolwarden modules apply" in out


def test_import_from_a_url_or_a_file_calls_the_foreground_import(capsys, monkeypatch):
    from spoolwarden import inventory_migration
    calls = []

    def fake(**kw):
        calls.append(kw)
        return 0
    monkeypatch.setattr(inventory_migration, "run_cli_import", fake, raising=False)
    monkeypatch.setattr(cli.context, "_require_root", lambda: True, raising=False)
    assert run(capsys, ["inventory", "import", "--from-url", "http://old.example:7000", "--trust-cert", "ab" * 32, "--import-anyway", "--yes"])[0] == 0
    assert run(capsys, ["inventory", "import", "--from-file", "/tmp/x.db", "--yes"])[0] == 0
    assert [(c["url"], c["path"], c["trust_cert"], c["import_anyway"], c["yes"]) for c in calls] == [
        ("http://old.example:7000", None, "ab" * 32, True, True), (None, "/tmp/x.db", None, False, True)]
    assert run(capsys, ["inventory", "import"])[0] == 2                      # nothing to import is a usage error


# ---------- the D7 switch in the settings command ----------

def _d7(monkeypatch):
    """NI-2's reading of the key as the interface states it (absent: on; a bool: itself; anything else: off), and a listener
    that records the policy rewrites the save asks for."""
    from spoolwarden import apply, moonraker_takeover
    rewrites = []
    # the real printer_edits reads the key; only the policy action is stubbed, so no real policy file is written
    monkeypatch.setattr(moonraker_takeover, "printer_edits_action", lambda cfg: ("policy", moonraker_takeover.printer_edits(cfg)))
    monkeypatch.setattr(apply, "execute", lambda actions, **k: rewrites.extend(actions))
    return rewrites


@pytest.mark.parametrize("stored,shown", [("absent", "on"), (False, "off"), ("yes", "off"), (True, "on")])
def test_config_shows_the_printer_edit_switch_as_the_policy_reads_it(capsys, monkeypatch, stored, shown):
    _d7(monkeypatch)
    cfg = config.load()
    cfg.pop("inventory_printer_edits", None)
    if stored != "absent":
        cfg["inventory_printer_edits"] = stored
    config.save(cfg)
    rc, out, _ = run(capsys, ["config", "show", "--json"])
    items = [i for g in json.loads(out)["groups"] for i in g["items"] if i["key"] == "inventory_printer_edits"]
    assert rc == 0 and [i["value"] for i in items] == [shown == "on"]


def test_config_set_saves_the_printer_edit_switch_and_rewrites_the_policy_on_a_change(capsys, monkeypatch):
    rewrites = _d7(monkeypatch)
    cfg = config.load()
    cfg.pop("inventory_printer_edits", None)
    config.save(cfg)
    assert run(capsys, ["config", "set", "inventory_printer_edits", "on"])[1].startswith("Unchanged")     # absent is already on
    assert rewrites == []
    assert run(capsys, ["config", "set", "inventory_printer_edits", "off"])[0] == 0
    assert config.load()["inventory_printer_edits"] is False and rewrites == [("policy", False)]
    assert run(capsys, ["config", "set", "inventory_printer_edits", "off"])[1].startswith("Unchanged") and len(rewrites) == 1


class _MenuUi:
    """The menu's screen: keeps what it is told and never asks anything."""
    def __init__(self):
        self.said = []      # every line said or reported as an error

    def say(self, msg):
        self.said.append(msg)

    def error(self, msg):
        self.said.append(msg)

    def yesno(self, q):
        return True

    def suspended(self):
        import contextlib
        return contextlib.nullcontext()


def test_the_menu_save_rewrites_the_listener_policy_like_config_set(monkeypatch):
    """B-S1: the menu's Save of the printer-edit switch reaches the listener, as `config set` and the console do."""
    from spoolwarden.cli import config_menu
    rewrites = _d7(monkeypatch)
    cfg = config.load()
    cfg.pop("inventory_printer_edits", None)
    config.save(cfg)
    menu = config_menu._ConfigMenu(config.load(), _MenuUi())
    menu.staged["printer_edits"] = True                      # absent is already on: the effective value does not change
    menu.save()
    assert rewrites == []
    menu = config_menu._ConfigMenu(config.load(), _MenuUi())
    menu.staged["printer_edits"] = False
    menu.save()
    assert config.load()["inventory_printer_edits"] is False and rewrites == [("policy", False)]


def test_the_menu_save_says_when_the_listener_did_not_take_the_switch(monkeypatch):
    from spoolwarden import apply
    from spoolwarden.cli import config_menu
    _d7(monkeypatch)

    def broken(actions, **k):
        raise RuntimeError("no policy file")
    monkeypatch.setattr(apply, "execute", broken)
    ui = _MenuUi()
    menu = config_menu._ConfigMenu(config.load(), ui)
    menu.staged["printer_edits"] = False
    menu.save()
    assert any("listener's policy was not rewritten" in m for m in ui.said) and menu.rc != 0


# ---------- no inventory address on a native Hub ----------

def test_a_native_hub_has_no_spoolman_address_row_and_the_key_is_refused(capsys, monkeypatch):
    from spoolwarden.cli import cmd_config
    from spoolwarden.inventory_backends import NATIVE_URL
    cfg = config.load()
    cfg["inventory_backend"], cfg["spoolman_url"] = "native", NATIVE_URL
    config.save(cfg)
    assert "spoolman" not in [it.id for _t, items in cmd_config._menu_items(config.load()) for it in items]      # the General screen has no such row
    rc, out, _ = run(capsys, ["config", "show"])
    assert rc == 0 and "Spoolman address" not in out
    rc, _, err = run(capsys, ["config", "set", "spoolman_url", "http://other.example:7912"])
    assert rc == 2 and "built into the Hub" in err and config.load()["spoolman_url"] == NATIVE_URL      # refused, nothing saved


def test_x0277_a_refused_delete_leaves_the_fake_answering():
    """X0277: the fake's refused delete raised once and then stayed broken for every later call."""
    inv = Inv()
    inv.used = 2
    with pytest.raises(Exception):
        inv.delete("vendor/1")
    assert inv.get("vendor") == [{"id": 1, "name": "Acme", "comment": ""}]


def _readers(monkeypatch):
    """A Hub whose listener holds a tag reader; the policy rewrites the save asks for are recorded."""
    from spoolwarden import apply, moonraker_takeover
    rewrites = []
    monkeypatch.setattr(moonraker_takeover, "printer_edits_action", lambda cfg: ("policy", moonraker_takeover.reader_only(cfg)))
    monkeypatch.setattr(moonraker_takeover, "reader_switch_differs", lambda cfg: False)
    monkeypatch.setattr(apply, "execute", lambda actions, **k: rewrites.extend(actions))
    cfg = config.load()
    cfg.update(inventory_backend="native", native_moonraker={"bind": "0.0.0.0", "clients": ["192.168.50.18"],
                                                             "nfc_readers": ["192.168.50.18"]})
    cfg.pop("inventory_reader_only", None)
    config.save(cfg)
    return rewrites


def _rows(capsys):
    out = run(capsys, ["config", "show", "--json"])[1]
    return [i["value"] for g in json.loads(out)["groups"] for i in g["items"] if i["key"] == "inventory_reader_only"]


def test_the_reader_switch_is_listed_only_with_a_reader(capsys, monkeypatch):
    _d7(monkeypatch)
    assert _rows(capsys) == []
    _readers(monkeypatch)
    assert _rows(capsys) == [True]


def test_config_set_and_the_menu_take_the_reader_switch_to_the_policy(capsys, monkeypatch):
    from spoolwarden import moonraker_takeover
    from spoolwarden.cli import config_menu
    rewrites = _readers(monkeypatch)
    assert run(capsys, ["config", "set", "inventory_reader_only", "off"])[0] == 0
    assert config.load()["inventory_reader_only"] is False and rewrites == [("policy", False)]
    monkeypatch.setattr(moonraker_takeover, "reader_switch_differs", lambda cfg: True)      # that rewrite did not happen
    assert run(capsys, ["config", "set", "inventory_reader_only", "off"])[1].startswith("Unchanged")
    assert rewrites == [("policy", False)] * 2
    menu = config_menu._ConfigMenu(config.load(), _MenuUi())
    menu.staged["reader_only"] = True
    menu.save()
    assert config.load()["inventory_reader_only"] is True and rewrites[-1] == ("policy", True)
