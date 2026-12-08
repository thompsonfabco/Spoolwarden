"""Slicer export generation, integrity and failure isolation."""
import io
import json
import zipfile

import pytest
from spoolwarden.profiles import exports
from spoolwarden.profiles.errors import ProfileError


def target(key="prusa", files=None):
    return exports.ExportTarget(key, "ini", 1,
                                lambda filaments, models: files if files is not None else {"PLA.ini": b"temperature = 205\n"})


def test_roundtrip(tmp_path):
    registry = exports.build_registry((target(),))
    assert exports.generate_all(tmp_path, [], [], registry) == []
    assert exports.available(tmp_path, registry)[0]["target"] == "prusa"
    data = exports.archive(tmp_path, "prusa", registry)
    assert data == exports.archive(tmp_path, "prusa", registry)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert set(z.namelist()) == {"EXPORT.json", "PLA.ini"}
        assert json.loads(z.read("EXPORT.json"))["schema_version"] == 1
    (tmp_path / "exports" / "prusa" / "PLA.ini").write_bytes(b"changed")
    assert exports.available(tmp_path, registry) == []
    with pytest.raises(ProfileError):
        exports.archive(tmp_path, "prusa", registry)


@pytest.mark.parametrize("slicer", ["prusa", "superslicer"])
def test_presets_module_exports_native_inventory(tmp_path, slicer):
    from spoolwarden.plugins.presets.plugin import PLUGIN

    registry = exports.build_registry(PLUGIN.slicer_exports)
    records = [{"id": 7, "material": "PETG", "color_hex": "c0ffee", "diameter": 1.75,
                "settings_extruder_temp": 235}, {"id": 8, "material": "PLA\nstart_gcode = invalid"}]
    assert exports.generate_all(tmp_path, records, [], registry, stamp="20261205-123456") == []
    with zipfile.ZipFile(io.BytesIO(exports.archive(tmp_path, slicer, registry))) as archive:
        manifest = json.loads(archive.read("EXPORT.json"))
        assert manifest["lineage"] == {"version": 1, "build_id": "20261205-123456"}
        trace = manifest["files"][0]["lineage"]
        assert trace["parent"] == trace["catalog_revision"] == "not_applicable"
        assert trace["fields"] == {"filament_type": "inventory.material", "filament_colour": "inventory.color_hex",
                                   "filament_diameter": "inventory.diameter", "temperature": "inventory.settings_extruder_temp"}
        assert sorted(archive.namelist()) == ["EXPORT.json", "Spoolwarden 7 PETG.ini"]
        assert archive.read("Spoolwarden 7 PETG.ini").decode().splitlines() == [
            "filament_type = PETG", "filament_colour = #C0FFEE", "filament_diameter = 1.75", "temperature = 235"]


@pytest.mark.parametrize("files", [{"../a.ini": b"x"}, {"CON.ini": b"x"},
                                  {"a.ini": b"x", "A.ini": b"y"}, {"x.json": b"{}"}])
def test_bad_target_isolated(tmp_path, files):
    registry = exports.build_registry((target("bad", files), target()))
    assert len(exports.generate_all(tmp_path, [], [], registry)) == 1
    assert [x["target"] for x in exports.available(tmp_path, registry)] == ["prusa"]


def test_reserved_or_duplicate_rejected():
    with pytest.raises(ValueError):
        exports.build_registry((target("orca"),))
    with pytest.raises(ValueError):
        exports.build_registry((target(), target()))
