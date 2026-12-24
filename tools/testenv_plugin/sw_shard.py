"""Which server test files one CI shard runs (tools/testenv.sh --shard I/N), the same answer wherever it is asked.

    sw_shard.py I N TESTDIR    the file names of shard I of N (1-based), one per line, sorted

Every test_*.py in TESTDIR lands in exactly one shard, but for the files of SPLIT: too long for one part, they are listed as slices
(`name#J/K`), and as a plugin (`-p sw_shard --sw-slice=name#J/K`) this module keeps the tests of that slice alone. The split is greedy by line count (largest file first, into the lightest
shard so far), with the name as the tie-break: line count, not bytes, so CRLF and LF checkouts agree. A file marked browser_audit
as a whole, or in the browser lane (sw_lanes.py), weighs nothing: the audit job runs its tests. The weight is a rough stand-in for run time; it only has to keep the shards in
the same ballpark, and a file that grows moves to another shard by itself.
"""
import json
import statistics
import sys
import zlib
from pathlib import Path

from sw_lanes import is_browser_file

# Measured seconds per test file, {"server": {file: s}, "audit": {file: s}}, written by sw_timings.py from the junit XML of a CI run.
# Absent, empty or unreadable: the shards are balanced by line count, as before. A file the table does not know is estimated from its
# line count at the median seconds-per-line of the files it does know, so a new file still lands somewhere sensible.
TIMINGS_FILE = Path(__file__).with_name("sw_timings.json")
# Files whose measured time does not fit one part, and how many slices their tests are divided into (by a checksum of the test's id)
SPLIT = {"test_w01_f48_r5.py": 4, "test_w01_t08_3_lost.py": 4, "test_w01_f48_r6.py": 3, "test_w01_f48_abandon.py": 2, "test_save_once.py": 2, "test_w01_t08_3_marks_pg.py": 2}


def slice_of(nodeid, k):
    """Which of the k slices (1-based) a test is in: its id alone says, so every run and every part agrees."""
    return zlib.crc32(nodeid.encode("utf-8")) % k + 1


def pytest_addoption(parser):
    parser.addoption("--sw-slice", action="append", default=[], help="name#J/K: of that file run slice J of K alone (tools/testenv.sh)")


def pytest_collection_modifyitems(config, items):
    wanted = {}    # file name -> (the number of slices, the ones this run holds)
    for spec in config.getoption("--sw-slice"):
        name, part = spec.split("#")
        j, k = part.split("/")
        wanted.setdefault(name, (int(k), set()))[1].add(int(j))
    keep, drop = [], []
    for item in items:
        held = wanted.get(item.path.name)
        (drop if held and slice_of(item.nodeid, held[0]) not in held[1] else keep).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def load_timings(path=None):
    try:
        data = json.loads(Path(path or TIMINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {g: {k: float(v) for k, v in t.items() if isinstance(v, (int, float))}
            for g, t in data.items() if isinstance(t, dict)} if isinstance(data, dict) else {}


def _timed(lines_of, known):
    """A weight per file name: its measured seconds, else lines at the median seconds-per-line of the measured files."""
    rates = [known[f] / lines_of[f] for f in known if f in lines_of and lines_of[f] > 0 and known[f] > 0]
    rate = statistics.median(rates) if rates else 0.0
    return {f: known.get(f, n * rate) for f, n in lines_of.items()}


def all_files(test_dir):
    return sorted(p.name for p in Path(test_dir).glob("test_*.py"))


def _weight(data, name: str = ""):
    if b"\npytestmark = pytest.mark.browser_audit" in data or is_browser_file(name):
        return 0
    lines = data.count(b"\n")
    if name == "test_demo_sealed.py":
        # Short file with heavy runtime (sealed demo mount/unmount); +20000 forces it to be placed first
        # so it gets its own shard headroom ahead of regular files.
        return lines + 20000
    return lines


def _is_browser(name: str) -> bool:
    return is_browser_file(name)


def shards(test_dir, n, timings=None):
    """The n shards, as lists of file names: shards(d, n)[i - 1] is shard i. `timings` is the table of load_timings (default: the file)."""
    weight = {name: _weight((Path(test_dir) / name).read_bytes().replace(b"\r\n", b"\n"), name) for name in all_files(test_dir)}
    known = (load_timings() if timings is None else timings).get("server") or {}
    if known:
        counted = {name: w for name, w in weight.items() if w}       # a browser lane file weighs nothing here, measured or not
        timed = _timed({name: weight[name] - (20000 if name == "test_demo_sealed.py" else 0) for name in counted}, known)
        weight = {name: timed.get(name, 0.0) for name in weight}
    for name, k in SPLIT.items():
        if name in weight:
            whole = weight.pop(name)
            weight.update({f"{name}#{j}/{k}": whole / k for j in range(1, k + 1)})
    out, load = [[] for _ in range(n)], [0] * n
    # Invariant: test_demo_sealed.py sorts first, whatever it weighs, and browser files have weight 0, so the
    # sort always places test_demo_sealed.py (setting demo_idx) before any _is_browser(name) file.
    # For n >= 2, browser files therefore never share a shard with test_demo_sealed.py.
    demo_idx = None
    spare = [0] * n    # weightless files a part holds: spread by count, as collecting them costs a job time
    for name in sorted(weight, key=lambda f: (f != "test_demo_sealed.py", -weight[f], f)):    # longest first, after the demo
        choices = [k for k in range(n) if not (n >= 2 and _is_browser(name) and k == demo_idx)]
        i = min(choices, key=lambda k: load[k] if weight[name] else spare[k])
        spare[i] += not weight[name]
        if name == "test_demo_sealed.py":
            demo_idx = i
        out[i].append(name)
        load[i] += weight[name]
    return [sorted(files) for files in out]


def shard(test_dir, i, n):
    if not 1 <= i <= n:
        raise ValueError(f"shard {i} of {n}: the first is 1 and the last is {n}")
    return shards(test_dir, n)[i - 1]


def audit_shards(test_dir, n, timings=None):
    """Partition every file, including mixed-marker files; pytest selects audit tests."""
    if n < 1:
        raise ValueError("shard count must be positive")
    weights = {}
    for name in all_files(test_dir):
        data = (Path(test_dir) / name).read_bytes()
        weights[name] = max(1, data.count(b"\n")) if is_browser_file(name) or b"browser_audit" in data else 0
    known = (load_timings() if timings is None else timings).get("audit") or {}
    if known:
        counted = {name: w for name, w in weights.items() if w}
        weights.update(_timed(counted, known))
    out, load = [[] for _ in range(n)], [0] * n
    spare = [0] * n    # files without audit tests a part holds: spread by count, as each worker spends time collecting them
    for name in sorted(weights, key=lambda f: (-weights[f], f)):
        i = min(range(n), key=lambda k: (load[k], len(out[k]), k) if weights[name] else (spare[k], load[k], k))
        spare[i] += not weights[name]
        out[i].append(name)
        load[i] += weights[name]
    return [sorted(files) for files in out]


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        sys.exit(__doc__)
    try:
        i, n = int(sys.argv[1]), int(sys.argv[2])
        if not 1 <= i <= n:
            raise ValueError("invalid shard index")
        files = audit_shards(sys.argv[3], n)[i - 1] if len(sys.argv) == 5 and sys.argv[4] == "audit" else shard(sys.argv[3], i, n)
        print("\n".join(files))
    except ValueError as e:
        sys.exit(f"error: {e}")
