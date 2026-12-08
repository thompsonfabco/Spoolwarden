"""The inventory administration routes of the Hub API (state, report, fields, currency, vendor edit, delete, sample
data), their web twins, the CSV and notes bridges, and that nothing here reaches the root helper (D17)."""
from __future__ import annotations

import ast
import sys
import types
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from spoolwarden.enterprise import rbac
from spoolwarden import config, demo, hub_view, inventory_migration, pairing
from spoolwarden.api import WEB_ROUTES, create_app
from spoolwarden.api import routes_inventory
from spoolwarden.inventory import admin
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.profiles import inapp
from spoolwarden.spoolman import Spoolman, SpoolmanError

PKG = Path(__file__).resolve().parent.parent / "spoolwarden"      # the server package folder


@pytest.fixture(autouse=True)
def fk_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}})
    monkeypatch.setattr(routes_inventory, "OLD_DATA_DIR", tmp_path / "no-old-spoolman")


@pytest.fixture
def sm(spoolman_url):
    return Spoolman(spoolman_url)


@pytest.fixture
def c(sm):
    return TestClient(create_app(sm=sm))


@pytest.fixture
def auth():
    return {"Authorization": "Bearer " + pairing.redeem_code(pairing.issue().code)}


def seed(sm):
    v = sm.post("vendor", {"name": "Acme"})
    f = sm.post("filament", {"name": "PLA Red", "vendor_id": v["id"], "material": "PLA"})
    return v, f


def test_the_client_names_and_the_old_aliases_are_the_same_classes():
    assert Spoolman is InventoryClient and SpoolmanError is InventoryError


def test_a_refusal_carries_its_json_body(sm):
    v, f = seed(sm)
    with pytest.raises(InventoryError) as e:
        sm.delete(f"vendor/{v['id']}")
    assert e.value.status == 409 and e.value.body["used_by"] == 1


def test_every_route_needs_a_paired_device(c):
    for method, path in (("GET", "/api/inventory/state"), ("GET", "/api/inventory/report"),
                         ("GET", "/api/inventory/fields/spool"), ("POST", "/api/inventory/fields/spool/x"),
                         ("GET", "/api/inventory/currency"), ("PUT", "/api/inventory/currency"),
                         ("PATCH", "/api/vendors/1"), ("DELETE", "/api/filaments/1"), ("DELETE", "/api/vendors/1"),
                         ("POST", "/api/demo/start")):
        assert c.request(method, path).status_code == 401, path


def test_state_with_nothing_readable_is_empty_parts_not_an_error(c, auth, monkeypatch):
    monkeypatch.setattr(inventory_migration, "read_report", lambda *a: None, raising=False)
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: [], raising=False)
    r = c.get("/api/inventory/state", headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"empty", "demo", "report", "printers_pending", "old_data", "fail_closed", "listener", "console"}
    assert body["empty"] is True and body["demo"] is False and body["report"] is None
    assert body["printers_pending"] == [] and body["old_data"] == [] and body["console"] == {"screens": hub_view.CONSOLE_SCREENS}
    assert body["fail_closed"] is None or isinstance(body["fail_closed"], dict)


def test_state_is_not_empty_once_there_is_a_vendor(c, auth, sm):
    sm.post("vendor", {"name": "Acme"})
    assert c.get("/api/inventory/state", headers=auth).json()["empty"] is False


