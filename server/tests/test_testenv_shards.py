"""CI runs the server suite in shards (tools/testenv.sh --shard): no test file may fall between them, and the workflow may not drop one."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]  # the checkout under test
TESTS = REPO / "server/tests"  # the server tests that are split
sys.path.insert(0, str(REPO / "tools/testenv_plugin"))
import sw_shard  # noqa: E402
import sw_timings  # noqa: E402,F401

FLOW = (REPO / ".github/workflows/server.yml").read_text(encoding="utf-8")  # the workflow's text
AUDIT_JOBS = 12  # how many jobs server.yml splits the browser_audit tests over


def _jobs():
    """The workflow's jobs as {id: text}, from the lines that start a job (two spaces, an id, a colon)."""
    body = FLOW.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):[ \t]*$", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def _files(groups):
    """The files the groups run between them, one entry each: a file of SPLIT counts once, and only with every slice of it once."""
    entries = [e for g in groups for e in g]
    for name, k in sw_shard.SPLIT.items():
        slices = sorted(e for e in entries if e.split("#")[0] == name)
        if slices:
            assert slices == [f"{name}#{j}/{k}" for j in range(1, k + 1)], slices
            entries = [e for e in entries if e not in slices] + [name]
    return sorted(entries)


def _flow_shards():
    """(N, matrix entries) from the shard job: the N its command passes, and the numbers its matrix lists."""
    jobs = _jobs()
    ns, matrices = set(), []
    for text in jobs.values():
        for m in re.finditer(r"testenv\.sh --shard \$\{\{ matrix\.shard \}\}/(\d+)\s*$", text, re.M):
            ns.add(int(m.group(1)))
            matrix = re.search(r"matrix:\s*\n\s*shard:\s*\[([^\]]*)\]", text)
            assert matrix, "a job runs --shard ${{ matrix.shard }}/N without a matrix of shard numbers"
            matrices.append([int(x) for x in matrix.group(1).split(",")])
    assert len(ns) == 1 and len(matrices) == 1, (ns, matrices)
    return ns.pop(), matrices[0]


def _recipe_runs():
    """Every `bash tools/testenv.sh ...` the workflow runs, with the job that runs it."""
    return [(job, m.group(1).strip()) for job, text in _jobs().items()
            for m in re.finditer(r"^\s*run: bash tools/testenv\.sh(.*)$", text, re.M)]


def test_the_shards_are_the_whole_set_with_no_file_twice():
    n, _ = _flow_shards()
    whole = sw_shard.all_files(TESTS)
    assert len(whole) > 200, "the glob found almost nothing: is this the repo's server/tests?"
    taken = _files(sw_shard.shard(TESTS, i, n) for i in range(1, n + 1))
    assert taken == whole, (set(whole) - set(taken), sorted({f for f in taken if taken.count(f) > 1}))
    assert all(sw_shard.shard(TESTS, i, n) for i in range(1, n + 1)), "an empty shard is a job that proves nothing"


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 7])
def test_any_shard_count_covers_every_file_once(n):
    shards = sw_shard.shards(TESTS, n)
    assert len(shards) == n
    assert _files(shards) == sw_shard.all_files(TESTS)


def test_a_new_test_file_is_taken_by_exactly_one_shard(tmp_path):
    for name in ("test_a.py", "test_b.py", "test_c.py"):
        (tmp_path / name).write_text("def test_x():\n    pass\n" * 3)
    before = sw_shard.shards(tmp_path, 2)
    (tmp_path / "test_new.py").write_text("def test_y():\n    pass\n")
    after = sw_shard.shards(tmp_path, 2)
    assert sorted(f for s in before for f in s) == ["test_a.py", "test_b.py", "test_c.py"]
    assert sorted(f for s in after for f in s) == ["test_a.py", "test_b.py", "test_c.py", "test_new.py"]


def test_the_shards_do_not_depend_on_the_line_endings(tmp_path):
    lf, crlf = tmp_path / "lf", tmp_path / "crlf"
    lf.mkdir()
    crlf.mkdir()
    for i in range(9):
        text = "def test_x():\n    pass\n" * (i + 1)
        (lf / f"test_{i}.py").write_bytes(text.encode())
        (crlf / f"test_{i}.py").write_bytes(text.replace("\n", "\r\n").encode())
    assert sw_shard.shards(lf, 3) == sw_shard.shards(crlf, 3)


