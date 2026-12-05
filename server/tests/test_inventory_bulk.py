"""Per-row bulk preview, checked writes and readback over each supported inventory authority."""
from contextlib import ExitStack, closing
import copy
import sqlite3

import pytest
from starlette.testclient import TestClient

from filament_kit import tags, tagsources
from filament_kit.inventory import bulk
from filament_kit.inventory_backends import NATIVE_URL
from filament_kit.inventory_database import import_inventory
from filament_kit.inventory_identity import authority_id, rotate
from filament_kit.native_inventory_service import create_app
from filament_kit.setup_page import Refused
from filament_kit.spoolman import Spoolman


@pytest.mark.parametrize("backend", ["spoolman", "native"])
def test_reviewed_changes_check_each_record_and_reconcile_replay(tmp_path, monkeypatch, backend):
    cfg = {"inventory_backend": backend, "spoolman_url": NATIVE_URL if backend == "native" else "http://stock.test"}
    filament = {"id": 1, "name": "PLA", "material": "PLA", "weight": 400}
    rows = [{"id": i, "filament": filament, "initial_weight": 400, "used_weight": 20, "location": "Box",
             "registered": "2026-01-01T00:00:00Z", "extra": {}, **({"project_id": "private"} if i == 2 else {})}
            for i in (1, 2, 3, 4)]
    writes = []
    with ExitStack() as stack:
        if backend == "native":
            path = tmp_path / "stock.sqlite"
            with closing(sqlite3.connect(path)) as db:
                import_inventory(db, vendors=[], filaments=[filament], spools=rows)
            http = stack.enter_context(TestClient(create_app(path), base_url="http://localhost"))
            def get(sm, route):
                reply = http.get("/api/v1/" + route)
                reply.raise_for_status()
                return reply.json()
            def patch(sm, route, body):
                writes.append(route)
                reply = http.patch("/api/v1/" + route, json=body)
                reply.raise_for_status()
                return reply.json()
        else:
            def get(sm, route):
                if route.startswith("spool?") or route == "spool":
                    return copy.deepcopy(rows)
                return copy.deepcopy(next(s for s in rows if s["id"] == int(route.split("/")[1])))
            def patch(sm, route, body):
                writes.append(route)
                row = next(s for s in rows if s["id"] == int(route.split("/")[1]))
                row.update(body)
                return copy.deepcopy(row)
        monkeypatch.setattr(Spoolman, "get", get)
        monkeypatch.setattr(Spoolman, "patch", patch)
        authority = authority_id(cfg)
        def run(operation, items, apply=False):
            return bulk.perform({"operation": operation, "authority": authority, "items": items}, apply, cfg)["items"]
        preview = run("empty", [{"id": i} for i in (1, 2, 3)])
        assert [r["status"] for r in preview] == ["eligible", "unavailable", "eligible"]
        patch(None, "spool/3", {"location": "Bench"})
        receipt = run("empty", preview, True)
        assert [r["status"] for r in receipt] == ["confirmed", "unavailable", "unavailable"]
        assert run("empty", [preview[0]], True)[0]["status"] == "current"
        assert writes.count("spool/1") == 1 and get(None, "spool/1")["archived"]
        assert "spool/2" not in writes
        scan = {"nfc_id": "AABBCCDD", "reader": "station", "age_seconds": 1}
        monkeypatch.setattr(tagsources, "latest", lambda cfg: scan)
        tagged = run("tag", [{"id": 3}])
        assert tagged[0]["status"] == "eligible" and tagged[0]["after"]["reader"] == "station"
        assert run("tag", tagged, True)[0]["status"] == "confirmed"
        assert run("tag", tagged, True)[0]["status"] == "current"
        assert not get(None, "spool/3").get("first_used")
        assert run("tag", [{"id": 4}])[0]["status"] == "unavailable"
        scan["nfc_id"] = "01020304"
        second = run("tag", [{"id": 4}])
        scan["age_seconds"] = tagsources.TAG_FRESH + 1
        assert run("tag", second, True)[0]["status"] == "unavailable"
        assert not tags.stored(get(None, "spool/4"))
        rotate(cfg)
        with pytest.raises(Refused):
            run("empty", preview, True)
