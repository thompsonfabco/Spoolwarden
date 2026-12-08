"""The browser lane (tools/testenv_plugin/sw_lanes.py): every file that drives a browser is in it, and its tests carry the
browser_audit mark, so the recipes never run one in the big non-browser run."""
from __future__ import annotations

import ast
import re
import sys
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parents[1] / "tools" / "testenv_plugin"))
import sw_lanes  # noqa: E402

# the files of the browser tests that timed out inside the Windows -n 32 non-browser run, and passed on the browser workers
TIMED_OUT_IN_THE_BIG_RUN = (
    "test_hub_alerts_settings.py", "test_hub_recent.py", "test_hub_analytics.py", "test_hub_language_demo.py",
    "test_hub_palette_sheets.py", "test_hub_printers.py", "test_hub_backup_password.py", "test_hub_corrections.py",
    "test_hub_labels.py", "test_hub_spools.py", "test_hub_workbench.py",
)


def _modules() -> dict[str, Path]:
    found = {p.stem: p for p in TESTS.glob("*.py")}
    found.update({"fakes." + p.stem: p for p in (TESTS / "fakes").glob("*.py")})
    return found


def _drives_a_browser() -> set[str]:
    """Test files that name a Node driver script (*.mjs), or import from a module of tests/ that does."""
    mods = _modules()
    direct, imports = {}, {}
    for name, path in mods.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        direct[name] = any(isinstance(n, ast.Constant) and isinstance(n.value, str) and re.search(r"\.mjs\b", n.value)
                           for n in ast.walk(tree))
        imports[name] = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level == 0
                         and n.module in mods} | {a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
                                                  for a in n.names if a.name in mods}

    def drives(name: str, seen: frozenset = frozenset()) -> bool:
        return direct[name] or any(drives(m, seen | {name}) for m in imports[name] if m not in seen)
    # this file names the pattern and drives nothing
    return {mods[n].name for n in mods if n.startswith("test_") and n != Path(__file__).stem and drives(n)}


def test_every_file_that_drives_a_browser_is_in_the_browser_lane():
    drivers = _drives_a_browser()
    assert len(drivers) > 30, "the scan found almost nothing: is this server/tests?"
    assert sorted(f for f in drivers if not sw_lanes.is_browser_file(f)) == []


def test_the_files_that_timed_out_in_the_big_run_are_in_the_browser_lane():
    for name in TIMED_OUT_IN_THE_BIG_RUN:
        assert (TESTS / name).is_file(), name
        assert sw_lanes.is_browser_file(name), name


def test_the_lane_names_no_file_that_is_gone():
    files = [p.name for p in TESTS.glob("test_*.py")]
    for pattern in sw_lanes.BROWSER_LANE:
        assert any(fnmatch(f, pattern) for f in files), pattern


def test_collection_marks_every_test_of_a_lane_file_and_no_other(request):
    """The conftest hook, given one item of a lane file and one of another file."""
    conftest = next(p for p in request.config.pluginmanager.get_plugins()
                    if Path(getattr(p, "__file__", "") or ".").resolve() == TESTS / "conftest.py")
    hook = conftest.pytest_collection_modifyitems
    added: dict[str, list] = {"test_hub_recent.py": [], "test_inventory.py": []}
    items = [SimpleNamespace(path=TESTS / name, add_marker=marks.append) for name, marks in added.items()]
    hook(request.config, items)
    assert [m.name for m in added["test_hub_recent.py"]] == ["browser_audit"]
    assert added["test_inventory.py"] == []


@pytest.mark.parametrize("recipe", ["testenv.sh", "testenv.ps1"])
def test_both_recipes_split_the_server_suite_by_the_mark_and_its_complement(recipe):
    text = (TESTS.parents[1] / "tools" / recipe).read_text(encoding="utf-8")
    assert re.search(r'-m "not browser_audit"', text), recipe
    assert re.search(r"-m browser_audit", text), recipe
