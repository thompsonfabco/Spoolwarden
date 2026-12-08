"""One rule for "these settings name the old inventory": every user of it gives the same answer on one shared table of
settings (tests/old_inventory_cases.json, which tests/test_update_migration.py also runs through the update preflight),
and a saved 0.7.x file read back through `config.load` is never taken for native."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, inventory_migration, modules, update_migration
from spoolwarden import inventory_backends as ib
from spoolwarden.cli import modules_menu
from spoolwarden.inventory_backends import NATIVE_URL, RECOVERY_LINE

TABLE = json.loads((Path(__file__).resolve().parents[2] / "tests" / "old_inventory_cases.json").read_text(encoding="utf-8"))  # the shared cases
CASES = [pytest.param(c["cfg"], c["names"], id=c["id"]) for c in TABLE]  # (saved settings, whether they name the old inventory)
OLD, KEY, LOCAL, REMOTE = "spoolman", "spoolman_url", "http://127.0.0.1:7912", "http://192.0.2.50:7912"  # the old backend and address key; its local address and one on another machine
rule, rule_um = ib.names_spoolman, update_migration.names_spoolman  # the one rule, and the update's entry to it
OLD_FILES = [  # saved 0.7.x files: local address, remote address, and a pre-modules file (no `modules` key)
    pytest.param({KEY: LOCAL, "modules": {"server": True, "printers": True}}, id="local"),
    pytest.param({KEY: REMOTE, "modules": {"server": True, "printers": True}}, id="remote"),
    pytest.param({KEY: LOCAL, "port": 9000}, id="pre-modules"),
    pytest.param({KEY: LOCAL}, id="pre-modules-defaults-only"),
    pytest.param({"server_name": "hub", KEY: LOCAL}, id="pre-modules-defaults-only-name"),
    pytest.param({"server_name": "hub", KEY: LOCAL, "printers": []}, id="pre-modules-defaults-only-printers"),
]


@pytest.fixture(autouse=True)
def _no_systemd(monkeypatch):
    """`fail_closed` asks systemd about the units of a native Hub; nothing here has any."""
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")


def _fake_client(url, timeout=None):
    return SimpleNamespace(url=url)


@pytest.mark.parametrize("cfg,names", CASES)
def test_every_user_of_the_rule_gives_the_same_answer_on_the_shared_table(cfg, names):
    cfg = copy.deepcopy(cfg)
    before = copy.deepcopy(cfg)  # the settings as saved: the refusals must leave them as they are
    assert rule(cfg) is names
    assert rule_um(cfg) is names
    on_here = cfg.get(KEY) == LOCAL and "server" in modules.enabled(cfg)
    assert inventory_migration.eligible(cfg) is (names and on_here)
    state = ib.fail_closed(cfg)
    assert (state is not None and state.case == f"{OLD}_config") is names
    if names:
        assert state.fix == RECOVERY_LINE
        with pytest.raises(ValueError) as refused:
            ib.validate_selection(cfg)
        assert str(refused.value) == RECOVERY_LINE
        with pytest.raises(modules.ModuleError) as refused:
            modules.validate(cfg)
        assert str(refused.value) == RECOVERY_LINE
        if KEY in cfg:
            with pytest.raises(ValueError) as refused:
                ib.configured_client(cfg, default=_fake_client)
            assert str(refused.value) == RECOVERY_LINE
        for mode in ("server", "all-in-one"):
            with pytest.raises(modules.ModuleError) as refused:
                modules.set_mode(cfg, mode, say=None)
            assert str(refused.value) == RECOVERY_LINE
        with pytest.raises(modules.ModuleError) as refused:
            modules.choose_inventory(cfg, {"server", "printers"})
        assert str(refused.value) == RECOVERY_LINE
        assert cfg == before                                                  # nothing was written over the settings
    else:
        ib.validate_selection(cfg)
        try:
            modules.validate(cfg)
        except modules.ModuleError as other:
            assert str(other) != RECOVERY_LINE
        if KEY in cfg:
            assert ib.configured_client(cfg, default=_fake_client).url == cfg[KEY]
        assert modules.set_mode(cfg, "server", say=None)["inventory_backend"] == "native"


@pytest.mark.parametrize("raw", OLD_FILES)
def test_a_loaded_0_7_file_is_never_read_as_native(raw):
    """`config.load` merges the defaults in: they must not hand a 0.7.x file the native backend, whatever its address."""
    assert "inventory_backend" not in config.DEFAULTS
    config.save(copy.deepcopy(raw))
    loaded = config.load()
    assert loaded.get("inventory_backend") is None
    assert rule(loaded) and rule(config.load_raw())
    state = ib.fail_closed(loaded)
    assert state is not None and state.case == f"{OLD}_config" and state.fix == RECOVERY_LINE
    with pytest.raises(ValueError) as refused:
        ib.configured_client(loaded, default=_fake_client)
    assert str(refused.value) == RECOVERY_LINE
    with pytest.raises(ValueError):
        ib.validate_selection(loaded)
    with pytest.raises(modules.ModuleError) as refused:
        modules.validate(loaded)
    assert str(refused.value) == RECOVERY_LINE
    with pytest.raises(modules.ModuleError):
        modules.set_mode(loaded, "server", say=None)
    with pytest.raises(modules.ModuleError):
        modules.choose_inventory(loaded, {"server"})
    assert rule_um(config.load_raw())


@pytest.mark.parametrize("raw", OLD_FILES)
def test_the_modules_menu_refuses_to_change_a_hub_that_names(raw):
    """Every change the Features menu makes goes through `_change_module`: it answers the recovery line, settings untouched."""
    config.save(copy.deepcopy(raw))
    loaded = config.load()
    before = copy.deepcopy(loaded)
    for name, want in (("printers", False), ("presets", False), ("updates", True)):
        assert modules_menu._change_module(loaded, name, want) == RECOVERY_LINE
        assert loaded == before
    chosen = modules_menu._with_modules(loaded, modules.enabled(loaded) | {"server"})
    assert "inventory_backend" not in chosen                                  # never rewritten to the built-in inventory
    with pytest.raises(modules.ModuleError) as refused:
        modules.validate(chosen)
    assert str(refused.value) == RECOVERY_LINE


@pytest.mark.parametrize("saved", [None, {}], ids=["no-file", "empty-file"])
def test_a_loaded_new_install_is_not_taken_for_spoolman(saved):
    """`config.load` of no file, or of an empty file, is the defaults alone: a new install, whatever the defaults hold."""
    if saved is not None:
        config.save(saved)
    loaded = config.load()
    assert not rule(loaded) and not rule(config.load_raw())
    assert ib.fail_closed(loaded) is None
    assert ib.configured_client(loaded, default=_fake_client).url == loaded[KEY]


def test_a_new_install_and_a_native_hub_are_not_refused():
    for mode in ("server", "all-in-one"):
        fresh = modules.set_mode({}, mode, say=None)
        assert fresh["inventory_backend"] == "native" and fresh[KEY] == NATIVE_URL
        assert not rule(fresh) and ib.fail_closed(fresh) is None
        modules.validate(fresh)
        assert modules.set_mode(fresh, "server", say=None)["inventory_backend"] == "native"
    on = modules_menu._with_modules(modules.set_mode({}, "server", say=None), {"server"})
    assert on["inventory_backend"] == "native"
    station = modules.set_mode({KEY: REMOTE, "modules": {"server": False, "station": True}}, "server", say=None)
    assert station["inventory_backend"] == "native"                           # a Weigh Station that gains the Hub


def test_a_pre_modules_file_offers_the_managed_source(tmp_path, monkeypatch):
    """B1: a file from before modules is the Hub's own old inventory: eligible, and the console offers its managed source."""
    marker = tmp_path / ".installed"
    marker.write_text("")
    monkeypatch.setattr(inventory_migration, "SOURCE_MARKER", marker)
    raw = {KEY: LOCAL, "port": 9000}
    assert inventory_migration.eligible(raw)
    assert [s.kind for s in inventory_migration.sources(raw)][0] == "managed"
    native = modules.set_mode({}, "server", say=None)
    assert not inventory_migration.eligible(native)
    assert "managed" not in [s.kind for s in inventory_migration.sources(native)]
