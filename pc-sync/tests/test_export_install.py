"""Native export staging and reconciliation preserve user-owned presets."""
import pytest
from fksync import store
from fksync.export_install import NativeAdapter, install, negotiate, stage


def test_native_install_preserves_local_edits_and_deletions(tmp_path):
    live = tmp_path / "native"
    live.mkdir()
    state = tmp_path / "state"
    adapter = NativeAdapter("extra", "ini", 1, lambda: live, lambda: False, lambda name, data: None)
    (live / "Local.ini").write_bytes(b"local")
    files = {"New.ini": b"one", "Local.ini": b"new"}
    assert install(adapter, files, state) == {"Local.ini": "conflict", "New.ini": "create"}
    assert not (live / "New.ini").exists()
    install(adapter, files, state, apply=True)
    assert (live / "Local.ini").read_bytes() == b"local"
    assert install(adapter, {"New.ini": b"two"}, state, apply=True) == {"New.ini": "update"}
    (live / "New.ini").write_bytes(b"my edit")
    assert install(adapter, {"New.ini": b"three"}, state, apply=True) == {"New.ini": "conflict"}
    assert (live / "New.ini").read_bytes() == b"my edit"
    (live / "New.ini").unlink()
    assert install(adapter, {"New.ini": b"three"}, state, apply=True) == {"New.ini": "deleted_locally"}


def test_native_install_refuses_running_slicer(tmp_path):
    adapter = NativeAdapter("extra", "ini", 1, lambda: tmp_path, lambda: True, lambda *a: None)
    with pytest.raises(ValueError, match="close the slicer"):
        install(adapter, {"New.ini": b"one"}, tmp_path / "state", apply=True)


def test_stage_and_negotiation(tmp_path):
    row = {"target": "extra", "format": "json", "schema_version": 1, "version": 1,
           "files": 1, "manifest_sha256": "0" * 64}
    assert negotiate({"stamp": "build1", "exports": [row]}) == ("build1", {"extra": row})
    dirs = store.AppDirs(tmp_path)
    target = stage(dirs, "extra", {"receipt.json": b"{}"}, row)
    assert (target / "receipt.json").read_bytes() == b"{}"
    assert (target / ".receipt.json").is_file()
    with pytest.raises(ValueError):
        stage(dirs, "extra", {"../evil.json": b"{}"}, row)
    with pytest.raises(ValueError):
        negotiate({"stamp": "build1", "exports": [row, row]})
