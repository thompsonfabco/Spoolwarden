"""NI-6: the inventory screens of the setup console, the status rows and the first run, each against a fresh Hub and a
migrated Hub. Builder 1's interfaces (import report, set-aside stores, listener state, fail-closed state) are fakes."""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_setup_page import CODE, H, client, env, make, post  # noqa: F401

from spoolwarden import config, demo, getting_started, helper as setup_helper, status
from spoolwarden.setup_console import inventory_state, inventory_tab
from spoolwarden.spoolman import Spoolman, SpoolmanError

STATIC = Path(inventory_tab.__file__).parent.parent / "setup_static"      # the console scripts


class Report:
    """A stand-in for `ImportReport`."""

    def __init__(self):
        self.printers_pending = (SimpleNamespace(printer_id="p1", name="Voron", server="http://old.example:7912", reason="elsewhere"),)

    def to_dict(self):
        return {"kind": "managed", "finished": "2026-12-07T10:00:00", "counts": {"vendors": 2, "filaments": 3, "spools": 9},
                "anomalies": {"null_initial_weight": [4], "used_over_initial": [], "shared_nfc": []},
                "identity": {"url": "http://192.0.2.77:7912"}, "notes": ["kept"]}


class Rec:
    """A root helper that records the requests the console sends and accepts them all."""

    def __init__(self):
        self.reqs = []

    def __call__(self, req):
        self.reqs.append(req)
        return {"ok": True, "size": 5, "sha256": "ab" * 32}

    def open_file(self, req):
        return self(req), None


class Inv:
    """The inventory service as the console's client sees it."""

    def __init__(self):
        self.calls = []
        self.used = 0                       # records that still use the vendor or filament
        self.fields = {"spool": [{"key": "nfc_id", "name": "NFC", "field_type": "text", "order": 0}], "filament": [], "vendor": []}

    def get(self, path):
        self.calls.append(("GET", path))
        if path.startswith("field/"):
            return self.fields[path.split("/")[1]]
        if path == "setting/currency":
            return {"value": json.dumps("EUR"), "is_set": True}
        if path == "vendor":
            return [{"id": 1, "name": "Acme", "comment": ""}]
        if path == "filament":
            return [{"id": 5, "name": "PLA", "vendor": {"id": 1, "name": "Acme"}}]
        return None

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        if path.startswith("field/"):
            _, entity, key = path.split("/")
            self.fields[entity] = [f for f in self.fields[entity] if f["key"] != key] + [{"key": key, "field_type": "text", **body}]
        return {}

    def patch(self, path, body):
        self.calls.append(("PATCH", path, body))
        return {"id": 1, **body}

    def _request(self, method, path, body=None):
        self.calls.append((method, path))
        if self.used:
            raise SpoolmanError(f'spoolman {method} {path} -> 409: {{"used_by": {self.used}}}', status=409)
        return None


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
    old = tmp_path / "spoolman"
    old.mkdir()
    (old / "spoolman.db").write_bytes(b"x" * 100)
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
ON = SimpleNamespace(on=True, armed=True, port_holder="listener", printer_edits=False, clients=("192.0.2.40", "192.0.2.41"))   # an armed listener for two printers


# ---------- F30 and the first run ----------

def test_the_spool_check_does_not_double_the_api_prefix(monkeypatch):
    """F30: `_has_spools` asked `/api/v1/api/v1/spool`: the client adds the prefix itself."""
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
    cfg = {**config.load(), "inventory_backend": "spoolman", "spoolman_url": "http://127.0.0.1:7912"}
    assert getting_started._has_spools(cfg) is False
    assert seen == ["http://127.0.0.1:7912/api/v1/spool?limit=1"]


def test_a_fresh_hub_offers_the_three_ways_to_start(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: False)
    first = getting_started.view()["first_run"]
    assert [o["id"] for o in first["options"]] == ["add", "sample", "import"]
    assert [o["line"] for o in first["options"]] == ["Add your first spool", "Try with sample data", "Import from Spoolman"]
    assert {o["id"]: o["target"] for o in first["options"]}["import"] == "#inventory/import"
    assert next(o for o in first["options"] if o["id"] == "sample")["command"] == "sudo {command} demo start"


