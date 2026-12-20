"""Per-row bulk preview, checked writes and readback over each supported inventory authority."""
from contextlib import ExitStack, closing
import sqlite3

import pytest
from starlette.testclient import TestClient

from spoolwarden import tags, tagsources
from spoolwarden.inventory import bulk
from spoolwarden.inventory_backends import NATIVE_URL, RECOVERY_LINE, configured_client, fail_closed, validate_selection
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


LOCAL = {"spoolman_url": "http://127.0.0.1:7912", "port": 9000}  # the saved address of the old inventory and one other saved value (the defaults alone are no saved settings)
# Settings of a 0.7.x Hub that ran its inventory on this machine, none naming it with a backend or a remote address.
OLD_LOCAL_SETTINGS = [
    pytest.param(dict(LOCAL), id="no-modules-map"),
    pytest.param({**LOCAL, "modules": {"server": True, "printers": True}}, id="modules-map-without-the-old-key"),
    pytest.param({**LOCAL, "modules": {"spoolman": True, "server": True}}, id="the-0.7.7-probe"),
]


@pytest.fixture
def etc(tmp_path, monkeypatch):
    """Empty settings and state folders for the callers that read and save the Hub's settings."""
    for name, value in (("ETC", tmp_path / "etc"), ("STATE", tmp_path / "state"), ("OPT", tmp_path / "opt"),
                        ("BACKUPS", tmp_path / "bk"), ("NO_SYSTEMD", "1")):
        monkeypatch.setenv("FK_" + name, str(value))
    (tmp_path / "etc").mkdir()
    (tmp_path / "state").mkdir()
    return tmp_path / "etc"


@pytest.mark.parametrize("cfg", OLD_LOCAL_SETTINGS)
def test_settings_that_name_the_old_local_inventory_are_refused_whatever_the_address(cfg):
    """The Hub's settings rule is the update preflight's: no backend with the Hub on names the old inventory, local address or not."""
    from spoolwarden import modules

    with pytest.raises(ValueError) as refused:
        validate_selection(dict(cfg))
    assert str(refused.value) == RECOVERY_LINE
    state = fail_closed(dict(cfg))
    assert state is not None and state.fix == RECOVERY_LINE
    with pytest.raises(ValueError) as refused:
        configured_client(dict(cfg))
    assert str(refused.value) == RECOVERY_LINE
    with pytest.raises(modules.ModuleError) as refused:
        modules.validate(dict(cfg))
    assert str(refused.value) == RECOVERY_LINE


def test_a_weigh_station_with_a_local_address_is_not_taken_for_the_old_inventory():
    """A Weigh Station never reads the address, so a no-backend file with the Hub off names nothing."""
    from spoolwarden import modules

    cfg = {**LOCAL, "modules": {"server": False, "station": True},
           "station": {"allow": ["192.0.2.10"]}}
    validate_selection(cfg, remote_counts=False)
    assert fail_closed(cfg) is None
    modules.validate(cfg)


@pytest.mark.parametrize("cfg", OLD_LOCAL_SETTINGS)
@pytest.mark.parametrize("mode", ["server", "all-in-one"])
def test_set_mode_never_writes_the_built_in_inventory_over_settings_that_name_the_old_inventory(cfg, mode):
    import copy
    from spoolwarden import modules

    before = copy.deepcopy(cfg)
    with pytest.raises(modules.ModuleError) as refused:
        modules.set_mode(cfg, mode, say=None)
    assert str(refused.value) == RECOVERY_LINE and cfg == before


@pytest.mark.parametrize("cfg", OLD_LOCAL_SETTINGS)
def test_choose_inventory_refuses_settings_that_name_the_old_inventory_even_after_the_modules_were_rewritten(cfg):
    import copy
    from spoolwarden import modules

    on = {"server", "printers"}
    before = copy.deepcopy(cfg)
    with pytest.raises(modules.ModuleError) as refused:
        modules.choose_inventory(cfg, on)
    assert str(refused.value) == RECOVERY_LINE and cfg == before
    rewritten = copy.deepcopy(cfg)     # what install.sh's custom path does first: the modules map replaced, the old key dropped
    rewritten["modules"] = modules.module_map(on, cfg)
    with pytest.raises(modules.ModuleError):
        modules.choose_inventory(rewritten, on, cfg)
    assert "inventory_backend" not in rewritten


def test_set_mode_and_choose_inventory_still_write_native_for_a_new_install_and_a_native_hub():
    from spoolwarden import modules

    for mode in ("server", "all-in-one"):
        cfg = modules.set_mode({}, mode, say=None)
        assert cfg["inventory_backend"] == "native" and cfg["inventory_url"] == NATIVE_URL
    fresh = {}
    modules.choose_inventory(fresh, {"server"})
    assert fresh["inventory_backend"] == "native"
    native = modules.set_mode({}, "server", say=None)
    for mode in ("all-in-one", "server", "station"):
        out = modules.set_mode(native, mode, say=None)
        assert out.get("inventory_backend") == ("native" if mode != "station" else None)
    station = {**LOCAL, "modules": {"server": False, "station": True}}      # a Weigh Station that gains the Hub
    assert modules.set_mode(station, "server", say=None)["inventory_backend"] == "native"


def test_the_setup_command_refuses_settings_that_name_the_old_inventory_and_saves_nothing(etc, capsys, monkeypatch):
    from spoolwarden import cli, config

    monkeypatch.setattr(cli, "_is_root", lambda: True)
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    config.save(dict(OLD_LOCAL_SETTINGS[2].values[0]))
    saved = config.load_raw()
    for setup in ("hub", "hub-with-weigh-station"):
        rc = cli.main(["features", "setup", setup])
        err = capsys.readouterr().err
        assert rc == 1 and RECOVERY_LINE in " ".join(err.split())
        assert config.load_raw() == saved


def test_the_console_setup_change_refuses_settings_that_name_the_old_inventory(etc):
    from spoolwarden import config
    from spoolwarden.setup_console import modes

    config.save(dict(LOCAL))
    with pytest.raises(Refused) as refused:
        modes.preview("server")
    assert str(refused.value) == RECOVERY_LINE


def test_the_helper_setup_change_refuses_settings_that_name_the_old_inventory_and_saves_nothing(etc, monkeypatch):
    from spoolwarden import config
    from spoolwarden.helper import _jobs, ops_system
    from spoolwarden.helper.protocol import Refused

    started = []
    monkeypatch.setattr(_jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(_jobs, "_start_apply", lambda checked=False: started.append(True))
    config.save(dict(OLD_LOCAL_SETTINGS[2].values[0]))
    saved = config.load_raw()
    with pytest.raises(Refused) as refused:
        ops_system._mode({"mode": "server"})
    assert str(refused.value) == RECOVERY_LINE
    assert config.load_raw() == saved and started == []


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
        with monkeypatch.context() as reserved:         # an unfinished save still has to link this tag
            reserved.setattr(bulk.mutations.save_records, "holder", lambda sm, uid: "another save")
            assert run("tag", second, True)[0]["status"] == "unavailable"
            assert not tags.stored(get(None, "spool/4"))
        scan["age_seconds"] = tagsources.TAG_FRESH + 1
        assert run("tag", second, True)[0]["status"] == "unavailable"
        assert not tags.stored(get(None, "spool/4"))
        rotate(cfg)
        with pytest.raises(Refused):
            run("empty", preview, True)