def test_the_audit_files_weigh_nothing_in_the_shards():
    """Their tests are the audit job's, so a shard holding them has the same work as one that doesn't."""
    for name in ("test_web_app_audit.py", "test_hub_page_audit.py"):
        assert sw_shard._weight((TESTS / name).read_bytes()) == 0, name


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="the recipe is a Linux script")
def test_the_recipe_lists_the_files_the_shard_function_gives():
    n, _ = _flow_shards()
    for i in range(1, n + 1):
        r = subprocess.run(["bash", str(REPO / "tools/testenv.sh"), "--shard", f"{i}/{n}", "--list"], capture_output=True, text=True,
                           timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout.split() == [f"tests/{f}" for f in sw_shard.shard(TESTS, i, n)]


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="the recipe is a Linux script")
@pytest.mark.parametrize("args", [["--shard", "0/4"], ["--shard", "5/4"], ["--shard", "x"], ["--shard", "1/4", "--only", "get"], ["--list"]])
def test_the_recipe_refuses_a_shard_it_cannot_make_sense_of(args):
    r = subprocess.run(["bash", str(REPO / "tools/testenv.sh"), *args], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2, r.stdout + r.stderr


def test_the_workflow_runs_every_shard_number_once_for_the_n_it_tells_the_recipe():
    n, matrix = _flow_shards()
    assert n >= 2
    assert matrix == list(range(1, n + 1)), f"the matrix is {matrix}, the shards are 1..{n}"


def test_no_audit_job_is_longer_than_a_quarter_hour_by_the_recorded_times():
    """testenv.sh ends a part after 1500 s. A job runs its files over AUDIT_WORKERS workers; the worst recorded job took
    1.42 times that even share, so the share has to stay under 900 / 1.42 seconds."""
    known = sw_shard.load_timings()["audit"]
    workers = int(re.search(r"vars\.SW_CI_AUDIT_WORKERS \|\| '(\d+)'", FLOW).group(1))  # audit workers per job
    shares = [sum(known.get(f, 0) for f in part) / workers for part in sw_shard.audit_shards(TESTS, AUDIT_JOBS)]
    assert max(shares) <= 900 / 1.42, f"seconds per worker in each audit job: {[round(s) for s in shares]}"


def test_no_server_shard_is_longer_than_its_time_by_the_recorded_times():
    """A job is to end within 900 s; a fifth of that stays free, and a part took up to 1.2 times its even share over its workers."""
    n, _ = _flow_shards()
    known = sw_shard.load_timings()["server"]
    workers = int(re.search(r'SPOOLWARDEN_TESTENV_WORKERS: "(\d+)"', FLOW).group(1))    # test workers per job
    shares = [sum(known.get(e.split("#")[0], 0) / sw_shard.SPLIT.get(e.split("#")[0], 1) for e in part) / workers
              for part in sw_shard.shards(TESTS, n)]
    assert max(shares) <= 720 / 1.2, f"seconds per worker in each shard: {[round(s) for s in shares]}"


def test_the_slices_of_a_split_file_run_each_of_its_tests_once(tmp_path):
    name, k = next(iter(sw_shard.SPLIT.items()))
    assert all((TESTS / f).is_file() for f in sw_shard.SPLIT), "a split file that is gone leaves its entry behind"
    (tmp_path / name).write_text("import pytest\n@pytest.mark.parametrize('n', range(40))\ndef test_x(n):\n    pass\n")

    def collected(*extra):
        r = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", name, *extra],
                           cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env={**os.environ, "PYTHONPATH": str(REPO / "tools/testenv_plugin")})
        assert r.returncode in (0, 5), r.stdout + r.stderr
        return [line for line in r.stdout.splitlines() if "::" in line]

    whole = collected()
    slices = [collected("-p", "sw_shard", f"--sw-slice={name}#{j}/{k}") for j in range(1, k + 1)]
    assert len(whole) == 40 and all(slices) and sorted(t for s in slices for t in s) == sorted(whole)
    assert collected("-p", "sw_shard", *(f"--sw-slice={name}#{j}/{k}" for j in range(1, k + 1))) == whole