def test_a_migrated_hub_has_no_first_run(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: True)
    assert getting_started.view()["first_run"] is None
    monkeypatch.setattr(getting_started, "_has_spools", lambda cfg: None)       # cannot be asked: no guess
    assert getting_started.view()["first_run"] is None


def test_the_start_card_script_draws_the_first_run():
    js = (STATIC / "setup_start.js").read_text(encoding="utf-8")
    assert "function firstRunRow(" in js and "first-run-import" in js and "first-run-sample" in js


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
    assert {(o["name"], o["kind"]) for o in s["old_data"]} == {("inventory.db.aside-2026-12-07", "store"), ("spoolman", "folder")}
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
    r = post(client(app), "job", {"name": "inventory_import_url", "url": "http://sm.example:7912", "confirm": "import",
                                  "trust_cert": "ab" * 32, "import_anyway": True, "extra": "dropped"})
    assert r.status_code == 200, r.text
    req = rec.reqs[-1]
    assert req["name"] == "inventory_import_url" and req["url"] == "http://sm.example:7912" and req["confirm"] == "import"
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


def test_a_job_without_the_code_is_refused(app, rec, monkeypatch):
    _jobs(monkeypatch)
    assert post(client(app), "job", {"name": "inventory_old_data_remove", "confirm": "remove"}, code="0000-0000").status_code == 403
    assert rec.reqs == []


def test_the_upload_is_written_pinned_and_removed(app, rec, env):  # noqa: F811
    c = client(app)
    refused = c.post("/setup/api/inventory/upload", content=b"abc", headers={**H, "X-Setup-Code": "0000-0000"})
    assert refused.status_code == 403 and rec.reqs == []
    r = c.post("/setup/api/inventory/upload", content=b"abc", headers={**H, "X-Setup-Code": CODE})
    assert r.status_code == 200, r.text
    assert [q["op"] for q in rec.reqs] == ["inventory_file_upload"] and r.json()["sha256"] == "ab" * 32
    assert not inventory_tab.upload_path().parent.exists()          # the server's copy is gone: root has its own


# ---------- Klipper switch ----------

def test_the_klipper_screen_lists_the_printers_and_the_ones_off_the_hub(app, monkeypatch, tmp_path):
    from spoolwarden import moonraker_takeover
    from spoolwarden.bridge import registry
    migrated(monkeypatch, tmp_path, listener=ON)
    monkeypatch.setattr(registry, "load", lambda: {"p1": SimpleNamespace(name="Voron", configured=True, family="klipper"),
                                                   "b1": SimpleNamespace(name="Bambu", configured=True, family="bambu")})
    monkeypatch.setattr(moonraker_takeover, "printers_off_hub", lambda cfg, timeout=4: [
        SimpleNamespace(printer_id="p1", name="Voron", server="http://old.example:7912", reason="elsewhere")], raising=False)
    k = client(app).get("/setup/api/inventory/klipper").json()
    assert [p["name"] for p in k["printers"]] == ["Voron"] and k["off_hub"][0]["reason"] == "elsewhere" and k["listener"]["on"]


