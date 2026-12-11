"""RTA-X0008: Configure Slicer Sync works in the frozen Windows build.

PyInstaller runs `sw_sync/__main__.py` as the top-level script of spoolwarden-sync.exe, so the package has no
`sw_sync.__main__` submodule there, and the config exe's analysis did not collect it either: `from sw_sync import
__main__` raised ImportError in both. The first test runs the CLI the way the frozen exe does (the CLI file as the
`__main__` script, no `__main__.py` inside the package) and opens `config`.
"""
import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "sw_sync"  # the pc-sync package under test
SPEC = PKG.parent / "sw_sync.spec"  # the PyInstaller spec that builds the three exes

DRIVER = r"""
import runpy, sys
sys.path.insert(0, sys.argv[1])
import sw_sync.config_gui as g
g._run = lambda args, appdata, dirs, layout: print("CONFIG_RAN") or 0   # the window itself needs a display
entry, appdata, local = sys.argv[2], sys.argv[3], sys.argv[4]
sys.argv = ["spoolwarden-sync", "--appdata", appdata, "--localappdata", local, "config"]
runpy.run_path(entry, run_name="__main__")
"""  # child process: the CLI file run as the frozen exe runs it, `config` dispatched to the config window


def test_config_opens_when_the_cli_is_the_entry_script_as_in_the_frozen_exe(tmp_path):
    app = tmp_path / "app"
    shutil.copytree(PKG, app / "sw_sync", ignore=shutil.ignore_patterns("__pycache__"))
    entry = app / "spoolwarden-sync.py"
    (app / "sw_sync" / "__main__.py").rename(entry)          # the exe's script, not a package module
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    res = subprocess.run([sys.executable, "-I", str(driver), str(app), str(entry), str(tmp_path / "roaming"),
                          str(tmp_path / "local")], capture_output=True, text=True, timeout=120, env=env)
    assert "cannot import name '__main__'" not in res.stderr, res.stderr[-2000:]
    assert res.returncode == 0 and "CONFIG_RAN" in res.stdout, (res.returncode, res.stdout, res.stderr[-2000:])


def test_config_gui_never_imports_the_package_main_by_attribute():
    tree = ast.parse((PKG / "config_gui.py").read_text(encoding="utf-8"))
    bad = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "sw_sync"
           and any(a.name == "__main__" for a in n.names)]
    assert bad == [], f"`from sw_sync import __main__` at lines {bad}: not collected in the frozen config exe"


def test_the_config_exe_collects_the_cli_module():
    spec = SPEC.read_text(encoding="utf-8")
    line = next(ln for ln in spec.splitlines() if '_analysis("config_gui.py"' in ln)
    assert '"sw_sync.__main__"' in line, line
