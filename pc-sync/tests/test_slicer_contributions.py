from dataclasses import replace

import pytest

from sw_sync.sync_slicers import build_adapter_registry, get_adapter


def extra():
    return replace(get_adapter("prusa"), key="extra", tree_name="extra", native=None,
                   live_kind="extra_live", system_kind="extra_system",
                   server_live_hash_key="extra_live_hash", server_system_hash_key="extra_system_hash",
                   server_target_key="extra_target")


def test_extra_adapter_is_isolated():
    adapter = extra()
    registry = build_adapter_registry((adapter,))
    assert get_adapter("extra", adapters=registry) is adapter
    with pytest.raises(KeyError):
        get_adapter("extra")
    with pytest.raises(TypeError):
        registry["extra"] = adapter


@pytest.mark.parametrize("changes", [{"key": "prusa"}, {"tree_name": "../escape"},
                                    {"live_subpath": ("..",)}, {"live_kind": "live"},
                                    {"server_target_key": "prusa_target"}, {"tree_name": "PRUSA"}])
def test_conflicting_or_unsafe_adapter_rejected(changes):
    with pytest.raises(ValueError):
        build_adapter_registry((replace(extra(), **changes),))


def test_registered_native_adapter_handles_install_and_offline_recovery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sw_sync import __main__ as cli, store, sync_slicers
    from sw_sync.export_install import NativeAdapter

    live = tmp_path / "live"
    live.mkdir()
    native = NativeAdapter("extra", "ini", 1, lambda: live, lambda: False, lambda name, data: None)
    adapters = build_adapter_registry((replace(extra(), native=native),))
    monkeypatch.setattr(sync_slicers, "SLICER_ADAPTERS", adapters)
    monkeypatch.setattr(store, "load_config", lambda d: {"host": "hub", "fp": "pin"})
    monkeypatch.setattr(store, "active_token", lambda d: "paired")
    files = {"PLA.ini": b"first"}
    row = {"target": "extra", "format": "ini", "files": 1, "version": 1, "schema_version": 1,
           "manifest_sha256": "0" * 64}
    hub = SimpleNamespace(export_state=lambda: {"stamp": "test", "exports": [row]},
                          export=lambda *args, **kwargs: files)
    monkeypatch.setattr(cli.client, "Client", lambda *args: hub)
    prefix = ["--localappdata", str(tmp_path)]
    export = prefix + ["exports", "--target", "extra"]
    assert cli.main(export + ["--plan"]) == 0 and not list(live.iterdir())
    assert cli.main(export + ["--install"]) == 0
    files["PLA.ini"] = b"second"
    assert cli.main(export + ["--install"]) == 0
    assert (live / "PLA.ini").read_bytes() == b"second"
    assert cli.main(prefix + ["recover", "--target", "extra", "--restore", "PLA.ini", "--apply"]) == 0
    assert (live / "PLA.ini").read_bytes() == b"first"
    row["schema_version"] = 2
    hub.export = lambda *args, **kwargs: pytest.fail("downloaded an unsupported native schema")
    assert cli.main(export + ["--install"]) == 1
    with pytest.raises(ValueError, match="incompatible native"):
        build_adapter_registry((replace(extra(), native=replace(native, key="prusa")),))


def test_superslicer_requires_local_data_dir_and_validates_filament(monkeypatch, tmp_path):
    from sw_sync.export_install import install

    adapter = get_adapter("superslicer").native
    monkeypatch.delenv("SPOOLWARDEN_SUPERSLICER_DATADIR", raising=False)
    with pytest.raises(ValueError, match="active SuperSlicer"):
        adapter.destination()
    monkeypatch.setenv("SPOOLWARDEN_SUPERSLICER_DATADIR", str(tmp_path))
    (tmp_path / "filament").mkdir()
    files = {"PETG.ini": b"filament_type = PETG\n"}
    state = tmp_path / "managed"
    with pytest.raises(ValueError, match="close SuperSlicer"):
        install(replace(adapter, running=lambda: True), files, state, apply=True)
    assert not (tmp_path / "filament" / "PETG.ini").exists()
    with pytest.raises(ValueError, match="unsupported filament setting"):
        install(adapter, {"PETG.ini": b"start_gcode = G28\n"}, state)
    assert install(replace(adapter, running=lambda: False), files, state, apply=True) == {"PETG.ini": "create"}
    assert (tmp_path / "filament" / "PETG.ini").read_bytes() == files["PETG.ini"]
