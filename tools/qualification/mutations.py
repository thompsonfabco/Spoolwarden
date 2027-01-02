"""One controlled change per disposable source copy. Never edit the input tree."""
from dataclasses import dataclass
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil
import stat
import tempfile


@dataclass(frozen=True)
class Case:
    path: str  # relative product file
    blob: str  # reviewed raw Git blob
    line: int  # one-based product line
    before: str  # exact original line without indentation
    after: str  # replacement at the same indentation
    node: str  # one exact witness relative to its suite
    witness: str  # reviewed raw test blob
    assertion: int  # one-based failing test line


CASES = {  # fixed inputs, no caller-supplied patches
    "scope": Case(
        "server/spoolwarden/plugins/print_management/permissions.py",
        "9524c13393174c19f620487b7b49c49eae434871", 100,
        '("GET", re.compile(r"/reconciliation"), "production.reservations.view", 1),',
        '("GET", re.compile(r"/reconciliation"), "production.reservations.view", 2),',
        "tests/test_print_management_usage_links.py::test_mounted_usage_queue_runs_as_scoped_reader",
        "757b614a0f2b8e078481f28bbd8c613f3e6a5917", 308),
    "replay": Case(
        "server/spoolwarden/bridge/settlement.py",
        "f1dedd194445394125a7dffd6c197bfab4a090c3", 628,
        "row['state'] = UNCERTAIN", "row['state'] = PLANNED",
        "tests/test_enterprise_pg_print_settlement.py::"
        "test_each_deduction_and_its_event_are_made_once_over_two_restarts[marked-0-deduction_uncertain]",
        "1b5acc623bd6f3e4344476a520920d38db534aad", 38),
    "backup": Case(
        "pc-sync/sw_sync/sync_io.py", "5d300b20fd298bbc0adaeb8d802e4f09a4656684", 444,
        "if together:", "if False:",
        "tests/test_pcsync_older_version.py::test_held_incoming_backup_leaves_both_histories_in_place[2]",
        "75a5f1acd0dbffe6dda68d19af2965318cd21dba", 203),
}


def _raw_blob(data):
    return sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _inputs(root, case):
    suite = root / case.path.split("/")[0]
    test = suite / case.node.split("::")[0]
    data = (root / case.path).read_bytes()
    witness = test.read_bytes()
    if _raw_blob(data) != case.blob or _raw_blob(witness) != case.witness:
        raise ValueError("unreviewed source or witness")
    if not witness.splitlines()[case.assertion - 1].lstrip().startswith(b"assert "):
        raise ValueError("missing assertion")
    lines = data.splitlines(keepends=True)
    line = lines[case.line - 1]
    if line.strip() != case.before.encode() or case.before == case.after:
        raise ValueError("invalid mutation anchor")
    lines[case.line - 1] = line.replace(case.before.encode(), case.after.encode(), 1)
    return data, b"".join(lines), witness


@dataclass(frozen=True)
class Observation:
    node: str  # exact pytest node
    phases: tuple  # setup, call, teardown outcomes
    exit_code: int  # pytest exit status
    failure: tuple = ()  # exception name, suite-relative file and line


def classify(case, observed):
    """Only the nominated call assertion counts. Errors and skips never qualify."""
    if not isinstance(observed, Observation) or observed.node != case.node:
        return "infrastructure"
    if observed == Observation(case.node, ("passed", "passed", "passed"), 0):
        return "survived"
    if observed.phases != ("passed", "failed", "passed") or observed.exit_code != 1:
        return "infrastructure"
    expected = ("AssertionError", case.node.split("::")[0], case.assertion)
    return "detected" if observed.failure == expected else "unexpected failure"


def _inventory(manifest, digest):
    """Consume external git ls-tree -r bytes bound by an independent reviewer."""
    raw = Path(manifest).read_bytes()
    if sha256(raw).hexdigest() != digest or not raw.endswith(b"\n"):
        raise ValueError("unreviewed inventory")
    entries = {}
    for line in raw.decode("utf-8").splitlines():
        header, name = line.split("\t", 1)
        mode, kind, blob = header.split()
        if (kind != "blob" or mode not in ("100644", "100755") or name in entries
                or name.startswith('"') or "\\" in name or ":" in name
                or any(part in ("", ".", "..", ".git", "__pycache__") for part in name.split("/"))
                or name.endswith(".pyc")):
            raise ValueError(f"invalid inventory entry: {name}")
        entries[name] = (mode, blob)
        for parent in Path(name).parents:
            if parent != Path(".") and entries.setdefault(parent.as_posix(), None) is not None:
                raise ValueError(f"file used as directory: {parent}")
    return entries


def _verify(root, expected):
    """Reject path, kind, executable bit (POSIX) or raw byte drift, including extra inputs."""
    pending = [root]
    seen = set()
    while pending:
        path = pending.pop()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"redirected input: {path}")
        name = path.relative_to(root).as_posix()
        if path == root:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"invalid root: {root}")
            pending.extend(path.iterdir())
            continue
        if name not in expected:
            raise ValueError(f"unexpected input: {path}")
        seen.add(name)
        if expected[name] is None:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"changed directory: {path}")
            pending.extend(path.iterdir())
            continue
        mode, blob = expected[name]
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"invalid file: {path}")
        if os.name != "nt" and bool(info.st_mode & stat.S_IXUSR) != (mode == "100755"):
            raise ValueError(f"changed executable mode: {path}")
        if _raw_blob(path.read_bytes()) != blob:
            raise ValueError(f"changed input: {path}")
    missing = expected.keys() - seen
    if missing:
        raise ValueError(f"missing input: {root / min(missing)}")