def test_the_workflow_runs_the_audit_group_and_every_other_suite_too():
    runs = _recipe_runs()
    commands = [cmd for _, cmd in runs]
    assert commands.count(f"--shard audit:${{{{ matrix.audit }}}}/{AUDIT_JOBS}") == 1, commands
    assert f"audit: {list(range(1, AUDIT_JOBS + 1))}" in _jobs()["server-audit"]
    assert "fail-fast: false" in _jobs()["server-audit"]
    rest = [cmd for cmd in commands if "--shard" not in cmd]
    assert len(rest) == 1, commands
    only = re.search(r"--only (\S+)", rest[0])
    assert only and set(only.group(1).split(",")) == {"pc-sync", "other", "get"}, rest[0]
    assert "--root" in rest[0] and "--lint" in rest[0]
    assert len(commands) == 3, commands     # the shards, the audits, the rest: nothing runs the server suite whole as well


def test_a_job_that_fails_is_not_allowed_to_pass():
    jobs = _jobs()
    assert "fail-fast: false" in jobs["server-shard"]       # one red shard must not hide what the others found
    assert "continue-on-error" not in FLOW
    gate = jobs["test"]       # the job a required check names
    needs = re.search(r"needs:\s*\[([^\]]*)\]", gate)
    assert needs, gate
    assert {x.strip() for x in needs.group(1).split(",")} == set(jobs) - {"test"}
    assert re.search(r"if:\s*\$\{\{\s*always\(\)\s*\}\}", gate), "without always() a failed job would skip the gate, which reads as passed"
    assert "!= success" in gate or '[ "$r" = success ] || exit 1' in gate
    for job, text in jobs.items():
        m = re.search(r"timeout-minutes:\s*(\d+)", text)
        assert m and int(m.group(1)) <= 30, job


def test_the_four_shards_are_balanced_and_exact():
    shards = sw_shard.shards(TESTS, 4, timings={})      # by line count: the table of measured times has its own tests
    whole = sw_shard.all_files(TESTS)
    assert _files(shards) == whole
    loads = [
        sum(sw_shard._weight((TESTS / f.split("#")[0]).read_bytes().replace(b"\r\n", b"\n"), f)
            / sw_shard.SPLIT.get(f.split("#")[0], 1) for f in s)
        for s in shards
    ]
    assert max(loads) < 2 * min(loads), f"shard imbalance: {loads}"
    demo_shard = next(i for i, s in enumerate(shards) if "test_demo_sealed.py" in s)
    assert not any(sw_shard._is_browser(f) for f in shards[demo_shard])


