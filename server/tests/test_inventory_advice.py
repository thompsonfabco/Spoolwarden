"""Advisory eligibility, exact and approved substitutions, scoped stock and selectable authorities."""
from contextlib import closing
import json
import sqlite3

import pytest
from starlette.testclient import TestClient

from spoolwarden.inventory import advice
from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_identity import authority_id, rotate
from spoolwarden.inventory_database import import_inventory
from spoolwarden.native_inventory_service import create_app
from spoolwarden.setup_console import inventory_advice_tab
from spoolwarden.setup_page import Refused
from spoolwarden.spoolman import Spoolman


def product(fid, material="PLA", color="343434"):
    return {"id": fid, "name": f"Product {fid}", "material": material, "color_hex": color,
            "extra": {"nozzle_range": json.dumps("190-230")}}


def spool(sid, fid, mass, **kwargs):
    return {"id": sid, "filament": {"id": fid}, "remaining_weight": mass, **kwargs}


def test_rank_uses_only_net_known_stock_and_requires_an_explicit_manual_swap():
    from spoolwarden.inventory.queries import SEALED_COMMENT
    products = {1: product(1)}
    stock = [spool(1, 1, 310, comment=SEALED_COMMENT), spool(2, 1, 300), spool(3, 1, None),
             spool(4, 1, 200), spool(5, 1, 150)]
    req = {"filament_id": 1, "grams": 250}
    ranked = advice.recommend(stock, products, {}, req, commitments={1: 20, 4: 50})
    assert [(s["id"], s["usable_g"]) for s in ranked["eligible"]] == [(2, 300), (1, 290)]
    assert ranked["basis"] == "net_other_commitments"
    assert ranked["excluded"][0]["reason"] == "unknown_mass"
    assert not advice.recommend(stock[3:], products, {}, req, commitments={4: 50})["manual_swap"]
    result = advice.recommend(stock[3:], products, {}, {**req, "manual_swap": True}, commitments={4: 50})
    assert result["combined_g"] == 300 and [r["usable_g"] for r in result["manual_swap"]] == [150, 150]