def test_state_carries_report_pending_printers_old_data_and_the_two_states(c, auth, monkeypatch, tmp_path):
    pending = types.SimpleNamespace(printer_id="p1", name="Voron", server="http://10.9.8.7:7912", reason="elsewhere")
    report = types.SimpleNamespace(printers_pending=(pending,), to_dict=lambda: {
        "kind": "url", "counts": {"vendors": 1, "filaments": 2, "spools": 3}, "notes": ["see http://10.9.8.7:7912"]})
    aside = types.SimpleNamespace(path=Path("/var/lib/x/inventory.db.old-1"), kind="store", date="2026-12-01", size=2048)
    monkeypatch.setattr(inventory_migration, "read_report", lambda *a: report, raising=False)
    monkeypatch.setattr(inventory_migration, "aside_stores", lambda: [aside], raising=False)
    old = tmp_path / "old-spoolman"
    old.mkdir()
    (old / "spoolman.db").write_bytes(b"x" * 10)
    monkeypatch.setattr(routes_inventory, "OLD_DATA_DIR", old)
    from spoolwarden import inventory_backends, moonraker_takeover
    monkeypatch.setattr(inventory_backends, "fail_closed", lambda cfg: types.SimpleNamespace(
        case="native_off", text="Not finished.", fix="sudo spoolwarden modules apply"), raising=False)
    monkeypatch.setattr(moonraker_takeover, "state", lambda cfg: types.SimpleNamespace(
        on=True, armed=False, port_holder="free", printer_edits=False), raising=False)
    body = c.get("/api/inventory/state", headers=auth).json()
    assert body["report"]["counts"] == {"vendors": 1, "filaments": 2, "spools": 3}
    assert "10.9.8.7" not in str(body["report"]) and "10.9.8.7" not in str(body["printers_pending"])
    assert body["printers_pending"][0]["printer_id"] == "p1" and body["printers_pending"][0]["reason"] == "elsewhere"
    assert [o["name"] for o in body["old_data"]] == ["inventory.db.old-1", "old-spoolman"]
    assert body["old_data"][0] == {"name": "inventory.db.old-1", "kind": "store", "date": "2026-12-01", "size": 2048}
    assert body["old_data"][1]["size"] == 10 and body["old_data"][1]["kind"] == "managed"
    assert body["fail_closed"] == {"case": "native_off", "text": "Not finished.", "fix": "sudo spoolwarden modules apply"}
    assert body["listener"] == {"on": True, "armed": False, "port_holder": "free", "printer_edits": False}


def test_report_is_404_no_report_without_one_and_the_dict_with_one(c, auth, monkeypatch):
    monkeypatch.setattr(inventory_migration, "read_report", lambda *a: None, raising=False)
    r = c.get("/api/inventory/report", headers=auth)
    assert r.status_code == 404 and r.json()["error"] == "no_report"
    monkeypatch.setattr(inventory_migration, "read_report", lambda *a: types.SimpleNamespace(
        printers_pending=(), to_dict=lambda: {"kind": "file"}), raising=False)
    assert c.get("/api/inventory/report", headers=auth).json() == {"kind": "file"}


def test_fields_list_create_rename_and_the_refusals(c, auth, sm):
    assert c.get("/api/inventory/fields/spool", headers=auth).json() == []
    assert c.get("/api/inventory/fields/shelf", headers=auth).json()["error"] == "bad_entity"
    assert c.get("/api/inventory/fields/shelf", headers=auth).status_code == 400
    r = c.post("/api/inventory/fields/spool/dry_box", headers=auth, json={"name": "Dry box", "order": 2, "field_type": "text"})
    assert r.status_code == 200 and [f["key"] for f in r.json()] == ["dry_box"]
    r = c.post("/api/inventory/fields/spool/dry_box", headers=auth, json={"name": "Drybox", "order": 5})
    assert r.status_code == 200 and r.json()[0]["name"] == "Drybox" and r.json()[0]["order"] == 5
    r = c.post("/api/inventory/fields/spool/dry_box", headers=auth, json={"name": "Drybox", "field_type": "float"})
    assert r.status_code == 400 and r.json()["error"] == "bad_field"
    assert c.post("/api/inventory/fields/spool/Bad Key", headers=auth, json={"name": "x"}).json()["error"] == "bad_field"
    assert c.post("/api/inventory/fields/shelf/k", headers=auth, json={"name": "x"}).json()["error"] == "bad_entity"
    assert c.post("/api/inventory/fields/spool/ok", headers=auth, json={}).json()["error"] == "bad_field"


def test_currency_get_default_put_and_the_refusal(c, auth):
    assert c.get("/api/inventory/currency", headers=auth).json() == {"currency": "EUR"}
    r = c.put("/api/inventory/currency", headers=auth, json={"currency": "usd"})
    assert r.status_code == 200 and r.json() == {"currency": "USD"}
    assert c.get("/api/inventory/currency", headers=auth).json() == {"currency": "USD"}
    for bad in ("US", "USDX", "12A", "", None, 5):
        r = c.put("/api/inventory/currency", headers=auth, json={"currency": bad})
        assert r.status_code == 400 and r.json()["error"] == "bad_currency", bad


