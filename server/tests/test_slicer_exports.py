"""Slicer export generation, integrity and failure isolation."""
import io
import json
import zipfile

import pytest
from filament_kit.profiles import exports
from filament_kit.profiles.errors import ProfileError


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
