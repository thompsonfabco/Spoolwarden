"""Compare the offline matrix with the original file and collection contracts.

1. Add a fixture when the splitting or marker rules change.
2. Verify full token coverage and the actual selected IDs in both lanes.
"""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from tools.qualification import shards


ROOT = Path(__file__).resolve().parents[1]  # checkout supplying the reference plugins
SERVER = ROOT / "server" / "tests"  # complete flat server collection
PLUGIN = ROOT / "tools" / "testenv_plugin"  # same import path as the recipe


def entries(groups):
    return Counter(token for group in groups for token in group)


def test_complete_recorded_matrix():
    matrix = shards.compare(SERVER)
    files = sorted(path.name for path in SERVER.glob("test_*.py"))
    assert len(files) > 200
    regular = []
    for name in files:
        count = shards.sw_shard.SPLIT.get(name)
        if count:
            regular.extend(f"{name}#{j}/{count}" for j in range(1, count + 1))
        else:
            regular.append(name)
    for lane, expected, reference in (
        ("server", regular, shards.sw_shard.shards(SERVER, 32)),
        ("audit", files, shards.sw_shard.audit_shards(SERVER, 12)),
    ):
        before, after = matrix[lane].original, matrix[lane].candidate
        assert [list(group) for group in before.groups] == reference
        assert entries(after.groups) == Counter(expected)
        assert len(after.groups) == len(reference) and all(after.groups)
        assert before.unit == after.unit == "estimated seconds"
        assert sum(after.loads) == pytest.approx(sum(before.loads))
        assert max(after.loads) <= max(before.loads) + 1e-8
        print(lane, "projected peak/mean excess", before.imbalance, after.imbalance)
        print(lane, "projected loads", before.loads, after.loads)
    demo = next(g for g in matrix["server"].candidate.groups if "test_demo_sealed.py" in g)
    assert not any(shards.sw_lanes.is_browser_file(t.split("#")[0]) for t in demo)


def test_exchange_balances_both_lanes_without_moving_reference(tmp_path):
    times = {}
    for index, cost in enumerate((8, 7, 6, 5, 4)):
        name = f"test_{index}.py"
        (tmp_path / name).write_text("# mixed browser_audit\n")
        times[name] = cost
    table = {"server": times, "audit": times}
    for pair in shards.compare(tmp_path, 2, 2, timings=table).values():
        assert sorted(pair.original.loads) == [13, 17]
        assert pair.candidate.loads == (15, 15)
        assert pair.candidate.imbalance == 0


def collect(directory, group, marker):
    paths = sorted({token.split("#")[0] for token in group})
    if not paths:
        return []
    options = [f"--sw-slice={token}" for token in group if "#" in token]
    command = [sys.executable, "-B", "-m", "pytest", "--collect-only", "-q",
               "-p", "no:cacheprovider", "-p", "sw_shard", "-m", marker, *options, *paths]
    result = subprocess.run(command, cwd=directory, capture_output=True, text=True,
                            env={**os.environ, "PYTHONPATH": str(PLUGIN),
                                 "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}, timeout=60)
    assert result.returncode in (0, 5), (result.stdout, result.stderr)
    return [line for line in result.stdout.splitlines() if line.startswith("test_") and "::" in line]


def test_split_mixed_collection_and_browser_lane(tmp_path):
    split = next(iter(shards.sw_shard.SPLIT))
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = browser_audit: audit worker\n")
    (tmp_path / split).write_text(
        "import pytest\n@pytest.mark.parametrize('x', range(40))\ndef test_plain(x): pass\n"
        "@pytest.mark.browser_audit\ndef test_marked(): pass\n")
    (tmp_path / "test_hub_view.py").write_text("def test_browser(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "import pytest\nfrom sw_lanes import is_browser_file\n"
        "@pytest.hookimpl(tryfirst=True)\ndef pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        "        if is_browser_file(item.path.name):\n"
        "            item.add_marker(pytest.mark.browser_audit)\n")
    matrix = shards.compare(tmp_path, 3, 2, timings={})
    plain = [(f"{split}::test_plain[{i}]", False) for i in range(40)]
    nodes = plain + [(f"{split}::test_marked", True), ("test_hub_view.py::test_browser", True)]
    routes = shards.route_nodes(matrix, nodes)
    actual = []
    for lane, marker in (("server", "not browser_audit"), ("audit", "browser_audit")):
        for index, group in enumerate(matrix[lane].candidate.groups, 1):
            for node in collect(tmp_path, group, marker):
                actual.append((node, lane, index))
    assert Counter(actual) == Counter((node, *routes[node]) for node, _ in nodes)
    assert Counter(lane for _, lane, _ in actual) == {"server": 40, "audit": 2}


def test_missing_times_and_line_endings(tmp_path):
    for folder, ending in (("lf", b"\n"), ("crlf", b"\r\n")):
        root = tmp_path / folder
        root.mkdir()
        for i in range(1, 6):
            (root / f"test_{i}.py").write_bytes((b"# browser_audit" + ending) * i)
    for table in ({}, {"server": {"test_1.py": 2}, "audit": {"test_1.py": 2}}):
        lf = shards.compare(tmp_path / "lf", 3, 3, timings=table)
        assert lf == shards.compare(tmp_path / "crlf", 3, 3, timings=table)
        for comparison in lf.values():
            assert sum(comparison.candidate.loads) == (30 if table else 15)
            assert comparison.candidate.unit == ("estimated seconds" if table else "lines")


def test_junit_first_attempt_only(tmp_path):
    (tmp_path / "test_one.py").write_text("# browser_audit\n")
    for name, seconds in (("server.xml", 7), ("server-again.xml", 99), ("server-audit.xml", 3)):
        (tmp_path / name).write_text(f'<testsuite><testcase classname="tests.test_one" '
                                     f'time="{seconds}"/></testsuite>')
    matrix = shards.from_reports(tmp_path, [tmp_path], regular=1, audit=1)
    assert matrix["server"].candidate.loads == (7,)
    assert matrix["audit"].candidate.loads == (3,)


@pytest.mark.parametrize("bad", [-1, float("inf"), float("nan"), True, "40"])
def test_bad_timing(tmp_path, bad):
    (tmp_path / "test_one.py").touch()
    with pytest.raises(ValueError):
        shards.compare(tmp_path, timings={"server": {"test_one.py": bad}})


def test_reject_invalid_or_ambiguous_inputs(tmp_path):
    with pytest.raises(ValueError):
        shards.compare(tmp_path)
    (tmp_path / "test_a.py").touch()
    for counts in ((0, 1), (1, -1), (True, 1)):
        with pytest.raises(ValueError):
            shards.compare(tmp_path, *counts)
    plan = shards.compare(tmp_path, 1, 1)
    node = ("test_a.py::test_a", False)
    for invalid in ([node, node], [("test_missing.py::test_a", True)], [("test_a.py", False)],
                    [("test_a.py::test_a", None)]):
        with pytest.raises(ValueError):
            shards.route_nodes(plan, invalid)
    (tmp_path / "test_a#1.py").touch()
    with pytest.raises(ValueError):
        shards.compare(tmp_path)


@pytest.mark.parametrize("broken", [[[]], [["test_a.py", "test_a.py"]], [["test_b.py"]]])
def test_reject_lost_duplicate_or_changed_audit_token(tmp_path, monkeypatch, broken):
    (tmp_path / "test_a.py").touch()
    monkeypatch.setattr(shards.sw_shard, "audit_shards", lambda *args, **kwargs: broken)
    with pytest.raises(ValueError, match="assignment"):
        shards.compare(tmp_path, 1, 1)
