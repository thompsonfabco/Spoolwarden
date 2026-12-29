"""NI-6: the inventory screens of the setup console, the status rows and the first run, each against a fresh Hub and a
migrated Hub. Builder 1's interfaces (import report, set-aside stores, listener state, fail-closed state) are fakes."""
from __future__ import annotations

import json
import os
import socket
import stat
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_setup_page import CODE, H, client, env, make, post  # noqa: F401

from spoolwarden import config, demo, getting_started, helper as setup_helper, status
from spoolwarden.setup_console import inventory_state, inventory_tab
import ni6_fakes
from ni6_fakes import Inv

STATIC = Path(inventory_tab.__file__).parent.parent / "setup_static"      # the console scripts


class Report:
    """A stand-in for `ImportReport`."""

    def __init__(self):
        self.printers_pending = (SimpleNamespace(printer_id="p1", name="Voron", server="http://old.example:7000", reason="elsewhere"),)

    def to_dict(self):
        return {"kind": "managed", "finished": "2026-12-07T10:00:00", "counts": {"vendors": 2, "filaments": 3, "spools": 9},
                "anomalies": {"null_initial_weight": [4], "used_over_initial": [], "shared_nfc": []},
                "identity": {"url": "http://192.0.2.77:7000"}, "notes": ["kept"]}


class Rec:
    """A root helper that records the requests the console sends and accepts them all."""

    def __init__(self):
        self.reqs = []
        self.pinned_at_upload = None    # root's pinned copy as the helper left it, which the console must not touch
        self.modes = None               # the modes of the staging folder and file when the helper was asked to read it
        self.at_upload = None           # the name of the uploaded file when the helper was asked to read it

    def __call__(self, req):
        self.reqs.append(req)
        if req.get("op") == "inventory_file_upload":
            if inventory_tab.upload_path().exists():
                self.modes = {"file": stat.S_IMODE(inventory_tab.upload_path().stat().st_mode), "folder": stat.S_IMODE(inventory_tab.upload_path().parent.stat().st_mode)}
            self.at_upload = inventory_tab.upload_path().name if inventory_tab.upload_path().exists() else None
            self.pinned_at_upload = (config.paths().backups / "inventory-file.db").read_bytes() if (config.paths().backups / "inventory-file.db").exists() else None
        if req.get("op") == "inventory_source_probe":
            return {"ok": True, "url": req["url"], "extra": 1}      # the helper has no network: it checks the code and the address
        return {"ok": True, "size": 5, "sha256": "ab" * 32}

    def open_file(self, req):
        return self(req), None


@pytest.fixture
def inv(monkeypatch):
    fake = Inv()
    monkeypatch.setattr(inventory_tab, "_client", lambda: fake)
    return fake


@pytest.fixture
def rec():
    return Rec()


@pytest.fixture
def app(env, rec):  # noqa: F811
    return make(env, rec)


def migrated(monkeypatch, tmp_path, *, fail=None, listener=None):
    """The fakes of a Hub that was migrated: a report, set-aside stores, the old data folder, a listener."""
    from spoolwarden import inventory_backends, inventory_migration, moonraker_takeover
    old = tmp_path / "old"
    old.mkdir()
    (old / "data.db").write_bytes(b"x" * 100)
    monkeypatch.setattr(inventory_state, "OLD_DATA_DIR", old)
    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: Report(), raising=False)
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: [SimpleNamespace(
        path=Path("/var/lib/x/inventory.db.aside-2026-12-07"), kind="store", date="2026-12-07", size=2048)], raising=False)
    monkeypatch.setattr(inventory_migration, "failed_usage", lambda since=None: [
        SimpleNamespace(job="j1", printer="Voron", grams=12.5, at="2026-12-07T09:00:00")], raising=False)
    monkeypatch.setattr(inventory_backends, "fail_closed", lambda cfg: fail, raising=False)
    monkeypatch.setattr(moonraker_takeover, "state", lambda cfg: listener, raising=False)


def fresh(monkeypatch, tmp_path):
    """The fakes of a fresh Hub: nothing imported, nothing aside, no listener."""
    from spoolwarden import inventory_backends, inventory_migration, moonraker_takeover
    monkeypatch.setattr(inventory_state, "OLD_DATA_DIR", tmp_path / "no-such-folder")
    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: None, raising=False)
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: [], raising=False)
    monkeypatch.setattr(inventory_migration, "failed_usage", lambda since=None: [], raising=False)
    monkeypatch.setattr(inventory_backends, "fail_closed", lambda cfg: None, raising=False)
    monkeypatch.setattr(moonraker_takeover, "state", lambda cfg: None, raising=False)


FAIL_CLOSED = SimpleNamespace(   # the "native not running" case of fail_closed
    case="native_off", text="The built-in inventory is not running.", fix="sudo spoolwarden modules apply")
ON = SimpleNamespace(on=True, armed=True, port_holder="listener", port_reason="", printer_edits=False, clients=("192.0.2.40", "192.0.2.41"), api_clients=0)   # an armed listener for two printers


# ---------- F30 and the first run ----------

