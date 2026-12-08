"""Tests for Feature 4: low-spool reorder list, GET /setup/api/spools/reorder, and recent-addition label printing."""
from __future__ import annotations

import datetime as dt
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from fakes.hub_settings import native_at
from spoolwarden import alerts, reorder
from spoolwarden.setup_console import spools_tab


ROOT = Path(__file__).resolve().parents[2]


def _spool(sid: int, *, fid: int = 10, vendor: str = "Bambu Lab", name: str = "Basic Black",
           material: str = "PLA", remaining_g: float = 120.0, archived: bool = False,
           used_weight: float = 880.0, comment: str = "", price: float | None = None,
           location: str = "Shelf A") -> dict:
    fil: dict = {
        "id": fid,
        "name": name,
        "material": material,
        "color_hex": "111111",
        "vendor": {"name": vendor},
        "comment": comment,
    }
    if price is not None:
        fil["price"] = price
    return {
        "id": sid,
        "archived": archived,
        "remaining_weight": remaining_g,
        "used_weight": used_weight,
        "location": location,
        "filament": fil,
    }


def test_reorder_combines_running_low_burn_rate_and_orders():
    now = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.timezone.utc).timestamp()
    recent_at = dt.datetime(2026, 11, 1, 12, 0, tzinfo=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    old_at = dt.datetime(2026, 5, 1, 12, 0, tzinfo=dt.timezone.utc).isoformat().replace("+00:00", "Z")

    spools = [
        _spool(1, fid=10, vendor="Bambu Lab", name="Basic Black", material="PLA", remaining_g=180.0,
               comment="ASIN: B0TEST0001"),
        _spool(2, fid=20, vendor="Polymaker", name="PolyLite Grey", material="PETG", remaining_g=100.0),
        _spool(3, fid=20, vendor="Polymaker", name="PolyLite Grey", material="PETG", remaining_g=1000.0,
               used_weight=0.0),  # sealed backup for fid 20
        _spool(4, fid=30, vendor="eSUN", name="Fire Red", material="PLA", remaining_g=500.0),  # not low
    ]
    usage = [
        ("p1", "X1C", {"at": recent_at, "spool_id": 1, "grams": 900.0, "material": "PLA"}),  # 10 g/day -> 18 days left
        ("p1", "X1C", {"at": recent_at, "spool_id": 1, "grams": 500.0, "undone": True}),    # ignored
        ("p1", "X1C", {"at": old_at, "spool_id": 1, "grams": 9000.0}),                      # outside 90d
        ("p1", "X1C", {"at": recent_at, "spool_id": 2, "grams": 450.0, "material": "PETG"}),  # 5 g/day -> 20 days left
    ]
    orders = [
        {"order": "111-1", "date": "2026-08-01", "asin": "B0TEST0001", "unit_price": 24.99,
         "seller": "Old Seller", "title": "Bambu Lab Basic Black PLA"},
        {"order": "111-2", "date": "2026-10-15", "asin": "B0TEST0001", "unit_price": 19.99,
         "seller": "Bambu Direct", "title": "Bambu Lab Basic Black PLA"},
        {"order": "111-3", "date": "2026-09-10", "asin": "B0OTHER999", "unit_price": 22.50,
         "seller": "Polymaker Store", "title": "Polymaker PolyLite Grey PETG 1kg"},
    ]
    settings = {"running_low_g": 200}

    res = reorder.build_reorder_list(spools, settings=settings, orders=orders, usage_entries=usage, now=now)

    assert res["threshold_g"] == 200
    assert res["window_days"] == 90
    assert res["orders_available"] is True
    items = res["items"]
    assert [i["id"] for i in items] == [1, 2]

    first = items[0]
    assert first["last_one"] is True
    assert first["burn_rate_g_day"] == 10.0
    assert first["days_left"] == 18.0
    assert first["last_seller"] == "Bambu Direct"
    assert first["last_price"] == 19.99
    assert first["last_order_date"] == "2026-10-15"

    second = items[1]
    assert second["last_one"] is False
    assert second["in_stock"] == 1
    assert second["burn_rate_g_day"] == 5.0
    assert second["days_left"] == 20.0
    assert second["last_seller"] == "Polymaker Store"
    assert second["last_price"] == 22.50


def test_reorder_guards_when_orders_import_missing_or_fails(monkeypatch):
    monkeypatch.delitem(sys.modules, "spoolwarden.orders_import", raising=False)
    # Force ImportError even if orders_import exists in workspace
    monkeypatch.setitem(sys.modules, "spoolwarden.orders_import", None)
    assert reorder._load_orders() == []

    # Now provide a fake orders_import whose load_orders raises FileNotFoundError
    fake_mod = types.ModuleType("spoolwarden.orders_import")

    def _boom():
        raise FileNotFoundError("orders.json")

    fake_mod.load_orders = _boom
    monkeypatch.setitem(sys.modules, "spoolwarden.orders_import", fake_mod)
    assert reorder._load_orders() == []

    # Fallback to filament.price when no orders are available
    spools = [_spool(7, fid=70, remaining_g=90.0, price=27.5)]
    res = reorder.build_reorder_list(spools, settings={"running_low_g": 200}, usage_entries=[])
    assert res["orders_available"] is False
    assert len(res["items"]) == 1
    assert res["items"][0]["last_seller"] is None
    assert res["items"][0]["last_price"] == 27.5
    assert res["items"][0]["burn_rate_g_day"] is None
    assert res["items"][0]["days_left"] is None


def test_spools_tab_reorder_route(tmp_path, monkeypatch):
    (tmp_path / "etc").mkdir()
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("FK_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))

    from spoolwarden.inventory_backends import NATIVE_URL
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    monkeypatch.setattr(spools_tab.config, "load", lambda: {"spoolman_url": NATIVE_URL, "inventory_backend": "native"})
    monkeypatch.setattr(alerts, "load", lambda: {"running_low_g": 200})

    class FakeSm:
        def __init__(self, url):
            self.url = url

        def get(self, path):
            spool = _spool(5, fid=50, remaining_g=120.0)
            return {"spool": [spool], "filament": [spool["filament"]]}[path]

    monkeypatch.setattr(spools_tab, "Spoolman", FakeSm)
    monkeypatch.setattr(reorder, "_collect_usage", lambda days: [])
    monkeypatch.setattr(reorder, "_load_orders", lambda: [])

    def _guard(fn, write=False):
        async def _handler(req):
            return JSONResponse(await fn(req, {}))
        return _handler

    page = SimpleNamespace(
        guard=_guard,
        audit=lambda req, msg: None,
    )

    app = Starlette(routes=[Route(p, h, methods=[m]) for p, h, m in spools_tab.routes(page)])
    client = TestClient(app)
    r = client.get("/spools/reorder")
    assert r.status_code == 200
    body = r.json()
    assert body["threshold_g"] == 200
    assert len(body["items"]) == 1
    assert body["items"][0]["id"] == 5


def test_strings_catalogue_and_ui_hooks():
    catalogue = json.loads((ROOT / "strings" / "en.json").read_text(encoding="utf-8"))
    expected_keys = [
        "spools_chip_reorder", "spools_reorder_title", "spools_reorder_note",
        "spools_reorder_empty_title", "spools_reorder_empty_text",
        "spools_reorder_col_burn", "spools_reorder_col_days_left",
        "spools_reorder_col_stock", "spools_reorder_col_order",
        "spools_reorder_burn_rate", "spools_reorder_burn_none",
        "spools_reorder_days_left", "spools_reorder_days_unknown",
        "spools_reorder_price", "spools_reorder_order_none",
        "recent_select_all", "recent_select_name", "recent_selection",
        "recent_selected", "recent_selected_spools", "recent_print_labels",
        "recent_print_no_spools",
    ]
    for key in expected_keys:
        assert key in catalogue, f"missing catalogue key: {key}"

    spools_js = (ROOT / "server" / "spoolwarden" / "setup_static" / "setup_spools.js").read_text(encoding="utf-8")
    assert "spools/reorder" in spools_js
    assert "paintReorder" in spools_js

    intake_js = (ROOT / "server" / "spoolwarden" / "setup_static" / "setup_intake.js").read_text(encoding="utf-8")
    assert "REC_LABEL_SIZES" in intake_js
    assert "recSizePicker" in intake_js
    assert "recSelectedSpoolIds" in intake_js

def test_shopping_consolidates_exact_stock_and_preserves_unknowns():
    spools = [_spool(1), _spool(2), _spool(3, archived=True), _spool(4, fid=20, remaining_g=600),
              _spool(5, fid=20, remaining_g=None)]
    spools[3]["comment"] = "SEALED - tag when opened"
    policies = {"10": {"unit": "g", "target": 500, "pending": 50}, "20": {"unit": "g", "target": 900},
                "90": {"name": "Out of stock", "unit": "spools", "target": 3, "pending": 1}}
    data = reorder.build_reorder_list(spools, {"running_low_g": 200}, usage_entries=[], orders=[], preferences=policies)
    products = {r["filament_id"]: r for r in data["shopping"]}
    assert set(products) == {10, 20, 90}
    assert products[10]["low_spool_ids"] == [1, 2]
    assert (products[10]["quantity"], products[10]["remaining_g"], products[10]["opened"]) == (210, 240, 2)
    assert (products[20]["quantity"], products[20]["remaining_g"], products[20]["sealed"]) == (None, None, 1)
    assert products[90]["quantity"] == 2
    plain = reorder.build_reorder_list(spools, {"running_low_g": 200}, usage_entries=[], orders=[])
    assert [(r["filament_id"], r["quantity"]) for r in plain["shopping"] if r["quantity"]] == [(10, 1)]


def test_shopping_preferences_bind_authority_and_reject_stale_edit(tmp_path, monkeypatch):
    from spoolwarden import demo, shopping_list
    from spoolwarden.inventory_identity import authority_id
    from spoolwarden.inventory_backends import NATIVE_URL

    monkeypatch.setenv("FK_STATE", str(tmp_path))
    monkeypatch.setattr(demo, "is_on", lambda: False)
    cfg = native_at(NATIVE_URL)
    first = authority_id(cfg)
    other = "http://127.0.0.1:7999"                                  # the built-in inventory moved: another dataset
    monkeypatch.setattr("spoolwarden.inventory_backends.NATIVE_URL", other)
    second = authority_id(native_at(other))
    assert first != second
    filament = _spool(1)["filament"]
    settings = dict(unit="spools", pending=2, quantity=5)
    shopping_list.save(first, filament, settings)
    assert shopping_list.policies(second) == {}
    with pytest.raises(shopping_list.RevisionConflict):
        shopping_list.save(first, filament, settings)
    shopping_list.save(first, filament, {**settings, "revision": 1, "quantity": 0})
    saved = shopping_list.policies(first)["10"]
    assert (saved["quantity"], saved["pending"], saved["revision"]) == (0, 2, 2)
    with pytest.raises(ValueError):
        shopping_list.save(first, filament, {**settings, "revision": 2, "pending": 0.5})
    with pytest.raises(ValueError):
        authority_id({**cfg, "inventory_backend": "unavailable"})


def test_shopping_from_native_inventory(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from spoolwarden.inventory_database import import_inventory
    from spoolwarden.native_inventory_service import create_app
    from spoolwarden.inventory_backends import configured_client, NATIVE_URL

    path = tmp_path / "inventory.db"
    with closing(sqlite3.connect(path)) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 4, "name": "Black", "weight": 1000}],
                         spools=[{"id": i, "filament_id": 4, "initial_weight": 1000, "remaining_weight": 100, "used_weight": 900,
                                  "archived": i == 3} for i in (1, 2, 3)])
    with TestClient(create_app(path), base_url="http://localhost") as http:
        class Client:
            def __init__(self, url):
                assert url == NATIVE_URL

            def get(self, path):
                response = http.get("/api/v1/" + path)
                response.raise_for_status()
                return response.json()

        cfg = {"spoolman_url": NATIVE_URL, "inventory_backend": "native"}
        monkeypatch.setattr(reorder, "_collect_usage", lambda days: [])
        monkeypatch.setattr(reorder, "_load_orders", lambda: [])
        row, = reorder.for_spoolman(configured_client(cfg, default=Client), {"running_low_g": 200})["shopping"]
        assert (row["filament_id"], row["quantity"], row["opened"], row["remaining_g"]) == (4, 1, 2, 200)