def _run(source, scratch, key, manifest, digest, execute, copies):
    case = CASES[key]
    source = Path(source).absolute()
    scratch = Path(scratch).absolute()
    if (source.resolve(strict=True) != source or scratch.resolve(strict=True) != scratch
            or scratch.is_relative_to(source) or source.is_relative_to(scratch)):
        raise ValueError("redirected or overlapping roots")
    baseline = _inventory(manifest, digest)
    _verify(source, baseline)
    _, changed, _ = _inputs(source, case)
    mutant = baseline | {case.path: (baseline[case.path][0], _raw_blob(changed))}
    if mutant == baseline:
        raise ValueError("empty mutation")
    retained = {source: baseline}
    for arm, expected in (("control", baseline), ("mutation", mutant)):
        directory = Path(tempfile.mkdtemp(prefix=f"{key}-{arm}-", dir=scratch))
        root = directory / "source"
        copies.append(root)
        shutil.copytree(source, root, symlinks=True)
        _verify(root, baseline)
        if arm == "mutation":
            (root / case.path).write_bytes(changed)
        retained[root] = expected
        for path, inventory in retained.items():
            _verify(path, inventory)
        try:
            observed = execute(root, case)
        finally:
            for path, inventory in retained.items():
                _verify(path, inventory)
        result = classify(case, observed)
        if arm == "control" and result != "survived":
            return ("infrastructure" if result == "infrastructure" else "invalid"), copies
    return result, copies


def _observe(key):
    """Run in a fresh interpreter inside the copied suite."""
    from importlib.util import find_spec
    import pytest

    case = CASES[key]
    phases = []
    failure = []
    nodes = []

    class Capture:
        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            report = (yield).get_result()
            nodes.append(item.nodeid)
            phases.append((report.when, "xfail" if hasattr(report, "wasxfail") else report.outcome))
            if call.when == "call" and call.excinfo is not None:
                frame = call.excinfo.traceback[-1]
                failure.extend((call.excinfo.type.__name__, os.path.relpath(frame.path).replace("\\", "/"),
                                frame.lineno + 1))

    options = ["-p", "sw_pg"] if key != "backup" else []
    code = pytest.main([*options, "-p", "no:cacheprovider", case.node], plugins=[Capture()])
    module = ".".join(Path(case.path).with_suffix("").parts[1:])
    # The settlement witness imports its implementation in the restart children
    # through the same copied PYTHONPATH. The other two import it in this process.
    loaded = find_spec(module).origin if key == "replay" else getattr(sys.modules.get(module), "__file__", None)
    if (nodes != [case.node] * 3 or [when for when, _ in phases] != ["setup", "call", "teardown"]
            or not loaded or Path(loaded).resolve() != Path.cwd().parent / case.path):
        return 3
    with Path("../../observation").open("x", encoding="utf-8") as stream:
        json.dump([case.node, [outcome for _, outcome in phases], int(code), failure], stream)
    return int(code)


def _execute(root, case):
    key = next(name for name, item in CASES.items() if item == case)
    suite = root / case.path.split("/")[0]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(root / part) for part in
               ("server", "pc-sync", "tools/testenv_plugin")), PYTHONDONTWRITEBYTECODE="1")
    for name in list(env):
        if name.startswith("PYTEST_"):
            del env[name]
    env.update(PYTHONNOUSERSITE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    report = root.parent / "observation"
    if report.exists():
        raise ValueError("pre-existing observation")
    with (root.parent / "witness.log").open("xb") as log:
        child = subprocess.run([sys.executable, "-B", str(root / "tools" / "qualification" / "mutations.py"), "--observe", key],
                               cwd=suite, env=env, stdout=log, stderr=subprocess.STDOUT, check=False)
    if not report.is_file():
        return None
    with report.open(encoding="utf-8") as stream:
        node, phases, code, failure = json.load(stream)
    if code == child.returncode:
        return Observation(node, tuple(phases), code, tuple(failure))
    return None


def run(source, scratch, key, manifest, digest, execute=_execute):
    """Return a verdict and retained copy paths. Only detected is qualifying."""
    copies = []
    try:
        return _run(source, scratch, key, manifest, digest, execute, copies)
    except (ValueError, IndexError, KeyError) as exc:
        print(f"Invalid input: {exc}", file=sys.stderr)
        return "invalid", copies
    except OSError as exc:
        print(f"Infrastructure failure: {exc}", file=sys.stderr)
        return "infrastructure", copies


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--observe":
        sys.exit(_observe(sys.argv[2]))
    if len(sys.argv) != 6:
        sys.exit("Expected clean export, separate scratch, scope/replay/backup, inventory and reviewed SHA256")
    verdict, retained = run(*sys.argv[1:])
    print(verdict, *retained, sep="\n")
    sys.exit(0 if verdict == "detected" else 1)