def test_the_spool_check_does_not_double_the_api_prefix(monkeypatch):
    """F30: `_has_spools` asked the prefix twice: the client adds `/api/v1` itself."""
    seen = []

    class Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"[]"
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: seen.append(req.full_url) or Answer())
    monkeypatch.setattr(demo, "is_on", lambda: False)
    from spoolwarden.inventory_backends import NATIVE_URL
    cfg = {**config.load(), "inventory_backend": "native", "spoolman_url": NATIVE_URL}
    assert getting_started._has_spools(cfg) is False
    assert seen == [NATIVE_URL + "/api/v1/spool?limit=1"]


def test_a_fresh_hub_offers_the_two_ways_to_start(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: False)
    monkeypatch.setattr(demo, "MOUNTABLE", True)
    first = getting_started.view()["first_run"]
    assert [o["id"] for o in first["options"]] == ["add", "sample"]
    assert [o["line"] for o in first["options"]] == ["Add your first spool", "Try with sample data"]
    assert next(o for o in first["options"] if o["id"] == "sample")["command"] == "sudo {command} demo start"


def test_the_sample_data_is_not_offered_while_the_demo_cannot_start(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: False)
    monkeypatch.setattr(demo, "MOUNTABLE", False)
    assert [o["id"] for o in getting_started.view()["first_run"]["options"]] == ["add"]


def test_a_migrated_hub_has_no_first_run(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: True)
    assert getting_started.view()["first_run"] is None
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: None)       # cannot be asked: no guess
    assert getting_started.view()["first_run"] is None


def test_the_start_card_script_draws_the_first_run():
    js = (STATIC / "setup_start.js").read_text(encoding="utf-8")
    assert "function firstRunRow(" in js and "first-run-import" not in js and "first-run-sample" in js


def test_the_web_app_first_run_card_offers_no_import():
    js = (STATIC.parent / "web" / "static" / "app-inventory.js").read_text(encoding="utf-8")
    card = js[js.index("export function firstRun("):js.index("const sizeText")]
    assert '"import"' not in card and "Spoolman" not in card


# ---------- GET inventory/state ----------

def test_state_of_a_fresh_hub(app, monkeypatch, tmp_path):
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: False)
    s = client(app).get("/setup/api/inventory/state").json()
    assert s["empty"] is True and s["report"] is None and s["printers_pending"] == [] and s["old_data"] == []
    assert s["fail_closed"] is None and s["listener"] is None
    assert s["console"]["screens"]["import"] == "#inventory/import" and s["console"]["screens"]["restore"] == "#backup/restore"
    assert {x["kind"] for x in s["sources"]} == {"url", "file"}


def test_state_of_a_migrated_hub_shows_report_old_data_and_hides_addresses(app, monkeypatch, tmp_path):
    migrated(monkeypatch, tmp_path, fail=FAIL_CLOSED, listener=ON)
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: True)
    r = client(app).get("/setup/api/inventory/state")
    s = r.json()
    assert s["empty"] is False and s["report"]["counts"]["spools"] == 9
    assert [p["name"] for p in s["printers_pending"]] == ["Voron"]
    assert {(o["name"], o["kind"]) for o in s["old_data"]} == {("inventory.db.aside-2026-12-07", "store"), ("old", "folder")}
    assert s["fail_closed"] == {"case": "native_off", "text": FAIL_CLOSED.text, "fix": FAIL_CLOSED.fix, "action": "apply"}
    assert s["listener"]["on"] and len(s["listener"]["clients"]) == 2
    assert "192.0.2.77" not in r.text and "/var/lib/x" not in r.text          # no address, no path


def test_a_part_that_cannot_be_read_is_empty_not_an_error(app, monkeypatch, tmp_path):
    from spoolwarden import inventory_migration
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(inventory_migration, "read_report", lambda path=None: (_ for _ in ()).throw(ValueError("malformed")), raising=False)
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: 1 / 0, raising=False)
    r = client(app).get("/setup/api/inventory/state")
    assert r.status_code == 200 and r.json()["report"] is None and r.json()["old_data"] == []


# ---------- jobs: import, old data, Klipper ----------

def _jobs(monkeypatch):
    for name in ("inventory_import_url", "inventory_import_file", "inventory_old_data_remove", "klipper_compat"):
        monkeypatch.setitem(setup_helper.JOBS, name, ("inventory", "import", "--pending", "--yes"))


def test_import_from_an_address_passes_the_answers_to_the_helper(app, rec, monkeypatch):
    _jobs(monkeypatch)
    r = post(client(app), "job", {"name": "inventory_import_url", "url": "http://sm.example:7000", "confirm": "import",
                                  "trust_cert": "ab" * 32, "import_anyway": True, "extra": "dropped"})
    assert r.status_code == 200, r.text
    req = rec.reqs[-1]
    assert req["name"] == "inventory_import_url" and req["url"] == "http://sm.example:7000" and req["confirm"] == "import"
    assert req["trust_cert"] == "ab" * 32 and req["import_anyway"] is True and "extra" not in req


