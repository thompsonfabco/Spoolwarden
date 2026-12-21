"""Disposable configured Hub shared by request-level tests and browser audits."""
from __future__ import annotations

import json
import shutil

import httpx
import pytest

from spoolwarden import api, config, intake_history, library, modules, pairing, reader_tokens, setup_code
from spoolwarden.bridge import registry
from spoolwarden.helper import _jobs as helper_jobs
from spoolwarden.inventory_client import InventoryClient

import test_builds as TB
import test_generate as TG
from test_setup_page import CODE, FakeManager, Helper


# Example intake record used to populate Recent activity and its browser assertions.
ITEM = {"vendor": "Polymaker", "name": "PolyTerra PLA Charcoal Black", "material": "PLA", "color_hex": "2B2B2E",
        "net": 1000, "tare": 200, "density": 1.24, "count": 1, "nozzle": 220, "bed": 55, "sealed": False}


@pytest.fixture
def hub_app(tmp_path, monkeypatch, spoolman_url):
    """The Hub page's app with a throwaway config and example data in each section; yields (app, the server's port
    holder): the page answers only the Host names that holder gives."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setattr(shutil, "chown", lambda *a, **k: None)
    monkeypatch.setattr(helper_jobs, "_start_apply", lambda checked=False: None)
    monkeypatch.setattr(library, "load", lambda: TG.make_lib())
    cfg = config.load()
    cfg["modules"] = {n: n in modules.MODES["server"] for n in modules.MODULES}
    cfg["modules"].update(printers=True, klipper=True)
    cfg["web"] = {**cfg["web"], "lan": ["127.0.0.0/8"]}
    cfg["server_name"] = "Workshop hub"
    cfg.update(inventory_backend="native", spoolman_url=spoolman_url)   # the fake answers as the built-in inventory (conftest.spoolman_url)
    config.save(cfg)
    setup_code.write(CODE)
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    with httpx.Client() as c:
        vendor = c.post(spoolman_url + "/api/v1/vendor", json={"name": "Polymaker"}).json()["id"]
        f = c.post(spoolman_url + "/api/v1/filament", json={"vendor_id": vendor, "name": "PolyTerra PLA Charcoal Black",
                   "material": "PLA", "color_hex": "2B2B2E", "density": 1.24, "diameter": 1.75, "weight": 1000,
                   "spool_weight": 200}).json()
        c.post(spoolman_url + "/api/v1/spool", json={"filament_id": f["id"], "location": "Rack 1", "remaining_weight": 620})
    pairing.make_cert("workshop-hub", ["192.0.2.5"], config.paths().etc)      # else Overview names the missing file's path
    # printers: one Bambu, one Klipper
    registry.upsert(registry.Printer("00M00A000000001", "Workshop X1", "X1C", "192.0.2.40", "12345678", True))
    registry.add_klipper("Garage Voron", "voron.example.com", 7125)
    # devices and Tag Readers
    TB.pair("a")
    store = reader_tokens.TokenStore()
    store.issue("Tag Reader for Workshop X1")
    store.issue("Tag Reader for Garage Voron")
    # a record in Recently added
    intake_history.stash_read("r1", [b"\xff\xd8\xff\xe0" + b"z" * 80], {"items": [ITEM]}, "", None)
    intake_history.record_save([{"values": dict(ITEM), "spool_ids": [187], "filament_id": 3}], source="phone", read_id="r1")
    # slicer presets: a first build the PC has installed, then a rebuild with an update waiting
    fake = TB.FakeSm(json.loads(json.dumps(TB.SUNLU)))
    from test_presets_updates import _first_install, _rebuild
    _first_install(fake)
    _rebuild(fake, 1.31, TG.NOW + 1)
    # written last: the Hub refuses an upload from a PC that is not paired, so "a" stays paired until it has uploaded
    pairing._write("devices.json", [
        {"id": "d1", "name": "Kitchen phone", "hash": "0" * 64, "paired": 1.0, "last_seen": 1.0, "expires": 0, "claimed": 1.0},
        {"id": "d2", "name": "Garage tablet", "hash": "1" * 64, "paired": 1.0, "last_seen": 1.0, "expires": 0, "claimed": 1.0}])

    port = [0]
    yield (api.create_app(InventoryClient(spoolman_url), printers=FakeManager(), camera_hub=object(), mapper=object(),
                          enabled_modules=modules.enabled(config.load()),
                          setup={"helper": Helper(), "hosts": lambda: {"127.0.0.1", f"127.0.0.1:{port[0]}"}}), port)