def test_audit_shards_cover_every_file_once():
    groups = sw_shard.audit_shards(TESTS, AUDIT_JOBS)
    assert all(groups)
    assert sorted(f for group in groups for f in group) == sw_shard.all_files(TESTS)


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="Linux recipe")
def test_audit_recipe_lists_exact_partition():
    for i, group in enumerate(sw_shard.audit_shards(TESTS, AUDIT_JOBS), 1):
        r = subprocess.run(["bash", str(REPO / "tools/testenv.sh"), "--shard", f"audit:{i}/{AUDIT_JOBS}", "--list"], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.split() == [f"tests/{f}" for f in group]


def _make_files(tmp_path, sizes):
    for name, lines in sizes.items():
        (tmp_path / name).write_text("def test_x():\n    pass\n" * (lines // 2))


def test_measured_times_balance_the_shards_better_than_line_counts(tmp_path):
    # a long file that runs fast and a short one that runs slow: by lines the slow file shares a shard with the long one
    _make_files(tmp_path, {"test_long_fast.py": 400, "test_short_slow.py": 20, "test_b.py": 100, "test_c.py": 100})
    times = {"server": {"test_long_fast.py": 5, "test_short_slow.py": 60, "test_b.py": 20, "test_c.py": 20}}
    by_lines = sw_shard.shards(tmp_path, 2, timings={})
    timed = sw_shard.shards(tmp_path, 2, timings=times)
    assert sorted(f for s in timed for f in s) == sorted(f for s in by_lines for f in s) == sw_shard.all_files(tmp_path)
    load = lambda groups: sorted(sum(times["server"][f] for f in g) for g in groups)
    assert max(load(timed)) < max(load(by_lines))


def test_a_file_with_no_measured_time_is_estimated_from_its_lines(tmp_path):
    _make_files(tmp_path, {"test_a.py": 100, "test_b.py": 100, "test_new.py": 400})
    times = {"server": {"test_a.py": 10, "test_b.py": 10}}          # 0.1 s a line, so the new file counts for about 40 s
    shards = sw_shard.shards(tmp_path, 2, timings=times)
    assert sorted(f for s in shards for f in s) == sw_shard.all_files(tmp_path)
    assert ["test_new.py"] in shards, shards


def test_the_audit_groups_follow_measured_times_and_still_cover_every_file_once(tmp_path):
    for name in ("test_hub_a.py", "test_hub_b.py", "test_hub_c.py"):
        (tmp_path / name).write_text("def test_x():\n    pass\n" * 10)
    (tmp_path / "test_plain.py").write_text("def test_x():\n    pass\n")
    groups = sw_shard.audit_shards(tmp_path, 2, timings={"audit": {"test_hub_a.py": 90, "test_hub_b.py": 40, "test_hub_c.py": 45}})
    assert sorted(f for g in groups for f in g) == sw_shard.all_files(tmp_path)
    assert any(g for g in groups if "test_hub_a.py" in g and "test_hub_b.py" not in g and "test_hub_c.py" not in g)


def test_a_missing_or_broken_timing_table_means_line_counts(tmp_path):
    assert sw_shard.load_timings(tmp_path / "nope.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert sw_shard.load_timings(bad) == {}
    bad.write_text("[1, 2]")
    assert sw_shard.load_timings(bad) == {}


def test_the_demo_file_still_keeps_the_browser_files_out_of_its_shard_with_timings():
    times = {"server": {f: 10.0 for f in sw_shard.all_files(TESTS)}}
    shards = sw_shard.shards(TESTS, 6, timings=times)
    assert _files(shards) == sw_shard.all_files(TESTS)
    demo = next(s for s in shards if "test_demo_sealed.py" in s)
    assert not any(sw_shard._is_browser(f) for f in demo)


def test_the_junit_to_timings_script_sums_per_file_and_averages_runs(tmp_path):
    for run, secs in (("r1", 4), ("r2", 8)):
        d = tmp_path / run / "junit-shard-1"
        d.mkdir(parents=True)
        (d / "server.xml").write_text(
            f'<testsuites><testsuite><testcase classname="tests.test_a" name="t1" time="{secs}"/>'
            f'<testcase classname="tests.test_a.TestX" name="t2" time="{secs}"/></testsuite></testsuites>')
        a = tmp_path / run / "junit-audit-1"
        a.mkdir()
        (a / "server-audit.xml").write_text('<testsuites><testsuite><testcase classname="tests.test_hub_v" name="t" time="3"/></testsuite></testsuites>')
        (d / "server-again.xml").write_text('<testsuites><testsuite><testcase classname="tests.test_a" name="t1" time="999"/></testsuite></testsuites>')
    table = sw_timings.build([tmp_path / "r1", tmp_path / "r2"])
    assert table == {"server": {"test_a.py": 12.0}, "audit": {"test_hub_v.py": 3.0}}


def test_the_workflow_does_not_run_the_suite_twice_for_one_commit():
    head = FLOW.split("\njobs:\n", 1)[0]
    assert "branches: ['**']" not in head, "a pull request branch would run on push and on pull_request, the whole suite twice"
    assert "pull_request:" in head and "workflow_call:" in head
    assert "'!v*'" in head, "a v* tag is tested through release.yml's workflow_call; the direct tag run would be a second copy"


def test_each_test_job_keeps_its_junit_for_the_timing_table():
    for job in ("server-shard", "server-audit"):
        text = _jobs()[job]
        assert "SPOOLWARDEN_TESTENV_RESULTS: ${{ runner.temp }}/sw-results" in text, job
        assert "upload-artifact@" in text and "sw-results/*.xml" in text, job


def test_the_timing_table_names_no_guarded_old_name():
    """tests/test_old_names.py counts old names in tools/, the table's own folder: a file named for one stays out of it."""
    assert ("spool" + "man") not in (REPO / "tools/testenv_plugin/sw_timings.json").read_text(encoding="utf-8").lower()