@pytest.mark.parametrize("backend", ["native"])      # the old backend is refused now: its twin case is the recovery-line test of NI-4
def test_selected_authority_equivalence_and_cutover(tmp_path, monkeypatch, backend):
    from contextlib import ExitStack
    cfg = {"inventory_backend": backend, "spoolman_url": NATIVE_URL if backend == "native" else "http://stock.test"}
    products = [product(1), product(2), product(3, "PETG"), product(4, "PLA-CF")]
    vendor = {"id": 1, "name": "Example"}
    products = [{**f, "vendor": vendor} for f in products]
    stock = [spool(8, 1, 200, lot_nr="LOT-17"), spool(9, 2, 400), spool(10, 4, 400)]
    with ExitStack() as stack:
        if backend == "native":
            dbfile = tmp_path / "inventory.db"
            with closing(sqlite3.connect(dbfile)) as db:
                import_inventory(db, vendors=[vendor], filaments=products,
                                 spools=[{k: v for k, v in {**s, "filament_id": s["filament"]["id"]}.items()
                                          if k != "filament"} for s in stock])
            http = stack.enter_context(TestClient(create_app(dbfile), base_url="http://localhost"))
            def fetch(sm, route):
                response = http.get("/api/v1/" + route)
                response.raise_for_status()
                return response.json()
        else:
            def fetch(sm, route):
                return {"filament": products, "spool": [{**s, "filament": next(f for f in products if f["id"] == s["filament"]["id"])}
                                                       for s in stock] + [spool(7, 2, 1000, project_id="private")]}[route.split("?")[0]]
        monkeypatch.setattr(Spoolman, "get", fetch)
        def call(action, body):
            return inventory_advice_tab.perform(action, body, cfg)
        state = call("list", {})
        origin = state["authority"]
        sample = {"authority": origin, "spool_id": 8, "line": "Standard", "construction": "cardboard", "revision": "A"}
        assert {row["id"] for row in call("samples", {"authority": origin})["spools"]} == {8, 9, 10}
        assert call("weigh_empty", {**sample, "confirmed_empty": True, "measured_g": 170, "uncertainty_g": 1})["samples"] == 1
        assert call("tare", sample)["suggested_g"] is None
        review = {"authority": origin, "filament_id": 1, "entry": "first", "adhesion": 4, "stringing": 3, "dimensions": 5,
                  "quality": 4, "nozzle_mm": 0.4, "printer": "A", "preset": "Basic r2", "conditions": "dry"}
        call("rate", review)
        assert call("rate", review)["groups"][0]["count"] == 1
        assert len(call("rate", {**review, "entry": "next", "nozzle_mm": 0.6})["groups"]) == 2
        assert call("ratings", {**review, "filament_id": 2}) == {"groups": []}
        alert = {"authority": origin, "revision": 0, "scope": "product", "source": "Vendor bulletin",
                 "lot": "LOT-17", "filament_id": 1, "date": "2026-11-29"}
        notice = call("notice", alert)
        assert notice["rules"][0]["matches"] == [{"id": 8, "status": "confirmed"}]
        assert call("notice", {**alert, "lot": "LOT-1", "revision": 1})["rules"][1]["matches"] == []
        possible = call("notice", {**alert, "filament_id": 2, "revision": 2})
        assert possible["rules"][2]["matches"] == [{"id": 9, "status": "potential"}]
        changed = call("notice", {"authority": origin, "revision": 3, "resolve": possible["rules"][2]["id"],
                                  "resolution": "Supplier cleared the lot."})
        assert changed["rules"][2]["matches"] == [] and changed["rules"][2]["resolution"]
        body = {"authority": origin, "revision": 0, "name": "Black PLA", "ids": [1, 2], "hardened": False,
                "color_delta": 0, "nozzle_min_mm": 0.4}
        with pytest.raises(Refused):
            call("review", {**body, "ids": [1, 3]})
        call("review", body)
        request = {"authority": origin, "filament_id": 1, "grams": 250, "temperature_c": 205,
                   "nozzle_mm": 0.4, "hardened": False}
        assert [(r["id"], r["match"]) for r in call("rank", request)["eligible"]] == [(9, "approved")]
        assert not call("rank", {**request, "nozzle_mm": None})["eligible"]
        assert not call("rank", {**request, "temperature_c": None})["eligible"]
        coverage = call("coverage", {"authority": origin, "tools": [{**request, "part_g": 250,
                        "purge_per_copy_g": 0, "fixed_purge_g": 0, "support_per_copy_g": 0, "profile_confirmed": True}]})
        colors = call("palette", {"authority": origin, "material": "PLA"})
        assert {sp["id"] for group in colors["palette"] for sp in group["spools"]} == {8, 9}
        assert coverage["copies"] == 1
        assert coverage["tools"][0]["allocation"] == [{"id": 9, "grams": 400, "match": "approved"}]
        cf = call("rank", {**request, "filament_id": 4})
        assert not cf["eligible"] and cf["excluded"][0]["reason"] == "hardened_nozzle_required"
        def replace_stock_during_history(*args, **kwargs):
            rotate(cfg, origin)
            return {}, "2025-11-01"

        with monkeypatch.context() as view:
            view.setattr(inventory_advice_tab.enterprise, "is_enabled", lambda: False)
            view.setattr(inventory_advice_tab.stock_views, "recent_uses", replace_stock_during_history)
            with pytest.raises(Refused) as changed:
                call("history", {"authority": origin})
            assert changed.value.status == 409
        assert authority_id(cfg) != origin
        with pytest.raises(Refused):
            call("rank", request)
        assert not call("list", {})["groups"]

def test_coverage_allocates_distinct_tools_fixed_purge_and_margins():
    products = {1: product(1), 2: product(2, "PETG")}
    stock = [spool(1, 1, 500), spool(2, 2, 100)]
    common = {"fixed_purge_g": 0, "purge_per_copy_g": 0, "support_per_copy_g": 0, "profile_confirmed": True}
    tools = [{**common, "filament_id": 1, "part_g": 100}, {**common, "filament_id": 2, "part_g": 30}]
    assert advice.coverage(stock, products, {}, {"tools": tools})["copies"] == 3
    tools[1].update(fixed_purge_g=10, purge_per_copy_g=10)
    assert advice.coverage(stock, products, {}, {"tools": tools})["copies"] == 2
    assert advice.coverage(stock, products, {}, {"tools": tools, "margin_pct": 20})["copies"] == 1
    tools[1].update(filament_id=1)
    result = advice.coverage(stock, products, {}, {"tools": tools})
    assert result["copies"] is None and "overlapping_allocation" in result["tools"][0]["issues"]


