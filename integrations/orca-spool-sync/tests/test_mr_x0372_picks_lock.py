"""RTA-X0372: two Orca Slicer processes saving picks at the same time must not lose each other's picks."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "spool_sync.py"  # the plugin under test
ROUNDS = 150  # picks each child saves while the other does the same

CHILD = r"""
import importlib.util, sys, time, types
from pathlib import Path
plugin, storage, tag, rounds, go = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), Path(sys.argv[5])
orca = types.ModuleType("orca")
orca.host = types.SimpleNamespace(plugin=types.SimpleNamespace(storage=lambda: storage), ui=None)
orca.pages = types.SimpleNamespace(PagesPluginCapabilityBase=object)
orca.script = types.SimpleNamespace(ScriptPluginCapabilityBase=object)
orca.plugin = lambda cls: cls
orca.base = object
sys.modules["orca"] = orca
spec = importlib.util.spec_from_file_location("spool_sync", plugin)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
while not go.exists():
    time.sleep(0.005)
for i in range(rounds):
    mod.save_pick(f"{tag}{i}", f"preset {tag}{i}")
"""  # one Orca process: saves `rounds` distinct picks into the shared storage folder


def test_two_processes_keep_every_pick(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir()
    child = tmp_path / "child.py"
    child.write_text(CHILD, encoding="utf-8")
    go = tmp_path / "go"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    procs = [subprocess.Popen([sys.executable, "-I", str(child), str(PLUGIN), str(storage), tag, str(ROUNDS), str(go)],
                              stderr=subprocess.PIPE, text=True, env=env) for tag in ("a", "b")]
    time.sleep(0.5)
    go.write_text("go")
    for p in procs:
        _, err = p.communicate(timeout=300)
        assert p.returncode == 0, err[-2000:]
    picks = json.loads((storage / "picks.json").read_text(encoding="utf-8"))
    assert len(picks) == 2 * ROUNDS, f"{2 * ROUNDS - len(picks)} picks were lost"
    assert not [p.name for p in storage.iterdir() if p.name.endswith(".tmp")]