def test_shopping_hub_edit_export_and_cutover(tmp_path, monkeypatch):
    import csv
    import io

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    from spoolwarden.inventory_backends import NATIVE_URL
    from spoolwarden.setup_page import Refused

    monkeypatch.setenv("FK_STATE", str(tmp_path))
    cfg = {"spoolman_url": NATIVE_URL, "inventory_backend": "native"}
    monkeypatch.setattr(spools_tab.config, "load", lambda: cfg.copy())
    monkeypatch.setattr(alerts, "load", lambda: {"running_low_g": 200})
    monkeypatch.setattr(reorder, "_collect_usage", lambda days: [])
    monkeypatch.setattr(reorder, "_load_orders", lambda: [])
    spool = _spool(12, vendor="", name="=Red")

    class Client:
        def __init__(self, url):
            self.url = url

        def get(self, path):
            return {"spool": [spool], "filament/10": spool["filament"],
                    "filament": [spool["filament"], {"id": 81, "name": "Zero stock"}],
                    "filament/81": {"id": 81, "name": "Zero stock"}}[path]

    monkeypatch.setattr(spools_tab, "Spoolman", Client)
    audit = []

    async def check_code(request, body):
        if body.get("code") != "valid":
            raise Refused(403, "code required")

    def guard(fn, write=False):
        async def handler(request):
            try:
                body = await request.json() if request.method == "POST" else {}
                if write:
                    await check_code(request, body)
                response = await fn(request, body)
                return response if isinstance(response, Response) else JSONResponse(response)
            except Refused as exc:
                return JSONResponse({"error": str(exc)}, exc.status)
        return handler

    page = SimpleNamespace(guard=guard, audit=lambda req, msg: audit.append(msg),
                           _trusted_token=lambda req, body: None, _code_ok=check_code)
    app = Starlette(routes=[Route(p, h, methods=[m]) for p, h, m in spools_tab.routes(page)])
    with TestClient(app) as http:
        data = http.get("/spools/reorder").json()
        assert data["shopping"][0]["quantity"] == 1
        assert next(r for r in data["shopping"] if r["filament_id"] == 81)["sealed"] == 0
        policy = {"authority": data["authority"], "unit": "spools", "target": 5, "pending": 1, "revision": 0}
        endpoint = "/spools/reorder/10"
        assert http.post(endpoint, json=policy).status_code == 403
        policy["code"] = "valid"
        assert http.post(endpoint, json=policy).is_success
        assert http.post(endpoint, json=policy).status_code == 409
        assert http.get("/spools/export/shopping.csv").status_code == 403
        export = http.get("/spools/export/shopping.csv", headers={"X-Setup-Code": "valid"})
        assert export.is_success
        row, = list(csv.DictReader(io.StringIO(export.text)))
        assert (row["name"], row["quantity"], row["pending"]) == ("'=Red", "3", "1")
        empty_sku = next(r for r in data["shopping"] if r["filament_id"] == 81)
        assert http.post(f"/spools/reorder/{empty_sku['filament_id']}", json=policy).is_success
        updated = http.get("/spools/reorder").json()["shopping"]
        assert next(r for r in updated if r["filament_id"] == 81)["quantity"] == 4
        from spoolwarden.inventory_identity import rotate
        rotate(cfg)       # the database at the same address was replaced: the old revision no longer applies
        assert http.post(endpoint, json={**policy, "revision": 1}).status_code == 409
        assert http.get("/spools/reorder").json()["shopping"][0]["quantity"] == 1
    assert audit == ["shopping list updated for filament 10", "shopping list CSV downloaded", "shopping list updated for filament 81"]