def test_import_from_a_file_old_data_and_klipper_jobs(app, rec, monkeypatch):
    _jobs(monkeypatch)
    c = client(app)
    assert post(c, "job", {"name": "inventory_import_file", "confirm": "import"}).status_code == 200
    assert post(c, "job", {"name": "inventory_old_data_remove", "confirm": "remove"}).status_code == 200
    assert post(c, "job", {"name": "klipper_compat", "action": "enable", "printers": ["p1"], "write_printer_config": True}).status_code == 200
    names = [(q["name"], q.get("confirm"), q.get("action")) for q in rec.reqs if q["op"] == "job"]
    assert names == [("inventory_import_file", "import", None), ("inventory_old_data_remove", "remove", None), ("klipper_compat", None, "enable")]
    assert rec.reqs[-1]["printers"] == ["p1"] and rec.reqs[-1]["write_printer_config"] is True


def test_a_job_sends_the_code_on_to_the_helper_which_checks_it(app, rec, monkeypatch):
    _jobs(monkeypatch)
    post(client(app), "job", {"name": "inventory_old_data_remove", "confirm": "remove"})
    assert rec.reqs[-1]["code"] == CODE


def test_the_upload_is_written_pinned_and_removed(app, rec, env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))     # root's folder, where the helper pins the file
    c = client(app)
    pinned = config.paths().backups / "inventory-file.db"       # NI-5's inventory_file_path(): root's file
    pinned.parent.mkdir(parents=True, exist_ok=True)
    pinned.write_bytes(b"root's copy")
    r = c.post("/setup/api/inventory/upload", content=b"abc", headers={**H, "X-Setup-Code": CODE})
    assert r.status_code == 200, r.text
    assert [q["op"] for q in rec.reqs][-1:] == ["inventory_file_upload"] and r.json()["sha256"] == "ab" * 32
    assert not inventory_tab.upload_path().exists()                 # our own copy is gone
    assert rec.at_upload == "import.bin"                            # the name NI-5's helper reads (ops_system._inventory_file_upload)
    assert pinned.read_bytes() == b"root's copy" and rec.pinned_at_upload == b"root's copy"   # the console never wrote or removed the pinned file


def test_the_source_probe_goes_through_the_helper_and_returns_the_fingerprint(app, rec, monkeypatch):
    from spoolwarden import inventory_migration as mig
    seen = []
    monkeypatch.setattr(mig, "probe_source", lambda url, **kw: seen.append(url) or mig.SourceProbe(
        url, True, "cd" * 32, False, "CN=old", "2030-01-01", "0.27.0"))     # this server reads the certificate
    r = post(client(app), "inventory/probe", {"url": " https://old.example:7000 "})
    assert r.status_code == 200, r.text
    assert r.json()["cert_sha256"] == "cd" * 32 and r.json()["trusted"] is False and "extra" not in r.json()
    assert seen == ["https://old.example:7000"]
    sent = rec.reqs[-1]
    assert (sent["op"], sent["code"], sent["url"]) == ("inventory_source_probe", CODE, "https://old.example:7000")
    assert post(client(app), "inventory/probe", {"url": ""}).status_code == 400
    assert not [q for q in rec.reqs if q["op"] == "job"]            # a probe starts nothing


def test_an_address_outside_the_reachable_networks_gets_the_command_to_run_instead(app, rec, monkeypatch):
    from spoolwarden import inventory_migration as mig

    def refused(url, **kw):
        raise mig.OutsideNetwork("outside")

    monkeypatch.setattr(mig, "probe_source", refused)
    r = post(client(app), "inventory/probe", {"url": "https://100.64.0.9:7912/it's"})
    assert r.status_code == 409 and r.json()["code"] == "outside_network" and r.json()["field"] == "url"
    assert "only addresses on this network" in r.json()["error"]
    assert "sudo spoolwarden inventory import --from-url 'https://100.64.0.9:7912/it'\"'\"'s' --yes" in r.json()["error"]
    js = (STATIC / "setup_inventory_screens.js").read_text(encoding="utf-8")
    assert 'code === "outside_network"' in js and "inv_import_outside" in js     # the screen shows its own words and the line


def test_a_public_address_over_plain_http_is_told_to_use_tls_instead_of_a_command_that_refuses(app, rec, monkeypatch):
    """the command refuses plain http for a public address, so the page does not give it; a VPN overlay address is given it."""
    from spoolwarden import inventory_migration as mig

    def refused(url, **kw):
        raise mig.OutsideNetwork("outside")

    monkeypatch.setattr(mig, "probe_source", refused)
    r = post(client(app), "inventory/probe", {"url": "http://8.8.8.8:7000"})
    assert r.status_code == 409 and r.json()["code"] == "outside_network_tls" and "https" in r.json()["error"]
    assert "--from-url http://8.8.8.8" not in r.json()["error"]
    r = post(client(app), "inventory/probe", {"url": "http://100.64.0.9:7000"})
    assert r.status_code == 409 and r.json()["code"] == "outside_network"
    assert "--from-url http://100.64.0.9:7000 --yes" in r.json()["error"]