def test_vendor_patch_and_not_found(c, auth, sm):
    v, _ = seed(sm)
    r = c.patch(f"/api/vendors/{v['id']}", headers=auth, json={"name": "Acme Co", "comment": "x"})
    assert r.status_code == 200 and r.json()["name"] == "Acme Co" and r.json()["comment"] == "x"
    assert c.patch("/api/vendors/99", headers=auth, json={"name": "n"}).json()["error"] == "not_found"
    assert c.patch("/api/vendors/99", headers=auth, json={"name": "n"}).status_code == 404
    assert c.patch(f"/api/vendors/{v['id']}", headers=auth, json={"name": " "}).status_code == 400
    assert c.patch(f"/api/vendors/{v['id']}", headers=auth, json={"junk": 1}).status_code == 400


def test_delete_filament_and_vendor_204_in_use_409_and_not_found_404(c, auth, sm, spoolman_fake_store):
    v, f = seed(sm)
    s = sm.post("spool", {"filament_id": f["id"], "initial_weight": 1000})
    r = c.delete(f"/api/filaments/{f['id']}", headers=auth)
    assert r.status_code == 409 and r.json()["error"] == "in_use" and r.json()["used_by"] == 1
    r = c.delete(f"/api/vendors/{v['id']}", headers=auth)
    assert r.status_code == 409 and r.json()["error"] == "in_use" and r.json()["used_by"] == 1
    sm.patch(f"spool/{s['id']}", {"archived": True})
    assert c.delete(f"/api/filaments/{f['id']}", headers=auth).status_code == 409      # an archived spool still uses it
    del spoolman_fake_store["spools"][s["id"]]
    r = c.delete(f"/api/filaments/{f['id']}", headers=auth)
    assert r.status_code == 204 and r.content == b""
    assert c.delete(f"/api/vendors/{v['id']}", headers=auth).status_code == 204
    for path in (f"/api/filaments/{f['id']}", f"/api/vendors/{v['id']}"):
        r = c.delete(path, headers=auth)
        assert r.status_code == 404 and r.json()["error"] == "not_found"


def test_demo_start_ok_and_not_empty_409(c, auth, monkeypatch):
    monkeypatch.setattr(demo, "start", lambda: {"demo": True})
    assert c.post("/api/demo/start", headers=auth, json={}).json() == {"demo": True}

    def refuse():
        raise demo.NotEmpty()
    monkeypatch.setattr(demo, "start", refuse)
    r = c.post("/api/demo/start", headers=auth, json={})
    assert r.status_code == 409 and r.json()["error"] == "not_empty"


