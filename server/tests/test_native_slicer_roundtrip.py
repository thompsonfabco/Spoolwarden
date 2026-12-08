"""Opt-in qualification of an exported filament preset with a native slicer CLI."""
import io
import json
import os
import subprocess
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from spoolwarden.plugins.presets.plugin import PLUGIN
from spoolwarden.profiles import exports


def _settings(path, keys):
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name in keys:
            assert name not in values, f"Duplicate setting {name} in {path.name}"
            values[name] = value.strip()
    assert values.keys() == keys, f"Missing settings in {path.name}: {keys - values.keys()}"
    return values


@pytest.mark.parametrize(("target", "variable"), [
    pytest.param("prusa", "SPOOLWARDEN_TEST_PRUSASLICER", id="prusa"),
    pytest.param("superslicer", "SPOOLWARDEN_TEST_SUPERSLICER", id="superslicer"),
])
def test_native_slicer_preserves_exported_settings(tmp_path, target, variable):
    executable = os.environ.get(variable)
    if not executable:
        pytest.skip(f"Set {variable} to the native slicer CLI executable")
    assert Path(executable).is_absolute() and Path(executable).is_file(), executable
    inventory = [{"id": 7, "material": "PETG", "color_hex": "c0ffee", "diameter": 2.85,
                  "density": 1.27, "settings_extruder_temp": 238, "settings_bed_temp": 77}]
    expected = {"filament_type": "PETG", "filament_colour": "#C0FFEE", "filament_diameter": "2.85",
                "filament_density": "1.27", "temperature": "238", "bed_temperature": "77"}
    registry = exports.build_registry(PLUGIN.slicer_exports)
    assert exports.generate_all(tmp_path, inventory, [], registry, stamp="20261205-123456") == []
    source = tmp_path / "export.ini"
    with zipfile.ZipFile(io.BytesIO(exports.archive(tmp_path, target, registry))) as archive:
        manifest = json.loads(archive.read("EXPORT.json"))
        assert manifest["target"] == target
        item, = manifest["files"]
        source.write_bytes(archive.read(item["name"]))
    assert _settings(source, expected.keys()) == expected

    profile = tmp_path / "profile"
    profile.mkdir()
    env = os.environ.copy()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
                "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        root = tmp_path / key.lower()
        root.mkdir()
        env[key] = str(root)
    output = tmp_path / "roundtrip.ini"
    result = subprocess.run([executable, "--datadir", str(profile), "--load", str(source),
                             "--save", str(output)], cwd=tmp_path, env=env, capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=60)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert output.is_file(), (result.stdout, result.stderr)
    actual = _settings(output, expected.keys())
    for name, value in expected.items():
        if name == "filament_colour":
            assert actual[name].upper() == value, name
        elif name == "filament_type":
            assert actual[name] == value, name
        else:
            assert Decimal(actual[name]) == Decimal(value), name