@pytest.mark.parametrize("url, code, line", [
    ("http://8.8.8.8:7000", "outside_network_tls", False),         # public, plain http: use TLS
    ("https://8.8.8.8:7000", "outside_network", True),            # public, https: the command line
    ("http://169.254.1.2:7000", "outside_network", True),         # IPv4 link-local: not in the unit's list
    ("http://100.64.0.9:7000", "outside_network", True),          # VPN overlay: the command only
])
def test_an_address_the_filter_would_time_out_on_is_classified_before_it_is_probed(app, rec, monkeypatch, url, code, line):
    """with the kernel filter the connect times out (no PermissionError), so the page decides by the address itself."""
    import socket

    def timeout(*a, **kw):
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", timeout)
    r = post(client(app), "inventory/probe", {"url": url})
    assert r.status_code == 409 and r.json()["code"] == code and r.json()["field"] == "url"
    assert (f"--from-url {url} --yes" in r.json()["error"]) is line


def test_an_address_on_the_reachable_networks_is_still_probed(app, rec, monkeypatch):
    import socket

    def timeout(*a, **kw):
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", timeout)
    r = post(client(app), "inventory/probe", {"url": "http://192.168.1.50:7000"})
    assert r.status_code == 502 and "could not be reached" in r.json()["error"]


# ---------- Klipper switch ----------

def test_the_klipper_screen_lists_the_printers_and_the_ones_off_the_hub(app, monkeypatch, tmp_path):
    from spoolwarden import moonraker_takeover
    from spoolwarden.bridge import registry
    migrated(monkeypatch, tmp_path, listener=ON)
    monkeypatch.setattr(registry, "load", lambda: {"p1": SimpleNamespace(name="Voron", configured=True, family="klipper"),
                                                   "b1": SimpleNamespace(name="Bambu", configured=True, family="bambu")})
    monkeypatch.setattr(moonraker_takeover, "printers_off_hub", lambda cfg, timeout=4: [
        SimpleNamespace(printer_id="p1", name="Voron", server="http://old.example:7000", reason="elsewhere")], raising=False)
    k = client(app).get("/setup/api/inventory/klipper").json()
    assert [p["name"] for p in k["printers"]] == ["Voron"] and k["off_hub"][0]["reason"] == "elsewhere" and k["listener"]["on"]