def test_coverage_distinguishes_slot_geometry_profile_and_unknown_purge():
    products = {1: {**product(1), "diameter": 1.75, "density": 1.24}}
    stock = [spool(1, 1, 100, location="Workshop – AMS A1")]
    req = {"filament_id": 1, "part_mm": 1000, "support_per_copy_g": 0, "require_loaded": True, "slot": "T0"}
    row = advice.coverage(stock, products, {}, {"tools": [req]})["tools"][0]
    assert {"unknown_purge", "missing_profile", "stale_slot"}.issubset(row["issues"])
    assert 2.98 < row["part_g"] < 2.99
    req.update(purge_per_copy_g=0, fixed_purge_g=0, profile_confirmed=True)
    assert advice.coverage(stock, products, {}, {"tools": [req]}, loaded={1: "T0"})["copies"] == 33
    products[1]["diameter"] = 0
    row = advice.coverage(stock, products, {}, {"tools": [req]})["tools"][0]
    assert "unknown_geometry" in row["issues"] and row["copies"] is None
    with pytest.raises(ValueError):
        advice.coverage(stock, products, {}, {"tools": [{**req, "part_mm": 0}]})

def test_stock_age_exclusions_recent_usage_and_recorded_palette():
    from datetime import datetime, timezone
    from spoolwarden.inventory import stock_views
    from spoolwarden.inventory.queries import SEALED_COMMENT
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    stock = [spool(1, 1, 1000, registered="2026-11-25T00:00:00Z", used_weight=0, comment=SEALED_COMMENT),
             spool(2, 2, 150, registered="2025-01-01T00:00:00Z"), spool(3, 3, 200)]
    for row in stock:
        row["filament"].update(material="PLA", finish="Satin")
    stock[0]["filament"]["multi_color_hexes"] = "ff00ff,22446680"
    used = {2: "2026-05-01T00:00:00+00:00"}
    result = stock_views.stock_history(stock, used, "2025-11-01", days=180, now=now)
    assert [(r["source"], r["status"]) for r in result["age"]] == [
        ("never_used", "recent"), ("usage", "idle"), ("unknown", "unknown")]
    assert result["recent"] == [{"filament_id": 2, "at": used[2]}]
    assert len(stock_views.stock_history(stock, used, "2025-11-01", days=180, excluded=[2], now=now)["age"]) == 2
    assert stock_views.stock_history(stock, used, "2025-11-01", days=180, scoped=True, now=now)["age"][1]["status"] == "unknown"
    colors = stock_views.palette(stock, {"material": "pla", "finish": "satin"})
    assert colors[0]["colors"] == ["FF00FF", "22446680"]
    assert colors[1]["colors"] == [None] and len(colors[1]["spools"]) == 2
    assert stock_views.palette(stock, {"location": "unrelated"}) == []

def test_storage_suggestions_obey_saved_rules_capacity_and_explicit_preference():
    from spoolwarden import placement, storage
    st = storage.Storage([
        storage.Location("Full", fill=storage.ANY, limit=1), storage.Location("Closed", fill=storage.NONE),
        storage.Location("Rack", fill=storage.ANY), storage.Location("Bin", fill=storage.ANY, limit=3),
        storage.Location("Oversize", overflow=True, default_overflow=True)])
    stock = [{**spool(i, 1, 100), "filament": product(1), "location": place} for i, place in [(1, "Full"), (2, "Bin")]]
    result = placement.suggestions(st, stock, "PLA")
    assert [r["target"] for r in result] == ["Bin", "Rack", "Oversize"]
    assert result[0]["free"] == 2 and result[0]["same_material"] == 1 and result[1]["free"] is None
    assert placement.suggestions(st, stock, "PLA", "Rack")[0]["target"] == "Rack"

def test_empty_spool_samples_quarantine_outliers_and_preserve_stock():
    from spoolwarden.inventory import observations
    spool = {"filament": {"vendor": {"id": 7, "name": "Acme"}}, "remaining_weight": 45}
    context = {"line": "Roll", "construction": "flat cardboard", "revision": "A", "confirmed_empty": True}
    for sid, grams, uncertainty in [(1, 99, 1), (2, 100, 1), (3, 101, 1), (4, 340, 1), (5, 102, 30)]:
        row = {**spool, "id": sid}
        result = observations.tare("first", row, {**context, "measured_g": grams, "uncertainty_g": uncertainty}, add=True)
        assert row["remaining_weight"] == 45
    assert result == {"samples": 5, "accepted": 3, "quarantined": 2, "suggested_g": 100,
                      "min_g": 99, "max_g": 101, "scale_uncertainty_g": 1}
    assert observations.tare("second", row, context)["samples"] == 0
    assert observations.tare("first", row, {**context, "revision": "B"})["samples"] == 0
    with pytest.raises(ValueError):
        observations.tare("first", row, {**context, "measured_g": 100, "uncertainty_g": 1}, add=True)
    with pytest.raises(ValueError):
        observations.tare("first", row, {**context, "confirmed_empty": False, "measured_g": 100, "uncertainty_g": 1}, add=True)


