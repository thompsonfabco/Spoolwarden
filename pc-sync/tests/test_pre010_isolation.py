"""Opt-in native Sync configuration isolation, including a fresh Python process."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from sw_sync import paths_config, store, studio

pytestmark = pytest.mark.skipif(  # enable explicitly on each admitted Sync platform
    os.environ.get("PRE010_ISOLATION") != "1", reason="requires disposable fixture qualification"
)


def _dirs(context):
    env = context.environment()
    layout = studio.LinuxLayout.from_env(env)
    assert layout.home == context.root / "home"
    assert layout.xdg_config == context.root / "config"
    assert layout.user_flatpak == context.root / "data/flatpak"
    assert all(root.is_relative_to(context.root) for _, root in layout.studio_roots())
    parent = Path(env["APPDATA"]) if os.name == "nt" else store.linux_data_dir(env)
    assert parent.parent == context.root
    return store.data_dirs(parent)


@pytest.mark.parametrize("label", ["one", "two"])
def test_native_config_and_child_restart(tmp_path, monkeypatch, label):
    sync = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(sync.parent / "tools"))
    from qualification.fixtures import isolated
    worker = os.environ.get("PYTEST_XDIST_WORKER", "serial")
    guarded_home = Path.home()
    assert guarded_home == tmp_path / "home"
    with isolated(tmp_path, worker=worker, mode="HOME") as parent:
        dirs = _dirs(parent)
        assert paths_config.load_slicer_paths(dirs) == []
        item = paths_config.SlicerEntry("orca", label, str(parent.root / "config/OrcaSlicer"))
        paths_config.save_slicer_paths(dirs, [item])
        with parent.child() as child:
            subprocess.run([sys.executable, "-I", "-B", "-c", """
import os, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sw_sync import paths_config, store
root = Path.cwd()
assert Path.home() == root / "home" and Path(tempfile.gettempdir()) == root / "tmp"
base = Path(os.environ["APPDATA"]) if os.name == "nt" else store.linux_data_dir(os.environ)
assert base.parent == root
dirs = store.data_dirs(base)
assert paths_config.load_slicer_paths(dirs) == []
item = paths_config.SlicerEntry("bambu", "child", str(root / "config/BambuStudio"))
paths_config.save_slicer_paths(dirs, [item])
assert paths_config.load_slicer_paths(dirs) == [item]
""", str(sync)], env=child.environment(), cwd=child.root, check=True, timeout=60)
            assert [entry.label for entry in paths_config.load_slicer_paths(_dirs(child))] == ["child"]
        assert not child.root.exists()
        assert paths_config.load_slicer_paths(dirs) == [item]
    assert not parent.root.exists() and Path.home() == guarded_home
    with isolated(tmp_path, worker=worker, mode="HOME") as fresh:
        assert paths_config.load_slicer_paths(_dirs(fresh)) == []