def test_the_printer_edit_switch_goes_through_the_helper(app, rec):
    r = post(client(app), "inventory/printer-edits", {"on": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "on": True}
    sent = [q for q in rec.reqs if q.get("op") not in ("check",)]
    assert [q["op"] for q in sent] == ["general"]                       # only the general op: root's save runs the policy rewrite itself
    assert sent[0]["key"] == "inventory_printer_edits" and sent[0]["value"] is True
    assert post(client(app), "inventory/printer-edits", {"on": "yes"}).status_code == 400


# ---------- fields, currency, vendors ----------

def test_field_definitions_list_add_and_refuse_a_bad_entity(app, inv):
    c = client(app)
    assert c.get("/setup/api/inventory/fields/spool").json()["fields"][0]["key"] == "nfc_id"
    r = post(c, "inventory/fields/filament/dryer", {"name": "Dryer", "order": 2, "field_type": "text", "junk": 1})
    assert r.status_code == 200 and r.json()["fields"][0]["name"] == "Dryer"
    assert ("POST", "field/filament/dryer", {"name": "Dryer", "order": 2, "field_type": "text"}) in inv.calls          # only the known keys go on
    assert post(c, "inventory/fields/filament/other", {"name": "Other"}).status_code == 400            # a new key needs its type
    assert post(c, "inventory/fields/spool/nfc_id", {"name": "Tag"}).status_code == 200                # an existing one is renamed without it
    assert c.get("/setup/api/inventory/fields/printer").status_code == 400
    assert post(c, "inventory/fields/spool/x", {"order": 1}).status_code == 400                    # a name is required


def test_currency_reads_and_saves(app, inv):
    c = client(app)
    assert c.get("/setup/api/inventory/currency").json() == {"currency": "EUR"}
    assert post(c, "inventory/currency", {"currency": "usd"}).json() == {"currency": "USD"}
    assert ("POST", "setting/currency", {"value": '"USD"'}) in inv.calls
    assert post(c, "inventory/currency", {"currency": "dollars"}).status_code == 400


def test_vendor_edit_and_delete_unused_filament_and_vendor(app, inv):
    c = client(app)
    v = c.get("/setup/api/inventory/vendors").json()
    assert v["vendors"] == [{"id": 1, "name": "Acme", "comment": "", "filaments": 1}] and v["filaments"][0]["id"] == 5
    assert post(c, "inventory/vendors/1", {"name": "Acme 2", "junk": 1}).status_code == 200
    assert ("PATCH", "vendor/1", {"name": "Acme 2"}) in inv.calls
    assert post(c, "inventory/filaments/5/delete", {}).status_code == 200 and post(c, "inventory/vendors/1/delete", {}).status_code == 200
    assert ("DELETE", "filament/5") in inv.calls and ("DELETE", "vendor/1") in inv.calls


def test_a_record_in_use_is_refused_with_its_count(app, inv):
    inv.used = 3
    r = post(client(app), "inventory/vendors/1/delete", {})
    assert r.status_code == 409 and r.json()["code"] == "in_use" and r.json()["used_by"] == 3


# ---------- restore with import ----------

def test_restore_preview_shows_the_report_of_an_old_archive(app, monkeypatch):
    from spoolwarden.backup import restore_flow
    monkeypatch.setattr(restore_flow, "import_preview", lambda: Report(), raising=False)
    r = client(app).get("/setup/api/inventory/restore-preview").json()
    assert r["report"]["counts"]["spools"] == 9 and "192.0.2.77" not in json.dumps(r)
    monkeypatch.setattr(restore_flow, "import_preview", lambda: None, raising=False)
    assert client(app).get("/setup/api/inventory/restore-preview").json() == {"report": None}


def test_the_screens_sit_at_the_published_hashes():
    js = (STATIC / "setup_inventory_screens.js").read_text(encoding="utf-8")
    for screen in ("import", "report", "old-data", "klipper", "fields", "currency", "vendors"):
        assert f'block("{screen}"' in js, screen
    assert 'data-screen": "restore"' in (STATIC / "setup_backup.js").read_text(encoding="utf-8")
    setup = (STATIC / "setup.js").read_text(encoding="utf-8")
    assert 'inventory: "inventory"' in setup and 'backup: "backups"' in setup
    assert set(inventory_state.SCREENS.values()) == {"#inventory/import", "#inventory/report", "#inventory/old-data", "#backup/restore",
                                                     "#inventory/klipper", "#inventory/fields", "#inventory/currency", "#inventory/vendors"}


# ---------- status ----------

def _rows(monkeypatch, tmp_path, *, enterprise=False, **kw):
    migrated(monkeypatch, tmp_path, **kw)
    ni6_fakes.answers(monkeypatch)
    cfg = config.load()
    if enterprise:
        cfg["modules"]["enterprise"] = True
    return {r.key: r for r in status.inventory_rows(cfg, frozenset({"server", "enterprise"} if enterprise else {"server"}))}


def test_status_of_a_fresh_hub_has_only_the_service_row(env, monkeypatch, tmp_path):  # noqa: F811
    fresh(monkeypatch, tmp_path)
    ni6_fakes.answers(monkeypatch)
    rows = list(status.inventory_rows(config.load(), frozenset({"server"})))
    assert [(r.key, r.state) for r in rows] == [("hub.inventory", status.OK)]
    assert not ni6_fakes.names_the_old_backend(rows[0].text)


def test_status_of_a_migrated_hub(env, monkeypatch, tmp_path):  # noqa: F811
    rows = _rows(monkeypatch, tmp_path, fail=FAIL_CLOSED, listener=ON)
    assert rows["hub.inventory-unfinished"].state == status.FAIL and rows["hub.inventory-unfinished"].fix == "sudo spoolwarden modules apply"
    assert rows["hub.inventory-unfinished"].action == "apply"
    assert rows["hub.old-data"].state == status.INFO and "inventory old-data remove" in rows["hub.old-data.detail"].text   # the WARN row: a note, status does not fail
    assert rows["printers.klipper-pending"].state == status.FAIL and "klipper-compat --follow --yes" in rows["printers.klipper-pending"].fix
    assert rows["printers.klipper-port"].state == status.INFO and "2 printers and clients" in rows["printers.klipper-port"].text
    assert rows["hub.failed-usage"].state == status.FAIL and rows["hub.failed-usage.0"].state == status.DETAIL and "12.5 g" in rows["hub.failed-usage.0"].text
    assert rows["hub.failed-usage.0"].group == "Hub" == rows["hub.old-data.detail"].group     # a detail sits in its row's group, so it prints under it


def test_a_config_that_names_the_old_backend_does_not_crash_status(env, monkeypatch, tmp_path):  # noqa: F811
    line = "This Hub has the 0.8 program, but its settings still name the old backend. Go back to 0.7.7 with: curl ..."
    case = SimpleNamespace(case=ni6_fakes.CASE_OLD_CONFIG, text="The update did not finish.", fix=line)
    migrated(monkeypatch, tmp_path, fail=case)

    def refuse(cfg, default=None):
        raise ValueError(line)
    monkeypatch.setattr(status, "configured_client", refuse)
    rows = {r.key: r for r in status.inventory_rows(config.load(), frozenset({"server"}))}
    assert rows["hub.inventory-unfinished"].fix == line and "hub.inventory" not in rows
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(status, "configured_client", refuse)
    assert {r.key: r for r in status.inventory_rows(config.load(), frozenset({"server"}))}["hub.inventory"].state == status.FAIL   # no unfinished case: the refusal itself


def test_the_recovery_line_is_the_fix_of_the_old_config_case(env, monkeypatch, tmp_path):  # noqa: F811
    line = "This Hub has the 0.8 program, but its settings still name the old backend. Go back to 0.7.7 with: curl ..."
    case = SimpleNamespace(case=ni6_fakes.CASE_OLD_CONFIG, text="The update did not finish.", fix=line)
    rows = _rows(monkeypatch, tmp_path, fail=case)
    assert rows["hub.inventory-unfinished"].fix == line and rows["hub.inventory-unfinished"].action == ""      # typed by hand: no button


def test_enterprise_names_how_many_printers_the_port_is_open_to(env, monkeypatch, tmp_path):  # noqa: F811
    rows = _rows(monkeypatch, tmp_path, enterprise=True, listener=ON)
    r = rows["printers.klipper-port-open"]
    assert r.state == status.FAIL and r.text == "Klipper compatibility port open to 2 printers and clients"
    assert "#inventory/klipper" in r.fix and "inventory api-clients" in r.fix and "Settings > Inventory > API clients" in r.fix      # both places that open it
    assert not any(k.startswith("old.") for k in rows)


def test_enterprise_port_row_is_fine_when_only_registered_printers_are_admitted(env, monkeypatch, tmp_path):  # noqa: F811
    from spoolwarden.bridge import registry

    def printer(name, host):
        return registry.Printer(serial=name, name=name, host=host, family="klipper", configured=True)

    both = {"a": printer("Voron", "192.0.2.40"), "b": printer("Ender", "192.0.2.41")}
    monkeypatch.setattr(registry, "peek", lambda: both)
    cases = {"fine": ON,
             "client": SimpleNamespace(**{**vars(ON), "api_clients": 1}),
             "stranger": SimpleNamespace(**{**vars(ON), "clients": (*ON.clients, "192.0.2.99")}),
             "no-printer": SimpleNamespace(**{**vars(ON), "clients": (), "api_clients": 1})}
    rows = {}
    for name, listener in cases.items():
        (tmp_path / name).mkdir()
        rows[name] = _rows(monkeypatch, tmp_path / name, enterprise=True, listener=listener)["printers.klipper-port-open"]
    assert rows["fine"].state == status.OK and rows["fine"].text == "Klipper compatibility port open for the printers: Voron, Ender"
    assert {name: row.state for name, row in rows.items() if name != "fine"} == dict.fromkeys(("client", "stranger", "no-printer"), status.FAIL)


def test_the_port_row_warns_when_the_client_list_was_not_read_or_a_name_has_no_answer(env, monkeypatch, tmp_path):  # noqa: F811
    from spoolwarden import moonraker_takeover
    from spoolwarden.bridge import registry

    hosts = {"a": "192.0.2.40", "b": "192.0.2.41"}      # the registered printers' hosts, changed per case
    monkeypatch.setattr(registry, "peek", lambda: {pid: registry.Printer(serial=pid, name=pid, host=host, family="klipper",
                                                                           configured=True) for pid, host in hosts.items()})
    release = threading.Event()     # lets the hung look-ups end with the test
    real = socket.getaddrinfo       # for the literal addresses

    def lookup(host, *args, **kwargs):
        if host.startswith("hung"):
            release.wait(30)
        if host.endswith(".example"):
            raise socket.gaierror("no such name")
        return real(host, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(moonraker_takeover, "ROW_LOOKUP_WAIT_S", 0.5)

    def row(name, listener=ON):
        (tmp_path / name).mkdir()
        return _rows(monkeypatch, tmp_path / name, enterprise=True, listener=listener)["printers.klipper-port-open"]

    try:
        assert row("fine").state == status.OK
        assert row("unread", SimpleNamespace(**{**vars(ON), "api_unread": True})).state == status.FAIL
        hosts["b"] = "gone.example"
        assert row("unresolved").state == status.FAIL
        hosts.update(a="hung-a.example", b="hung-b.example")
        start = time.monotonic()
        assert row("slow").state == status.FAIL
        assert time.monotonic() - start < 10    # the look-ups would hold it for 30 s
    finally:
        release.set()


def test_the_port_row_counts_listed_api_clients_and_shows_for_a_clients_only_hub(env, monkeypatch, tmp_path):  # noqa: F811
    """B-S4: a Hub with API clients and no printer runs the listener, so the row shows and counts them."""
    only = SimpleNamespace(on=True, armed=True, port_holder="listener", port_reason="", printer_edits=False, clients=(), api_clients=3)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()      # each run of the fakes makes its own old-data folder
    rows = _rows(monkeypatch, tmp_path / "a", listener=only)
    assert rows["printers.klipper-port"].state == status.INFO and "3 printers and clients" in rows["printers.klipper-port"].text
    both = SimpleNamespace(on=True, armed=True, port_holder="listener", port_reason="", printer_edits=False, clients=("192.0.2.40",), api_clients=2)
    assert "3 printers and clients" in _rows(monkeypatch, tmp_path / "b", enterprise=True, listener=both)["printers.klipper-port-open"].text


def test_an_unarmed_listener_is_its_own_row_unless_the_unfinished_card_says_it(env, monkeypatch, tmp_path):  # noqa: F811
    off = SimpleNamespace(on=True, armed=False, port_holder="other", port_reason="", printer_edits=False, clients=(), api_clients=0)
    assert _rows(monkeypatch, tmp_path, listener=off)["printers.klipper-port"].action == "apply"


def test_a_foreign_program_on_the_klipper_port_is_a_failed_row(env, monkeypatch, tmp_path):  # noqa: F811
    """The printers reach that program, so the row that says the port is open to them is not shown."""
    from spoolwarden import moonraker_takeover as takeover
    taken = SimpleNamespace(**{**vars(ON), "port_holder": "other", "port_reason": "foreign"})
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()      # each run of the fakes makes its own old-data folder
    rows = _rows(monkeypatch, tmp_path / "a", listener=taken)
    r = rows["printers.klipper-port-taken"]
    assert r.state == status.FAIL and r.text == f"Another program is using the Klipper compatibility port {takeover.PORT}"
    assert f"ss -ltnp 'sport = :{takeover.PORT}'" in r.fix and r.fix.endswith(" features apply") and "printers.klipper-port" not in rows
    assert "printers.klipper-port-taken" not in _rows(monkeypatch, tmp_path / "b", listener=ON)


@pytest.mark.parametrize("reason", ["", "unseen", "unreadable", "unconfirmed", "unproven", "stopped"])
def test_a_port_nobody_was_seen_on_is_not_called_another_program(env, monkeypatch, tmp_path, reason):  # noqa: F811
    """Where no program was seen (the check could not read, the answer was slow), the row says only that the Hub cannot confirm."""
    from spoolwarden import moonraker_takeover as takeover
    unknown = SimpleNamespace(**{**vars(ON), "port_holder": "other", "port_reason": reason})
    rows = _rows(monkeypatch, tmp_path, listener=unknown)
    r = rows["printers.klipper-port-unconfirmed"]
    assert r.state == status.FAIL and r.text == f"The Hub cannot confirm that its own listener has the Klipper compatibility port {takeover.PORT}"
    assert "Another program" not in r.text + r.fix and r.fix.endswith(" features apply")
    assert "printers.klipper-port-taken" not in rows and "printers.klipper-port" not in rows


def test_status_has_no_old_group_or_fields_row(env, monkeypatch, tmp_path):  # noqa: F811
    fresh(monkeypatch, tmp_path)
    ni6_fakes.answers(monkeypatch)
    assert not any(ni6_fakes.names_the_old_backend(g) for g in status.GROUPS)
    assert not any(r.action == "ensure_fields" or ni6_fakes.names_the_old_backend(r.group) for r in status.collect(config.load()))


def test_the_overview_card_script_has_the_apply_button():
    js = (STATIC / "setup_overview.js").read_text(encoding="utf-8")
    assert 'r.action === "apply"' in js and "finish-update" in js


def test_the_import_screen_warns_about_a_file_that_may_miss_its_newest_changes():
    js = (Path(inventory_tab.__file__).parent.parent / "setup_static" / "setup_inventory_screens.js").read_text(encoding="utf-8")
    assert 'file, line(T("inv_import_file_wal"))' in js                                       # printed under the upload field
    words = [json.loads((Path(__file__).parents[2] / "strings" / f"{lang}.json").read_text(encoding="utf-8"))["inv_import_file_wal"]
             for lang in ("en", "de", "ru")]
    assert len(set(words)) == 3 and all("Spoolman" in w for w in words)                       # one text per language


def test_the_import_screen_probes_before_it_starts_and_the_field_form_has_a_type():
    js = (Path(inventory_tab.__file__).parent.parent / "setup_static" / "setup_inventory_screens.js").read_text(encoding="utf-8")
    assert 'api("inventory/probe"' in js and "r.cert_sha256" in js and "trust_cert" in js          # the fingerprint comes from the probe, not from a refusal
    assert "field_type: type._control.value" in js and "FIELD_TYPES" in js                          # a new field is sent with its type


def test_the_detail_rows_print_under_their_row(env, monkeypatch, tmp_path):  # noqa: F811
    rows = list(_rows(monkeypatch, tmp_path, fail=FAIL_CLOSED, listener=ON).values())
    hub = [r.key for _g, members in status._grouped(rows) for r in members if r.group == "Hub"]
    assert hub.index("hub.failed-usage.0") == hub.index("hub.failed-usage") + 1 and hub.index("hub.old-data.detail") == hub.index("hub.old-data") + 1


def test_the_inventory_is_asked_once_for_one_view_and_a_fresh_hub_shows_the_default_currency(monkeypatch, app, inv):
    asked = []
    monkeypatch.setattr(getting_started, "_has_spools", lambda c: asked.append(1) or False)
    view = getting_started.view(config.load(), backup_done=True)
    assert view["first_run"] is not None and len(asked) == 1
    inv.get = lambda path: {"value": '"EUR"', "is_set": False} if path == "setting/currency" else None
    assert client(app).get("/setup/api/inventory/currency").json() == {"currency": "EUR"}


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX modes and links")
def test_the_staging_folder_is_0700_the_file_0600_and_a_link_is_never_followed(app, rec, env):  # noqa: F811
    target = config.paths().state / "victim"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"keep")
    folder = inventory_tab.upload_path().parent
    folder.mkdir(parents=True, exist_ok=True)
    inventory_tab.upload_path().symlink_to(target)                      # a link left in place of the file
    inventory_tab.upload_path().with_name("import.bin.part").symlink_to(target)
    r = client(app).post("/setup/api/inventory/upload", content=b"abc", headers={**H, "X-Setup-Code": CODE})
    assert r.status_code == 200, r.text
    assert target.read_bytes() == b"keep"                                # nothing was written through either link
    assert rec.modes == {"file": 0o600, "folder": 0o700}


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX modes and links")
def test_a_link_in_place_of_the_staging_folder_is_refused(app, rec, env):  # noqa: F811
    elsewhere = config.paths().state / "elsewhere"
    elsewhere.mkdir(parents=True, exist_ok=True)
    folder = inventory_tab.upload_path().parent
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.symlink_to(elsewhere, target_is_directory=True)
    r = client(app).post("/setup/api/inventory/upload", content=b"abc", headers={**H, "X-Setup-Code": CODE})
    assert r.status_code == 500 and not list(elsewhere.iterdir()) and rec.modes is None


def _registry_of_klipper_printers(monkeypatch):
    """Two Klipper printers whose registry keys are their serials (and one of another family)."""
    from spoolwarden.bridge import registry
    monkeypatch.setattr(registry, "load", lambda: {
        "VORON01": SimpleNamespace(name="192.0.2.50", configured=True, family="klipper", serial="VORON01", ip="192.0.2.50", host=""),
        "p2": SimpleNamespace(name="Trident", configured=True, family="klipper", serial="p2", ip="192.0.2.51", host=""),
        "b1": SimpleNamespace(name="Bambu", configured=True, family="bambu", serial="b1", ip="192.0.2.52", host="")})
    return registry


def test_the_klipper_reply_keeps_the_registry_ids_and_names_and_redacts_only_the_old_address(app, monkeypatch, tmp_path):
    from spoolwarden import moonraker_takeover, redact
    registry = _registry_of_klipper_printers(monkeypatch)
    migrated(monkeypatch, tmp_path, listener=ON)
    monkeypatch.setattr(redact, "known_values", lambda cfg=None: ["VORON01", "192.0.2.50", "p2", "192.0.2.51", "old.example"])
    monkeypatch.setattr(moonraker_takeover, "printers_off_hub", lambda cfg, timeout=4: [
        SimpleNamespace(printer_id="VORON01", name="192.0.2.50", server="http://old.example:7000", reason="elsewhere")], raising=False)
    k = client(app).get("/setup/api/inventory/klipper").json()
    klipper_keys = [sid for sid, p in registry.load().items() if p.family == "klipper"]
    assert [p["printer_id"] for p in k["printers"]] == klipper_keys == ["VORON01", "p2"]       # ids as the registry has them
    assert [p["name"] for p in k["printers"]] == ["192.0.2.50", "Trident"]                       # a name that is an address is kept
    off = [o["printer_id"] for o in k["off_hub"]]
    assert off == ["VORON01"] and set(off) <= set(klipper_keys)                                  # the off-hub mark compares real ids
    assert "old.example" not in k["off_hub"][0]["server"]                                         # the old address is taken out


@pytest.mark.parametrize("stored,shown", [("absent", True), (False, False), ("yes", False), (True, True)])
def test_the_klipper_screen_shows_the_switch_as_the_policy_reads_it(app, monkeypatch, tmp_path, stored, shown):
    _registry_of_klipper_printers(monkeypatch)
    migrated(monkeypatch, tmp_path, listener=ON)       # the listener fake says off: the key decides
    cfg = config.load()
    cfg.pop("inventory_printer_edits", None)
    if stored != "absent":
        cfg["inventory_printer_edits"] = stored
    config.save(cfg)
    assert client(app).get("/setup/api/inventory/klipper").json()["listener"]["printer_edits"] is shown


def test_the_reader_switch_goes_through_the_helper_and_the_screen_reads_it(app, rec, monkeypatch, tmp_path):
    r = post(client(app), "inventory/reader-only", {"on": False})
    assert r.status_code == 200 and r.json() == {"ok": True, "on": False}
    sent = [q for q in rec.reqs if q.get("op") not in ("check",)]
    assert [(q["op"], q["key"], q["value"]) for q in sent] == [("general", "inventory_reader_only", False)]
    assert post(client(app), "inventory/reader-only", {"on": 1}).status_code == 400
    _registry_of_klipper_printers(monkeypatch)
    migrated(monkeypatch, tmp_path, listener=ON)
    cfg = config.load()
    cfg.update(inventory_backend="native", inventory_reader_only=False,
               native_moonraker={"bind": "0.0.0.0", "clients": ["192.168.50.18"], "nfc_readers": ["192.168.50.18"]})
    config.save(cfg)
    listener = client(app).get("/setup/api/inventory/klipper").json()["listener"]
    assert len(listener["nfc_readers"]) == 1 and listener["reader_only"] is False
