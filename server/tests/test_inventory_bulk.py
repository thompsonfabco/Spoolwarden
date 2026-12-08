"""Per-row bulk preview, checked writes and readback over each supported inventory authority."""
from contextlib import ExitStack, closing
import sqlite3

import pytest
from starlette.testclient import TestClient

from spoolwarden import tags, tagsources
from spoolwarden.inventory import bulk
from spoolwarden.inventory_backends import NATIVE_URL, RECOVERY_LINE, validate_selection
from spoolwarden.inventory_database import import_inventory
from spoolwarden.inventory_identity import authority_id, rotate
from spoolwarden.native_inventory_service import create_app
from spoolwarden.setup_page import Refused
from spoolwarden.inventory_client import InventoryClient


OLD_INVENTORY = {"inventory_backend": "spoolman", "spoolman_url": "http://stock.test"}    # the settings of a 0.7.x Hub on the old inventory, at a remote address


def test_a_spoolman_backend_is_refused_with_the_recovery_line():
    """0.8 runs only its own inventory: a settings file that still names a Spoolman backend is refused up front."""
    with pytest.raises(ValueError) as refused:
        validate_selection(dict(OLD_INVENTORY))
    assert str(refused.value) == RECOVERY_LINE


def test_a_settings_file_with_no_backend_key_is_taken_as_the_old_inventory_and_refused_with_the_recovery_line():
    """A 0.7.x Hub without the key was on the old inventory: `_selected` says so, and a remote address is refused."""
    from spoolwarden import modules
    from spoolwarden.inventory_backends import _selected

    cfg = modules.set_mode({}, "server", say=None)
    del cfg["inventory_backend"]
    cfg.update({k: v for k, v in OLD_INVENTORY.items() if k != "inventory_backend"})
    assert _selected(cfg) == OLD_INVENTORY["inventory_backend"]
    with pytest.raises(ValueError) as refused:
        validate_selection(cfg)
    assert str(refused.value) == RECOVERY_LINE


def test_a_fresh_install_writes_native_settings_that_are_never_refused():
    """The first settings of a new Hub (install.sh calls `modules.set_mode` on an empty file) name the built-in inventory."""
    from spoolwarden import modules
    from spoolwarden.inventory_backends import _selected

    for mode in ("server", "all-in-one"):
        cfg = modules.set_mode({}, mode, say=None)
        assert cfg["inventory_backend"] == "native" and cfg["inventory_url"] == NATIVE_URL
        assert _selected(cfg) == "native"
        validate_selection(cfg)


def test_reviewed_changes_check_each_record_and_reconcile_replay(tmp_path, monkeypatch):
    cfg = {"inventory_backend": "native", "spoolman_url": NATIVE_URL}
    filament = {"id": 1, "name": "PLA", "material": "PLA", "weight": 400}
    rows = [{"id": i, "filament": filament, "initial_weight": 400, "used_weight": 20, "location": "Box",
             "registered": "2026-01-01T00:00:00Z", "extra": {}, **({"project_id": "private"} if i == 2 else {})}
            for i in (1, 2, 3, 4)]
    writes = []
    with ExitStack() as stack:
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
        monkeypatch.setattr(InventoryClient, "get", get)
        monkeypatch.setattr(InventoryClient, "patch", patch)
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