def test_recent_stock_uses_exact_scoped_occurrences_and_confirmed_reversals(monkeypatch):
    from datetime import datetime, timezone
    from spoolwarden import audit_read, events
    from spoolwarden.inventory import stock_views

    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    birth = "2025-01-01T00:00:00Z"
    stock = [{"id": sid, "registered": birth, "filament": {"id": sid}, "last_used": "2026-12-05T00:00:00Z"}
             for sid in (1, 2, 3, 4)]
    proof = audit_read.caller("user", "example-session")
    decision = audit_read.decide(None, caller=proof)
    rows = []

    def append(kind, sid, entry, **overrides):
        data = {"spool": str(sid), "spool_registered": birth, "inventory_authority": "current",
                "printer": "p1", "entry": entry, "grams": "12", **overrides}
        rows.append({"id": 1001 + len(rows), "at": "2026-12-04T23:59:00Z", "kind": kind,
                     "subject": {"type": "printer", "id": data["printer"]}, "data": data})

    original = datetime(2026, 6, 1, tzinfo=timezone.utc)
    append("usage.recorded", 1, "earlier", ended=str(original.timestamp()))
    append("usage.recorded", 1, "later", ended="2026-12-02T00:00:00Z")
    append("usage.recorded", 2, "later", ended="2026-12-03T00:00:00Z")
    append("usage.undone", 1, "earlier", inventory_authority="old")
    append("usage.undone", 1, "earlier", spool_registered="different")
    append("usage.undone", 1, "earlier", printer="p2")
    append("usage.undone", 1, "later")
    append("usage.recorded", 1, "later", ended="2026-12-02T00:00:00Z")
    append("usage.recorded", 3, "early", ended="2024-01-01T00:00:00Z")
    append("usage.recorded", 3, "missing")
    append("usage.recorded", 3, "infinite", ended="Infinity")
    append("usage.recorded", 3, "ambiguous", spool_registered=None, ended="2026-12-03T00:00:00Z")
    append("usage.recorded", 3, "conflict", ended="2026-12-02T00:00:00Z")
    append("usage.recorded", 3, "conflict", ended="2026-12-03T00:00:00Z")
    append("usage.recorded", 4, "outside-high-water", ended="2026-12-03T00:00:00Z")
    high = rows[-2]["id"]

    class ScopedStore:
        def workshop_access(self, audit, *, inventory):
            from contextlib import nullcontext
            return nullcontext()

        def workshop_rows(self, rows, audit, high, *, inventory=False):
            assert audit is decision
            return rows

        def last_id(self):
            return high

        def read(self, cursor, limit, kinds, *, subject, activity, include_undo, audit):
            assert audit is decision and subject == "printer" and activity and include_undo
            assert set(kinds) == {"usage.recorded", "usage.undone"}
            if cursor == 0:
                return {"events": [], "next": 1000}
            assert cursor == 1000
            return {"events": rows, "next": rows[-1]["id"]}

    monkeypatch.setattr(events, "PgEventStore", ScopedStore)
    monkeypatch.setattr(events, "store", ScopedStore)
    monkeypatch.setattr(events, "_is_root", lambda: False)
    monkeypatch.setattr(stock_views.analytics, "_collect_entries", lambda *a, **kw: pytest.fail("unscoped read"))
    uses, earliest = stock_views.recent_uses(stock, "current", now=now, decision=decision)
    assert uses == {1: original.isoformat(timespec="microseconds"), 2: "2026-12-03T00:00:00.000000+00:00"}
    summary = stock_views.stock_history(stock, uses, earliest, days=180, now=now, scoped=True)
    assert [row["filament_id"] for row in summary["recent"]] == [2, 1]
    assert [row["status"] for row in summary["age"]] == ["unknown", "recent", "unknown", "unknown"]
    monkeypatch.setattr(events, "_is_root", lambda: True)
    with pytest.raises(PermissionError):
        stock_views.recent_uses(stock, "current", decision=decision, now=now)