def test_no_route_module_reaches_the_root_helper():
    """D17: the routes of the Hub API and their helper never import or call the helper."""
    for path in (PKG / "api" / "routes_inventory.py", PKG / "inventory" / "admin.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        assert not [x for x in names | imported if "helper" in x or "root_client" in x], path.name
        assert "helper" not in path.read_text(encoding="utf-8").replace("helper (D17)", "").replace("root helper (D17)", "")


def test_the_web_unit_may_reach_exactly_the_new_routes():
    reached = {("GET", "/api/inventory/state"), ("GET", "/api/inventory/api-clients"), ("GET", "/api/inventory/report"), ("GET", "/api/inventory/fields/{entity}"),
               ("GET", "/api/inventory/currency"), ("PATCH", "/api/vendors/{id:int}")}
    admin_only = {("POST", "/api/inventory/fields/{entity}/{key}"), ("PUT", "/api/inventory/currency"),
                  ("DELETE", "/api/filaments/{id:int}"), ("DELETE", "/api/vendors/{id:int}"), ("POST", "/api/demo/start")}
    assert reached <= set(WEB_ROUTES) and not admin_only & set(WEB_ROUTES)
    declared = {(s.method, s.path) for s in routes_inventory.ROUTES}
    assert declared == reached | admin_only


def test_spoolman_url_is_not_in_the_spools_answer(c, auth, sm):
    seed(sm)
    body = c.get("/api/spools", headers=auth).json()
    assert "spoolman_url" not in body and "spools" in body
    config.save({"placement": {"box_count": 2}, "spoolman_url": "http://nas.local:7912"})
    assert "spoolman_url" not in c.get("/api/hub", headers=auth).json()


def test_csv_export_takes_the_new_and_the_old_set_name(sm, monkeypatch):
    from spoolwarden import csv_io
    assert "inventory-spools" in csv_io.EXPORT_SETS and "spoolman-spools" in csv_io.EXPORT_SETS
    monkeypatch.setattr(csv_io, "_export_spoolman", lambda kind, client: kind + "\n")
    assert csv_io.export_csv("inventory-spools", sm=sm) == csv_io.export_csv("spoolman-spools", sm=sm) == "spools\n"
    assert csv_io.export_csv("spoolman-filaments", sm=sm) == "filaments\n"


def test_notes_line_is_written_new_and_read_in_both_spellings():
    assert inapp.IDS_PREFIX == "Inventory filament ids:" and inapp.OLD_IDS_PREFIX == "Spoolman filament ids:"
    for line in ("Inventory filament ids: 3", "Spoolman filament ids: 3"):
        live = {"filament_notes": f"Summary\n{inapp.MARK}\nmine\n{line}"}
        assert inapp.user_notes({"filament_notes": "Summary"}, live) == ["mine"]
        cfg = {"name": "x", "filament_notes": "Summary\nInventory filament ids: 1, 2"}
        inapp.keep_edits(cfg, live, None, [])
        assert cfg["filament_notes"] == f"Summary\n{inapp.MARK}\nmine\nInventory filament ids: 1, 2"


def test_the_manifest_is_read_with_either_key():
    from spoolwarden.profiles import builds
    new = {"lines": {"a": {"inventory_ids": [2, 1]}, "b": {"spoolman_ids": [3]}}}
    assert builds._filament_map(new) == {"1": "a", "2": "a", "3": "b"}


def test_a_demo_refusal_and_a_vanished_demo_file_are_inventory_errors(monkeypatch):
    from spoolwarden.demo import inventory as demo_inv

    def refuse(method, path, body):
        raise demo_inv.DemoSpoolmanError("no such spool", 404)
    monkeypatch.setattr(demo_inv, "request", refuse)
    with pytest.raises(InventoryError) as e:
        InventoryClient._demo("GET", "spool/9", None)
    assert e.value.status == 404

    def gone(method, path, body):
        raise OSError("gone")
    monkeypatch.setattr(demo_inv, "request", gone)
    with pytest.raises(InventoryError) as e:
        InventoryClient._demo("GET", "spool", None)
    assert e.value.status is None and "spoolman_unreachable" in str(e.value)


def test_a_new_field_needs_a_type_but_an_existing_one_can_be_renamed_without(c, auth):
    r = c.post("/api/inventory/fields/spool/fresh", headers=auth, json={"name": "Fresh"})
    assert r.status_code == 400 and r.json()["error"] == "bad_field"
    assert c.get("/api/inventory/fields/spool", headers=auth).json() == []                # nothing was created
    assert c.post("/api/inventory/fields/spool/fresh", headers=auth, json={"name": "Fresh", "field_type": "text"}).status_code == 200
    r = c.post("/api/inventory/fields/spool/fresh", headers=auth, json={"name": "Fresher"})
    assert r.status_code == 200 and r.json()[0]["name"] == "Fresher"


def test_demo_start_refusals_are_409_with_their_codes(c, auth, monkeypatch):
    for exc, code in ((demo.NotMountable, "not_mountable"), (demo.CannotTell, "cannot_tell_if_empty")):
        def refuse(exc=exc):
            raise exc()
        monkeypatch.setattr(demo, "start", refuse)
        r = c.post("/api/demo/start", headers=auth, json={})
        assert r.status_code == 409 and r.json()["error"] == code, code


def test_the_report_is_cleaned_inside_tuples_too(c, auth, monkeypatch):
    pending = types.SimpleNamespace(printer_id="p1", name="Voron", server="http://10.9.8.7:7912", reason="elsewhere")
    report = types.SimpleNamespace(printers_pending=(pending,), to_dict=lambda: {
        "notes": ("see http://10.9.8.7:7912", ("nested http://10.9.8.8:7912",)), "printers_pending": ({"server": "http://10.9.8.7:7912"},)})
    monkeypatch.setattr(inventory_migration, "read_report", lambda *a: report, raising=False)
    for path in ("/api/inventory/report", "/api/inventory/state"):
        body = c.get(path, headers=auth).json()
        assert "10.9.8" not in str(body), path
    assert isinstance(c.get("/api/inventory/report", headers=auth).json()["notes"], list)


def test_a_missing_vendor_or_filament_is_a_404_with_its_own_message_not_the_bare_not_found(c, auth):
    for method, path, what in (("PATCH", "/api/vendors/999", "no vendor 999"), ("DELETE", "/api/vendors/999", "no vendor 999"),
                               ("DELETE", "/api/filaments/999", "no filament 999")):
        r = c.request(method, path, headers=auth, json={"name": "x"} if method == "PATCH" else None)
        assert r.status_code == 404 and r.json()["error"] == "not_found", path
        assert r.json()["message"] == what and r.json()["message"] != "Not Found", path
    r = c.get("/api/nothing-here", headers=auth)                                        # a path nobody routes
    assert r.status_code == 404 and r.json()["message"] == "Not Found"


# ---------------------------------------------------------------- the role decision of the new routes (D-B2-15)

def _device_may(role, method, path):
    fn_key, level = rbac.route_permission(method, path)
    return rbac.allows(role, fn_key, level)


@pytest.mark.parametrize("twin", ["", "/intake"])
def test_the_device_roles_read_and_edit_but_cannot_do_the_admin_only_inventory_writes(twin):
    for role in ("device-web", "device-intake"):
        for method, path in (("GET", "/api/inventory/state"), ("GET", "/api/inventory/report"),
                             ("GET", "/api/inventory/fields/spool"), ("GET", "/api/inventory/currency"),
                             ("PATCH", "/api/vendors/1"), ("PATCH", "/api/filaments/1")):
            assert _device_may(role, method, twin + path), (role, method, path)
        for method, path in (("POST", "/api/inventory/fields/spool/x"), ("PUT", "/api/inventory/currency"),
                             ("DELETE", "/api/vendors/1"), ("DELETE", "/api/filaments/1"),
                             ("POST", "/api/demo/start")):
            assert not _device_may(role, method, twin + path), (role, method, path)


def test_the_admin_only_writes_take_the_right_of_the_other_settings_writes():
    for method, path in (("POST", "/api/inventory/fields/spool/x"), ("PUT", "/api/inventory/currency"),
                         ("DELETE", "/api/vendors/1"), ("DELETE", "/api/filaments/1")):
        assert rbac.route_permission(method, path) == ("system.settings", rbac.RW), path
    assert rbac.route_permission("PATCH", "/api/vendors/1") == ("spools.inventory", rbac.RW)
    assert rbac.route_permission("GET", "/api/inventory/currency") == ("spools.inventory", rbac.RO)


def test_a_device_token_reaches_the_edits_but_not_the_admin_only_routes_or_the_demo_start():
    assert ("PATCH", "/api/vendors/{id:int}") in WEB_ROUTES and ("GET", "/api/inventory/state") in WEB_ROUTES
    for gone in (("POST", "/api/inventory/fields/{entity}/{key}"), ("PUT", "/api/inventory/currency"),
                 ("DELETE", "/api/vendors/{id:int}"), ("DELETE", "/api/filaments/{id:int}"),
                 ("POST", "/api/demo/start")):
        assert gone not in WEB_ROUTES, gone


# ---------------------------------------------------------------- the service's odd answers (n1, n2)

class _Odd:
    """A client whose every call raises the given InventoryError."""
    def __init__(self, status, body):
        self.err = InventoryError("odd", status, body)      # what every call raises

    def _raise(self, *a, **k):
        raise self.err
    get = post = patch = delete = _raise      # every verb of the client fails the same way


def test_the_currency_is_the_default_only_when_none_is_set_not_on_a_service_error():
    assert admin.currency(_Odd(404, {"message": "none"})) == admin.DEFAULT_CURRENCY
    with pytest.raises(InventoryError):
        admin.currency(_Odd(500, {"message": "broken"}))


def test_a_non_json_refusal_body_is_still_a_refusal_not_an_attribute_error():
    with pytest.raises(admin.InUse):
        admin.delete(_Odd(409, "plain text"), "vendor", 1)
    for call in (lambda sm: admin.set_currency(sm, "usd"), lambda sm: admin.set_field(sm, "spool", "box", {"name": "Box", "field_type": "text"})):
        sm = _Odd(400, None)
        sm.get = lambda *a, **k: []
        with pytest.raises(admin.Refused):
            call(sm)


def test_the_clients_delete_answers_nothing_and_maps_errors_like_the_other_verbs(sm):
    v, f = seed(sm)
    assert sm.delete(f"filament/{f['id']}") is None                 # a 204: no body
    with pytest.raises(InventoryError) as gone:
        sm.delete(f"filament/{f['id']}")
    assert gone.value.status == 404
    with pytest.raises(InventoryError) as missing:
        sm.get(f"filament/{f['id']}")
    assert missing.value.status == gone.value.status                # the same mapping as get
    with pytest.raises(InventoryError) as down:
        InventoryClient("http://127.0.0.1:9", timeout=2).delete("vendor/1")
    assert down.value.status is None and "unreachable" in str(down.value)