def test_the_printer_edit_switch_goes_through_the_helper(app, rec):
    r = post(client(app), "inventory/printer-edits", {"on": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "on": True}
    assert rec.reqs[-1]["op"] == "general" and rec.reqs[-1]["key"] == "inventory_printer_edits" and rec.reqs[-1]["value"] is True
    assert post(client(app), "inventory/printer-edits", {"on": "yes"}).status_code == 400


# ---------- fields, currency, vendors ----------

def test_field_definitions_list_add_and_refuse_a_bad_entity(app, inv):
    c = client(app)
    assert c.get("/setup/api/inventory/fields/spool").json()["fields"][0]["key"] == "nfc_id"
    r = post(c, "inventory/fields/filament/dryer", {"name": "Dryer", "order": 2, "junk": 1})
    assert r.status_code == 200 and r.json()["fields"][0]["name"] == "Dryer"
    assert ("POST", "field/filament/dryer", {"name": "Dryer", "order": 2}) in inv.calls          # only the known keys go on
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

def test_restore_preview_shows_the_report_of_a_spoolman_archive(app, monkeypatch):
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
    monkeypatch.setattr(Spoolman, "ping", lambda self: "0.8.0")
    cfg = config.load()
    if enterprise:
        cfg["modules"]["enterprise"] = True
    return {r.key: r for r in status.inventory_rows(cfg, frozenset({"server", "enterprise"} if enterprise else {"server"}))}


def test_status_of_a_fresh_hub_has_only_the_service_row(env, monkeypatch, tmp_path):  # noqa: F811
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(Spoolman, "ping", lambda self: "0.8.0")
    rows = list(status.inventory_rows(config.load(), frozenset({"server"})))
    assert [(r.key, r.state) for r in rows] == [("hub.inventory", status.OK)]
    assert "Spoolman" not in rows[0].text


def test_status_of_a_migrated_hub(env, monkeypatch, tmp_path):  # noqa: F811
    rows = _rows(monkeypatch, tmp_path, fail=FAIL_CLOSED, listener=ON)
    assert rows["hub.inventory-unfinished"].state == status.FAIL and rows["hub.inventory-unfinished"].fix == "sudo spoolwarden modules apply"
    assert rows["hub.inventory-unfinished"].action == "apply"
    assert rows["hub.old-data"].state == status.FAIL and "inventory old-data remove" in rows["hub.old-data"].fix       # the WARN row
    assert rows["printers.klipper-pending"].state == status.FAIL and "klipper-compat --pending" in rows["printers.klipper-pending"].fix
    assert rows["printers.klipper-port"].state == status.INFO and "2 printers" in rows["printers.klipper-port"].text
    assert rows["hub.failed-usage"].state == status.FAIL and rows["hub.failed-usage.0"].state == status.DETAIL and "12.5 g" in rows["hub.failed-usage.0"].text


def test_the_recovery_line_is_the_fix_of_the_spoolman_config_case(env, monkeypatch, tmp_path):  # noqa: F811
    line = "This Hub has the 0.8 program, but its settings still name Spoolman. Go back to 0.7.7 with: curl ..."
    case = SimpleNamespace(case="spoolman_config", text="The update did not finish.", fix=line)
    rows = _rows(monkeypatch, tmp_path, fail=case)
    assert rows["hub.inventory-unfinished"].fix == line and rows["hub.inventory-unfinished"].action == ""      # typed by hand: no button


def test_enterprise_names_how_many_printers_the_port_is_open_to(env, monkeypatch, tmp_path):  # noqa: F811
    rows = _rows(monkeypatch, tmp_path, enterprise=True, listener=ON)
    r = rows["printers.klipper-port-open"]
    assert r.state == status.FAIL and r.text == "Klipper compatibility port open to 2 printers"
    assert "spoolman.open" not in {x.key for x in rows.values()}


def test_an_unarmed_listener_is_its_own_row_unless_the_unfinished_card_says_it(env, monkeypatch, tmp_path):  # noqa: F811
    off = SimpleNamespace(on=True, armed=False, port_holder="other", printer_edits=False, clients=())
    assert _rows(monkeypatch, tmp_path, listener=off)["printers.klipper-port"].action == "apply"


def test_status_has_no_spoolman_group_or_fields_row(env, monkeypatch, tmp_path):  # noqa: F811
    fresh(monkeypatch, tmp_path)
    monkeypatch.setattr(Spoolman, "ping", lambda self: "0.8.0")
    assert "Spoolman" not in status.GROUPS
    assert not any(r.action == "ensure_fields" or r.group == "Spoolman" for r in status.collect(config.load()))


def test_the_overview_card_script_has_the_apply_button():
    js = (STATIC / "setup_overview.js").read_text(encoding="utf-8")
    assert 'r.action === "apply"' in js and "finish-update" in js
