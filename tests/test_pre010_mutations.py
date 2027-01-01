"""Offline controls for the disposable mutation harness. No product execution."""
from hashlib import sha1, sha256
from pathlib import Path
import shutil

import pytest


@pytest.fixture
def setup_case(request, tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "tools"))
    from qualification import mutations

    key = getattr(request, "param", "scope")
    case = mutations.CASES[key]
    source = tmp_path / "export"
    scratch = tmp_path / "runs"
    scratch.mkdir()
    names = [case.path, case.path.split("/")[0] + "/" + case.node.split("::")[0]]
    if key == "replay":
        names.append("server/tests/test_print_settlement.py")
    entries = []
    for name in sorted(names):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, path)
        data = path.read_bytes()
        blob = sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
        entries.append(f"100644 blob {blob}\t{name}\n")
    manifest = tmp_path / "reviewed"
    raw = "".join(entries).encode()
    manifest.write_bytes(raw)
    return mutations, key, source, scratch, manifest, sha256(raw).hexdigest()


def _pass(tool, case):
    return tool.Observation(case.node, ("passed", "passed", "passed"), 0)


def _failure(tool, case, *, offset=0, exception="AssertionError"):
    detail = (exception, case.node.split("::")[0], case.assertion + offset)
    return tool.Observation(case.node, ("passed", "failed", "passed"), 1, detail)


@pytest.mark.parametrize("setup_case", ["scope", "replay", "backup"], indirect=True)
def test_one_reviewed_change(setup_case):
    tool, key, source, scratch, manifest, digest = setup_case
    case = tool.CASES[key]
    original = (source / case.path).read_bytes()
    seen = []

    def observe(root, item):
        assert item == case and root.parent.parent == scratch.resolve()
        assert (source / case.path).read_bytes() == original
        seen.append(root)
        data = (root / item.path).read_bytes()
        if len(seen) == 1:
            assert data == original
            return _pass(tool, item)
        lines = original.splitlines(keepends=True)
        lines[item.line - 1] = lines[item.line - 1].replace(item.before.encode(), item.after.encode())
        assert data == b"".join(lines) != original
        return _failure(tool, item)

    verdict, copies = tool.run(source, scratch, key, manifest, digest, observe)
    assert verdict == "detected" and copies == seen and len(set(copies)) == 2
    assert (source / case.path).read_bytes() == (copies[0] / case.path).read_bytes() == original
    assert (copies[1] / case.path).read_bytes() != original
    # The backup witness has a single CRLF in Git. Even a line-ending-only
    # edit must fail the case pin independently of the inventory check.
    altered = source.parent / "altered"
    shutil.copytree(source, altered)
    witness = altered / case.path.split("/")[0] / case.node.split("::")[0]
    raw = witness.read_bytes()
    if key == "backup":
        assert raw.count(b"\r\n") == 1 and raw.count(b"\n") > 1
    for path, data in ((witness, raw), (altered / case.path, original)):
        changed = data.replace(b"\r\n", b"\n") if b"\r\n" in data else data.replace(b"\n", b"\r\n", 1)
        assert changed != data
        try:
            path.write_bytes(changed)
            with pytest.raises(ValueError, match="unreviewed source or witness"):
                tool._inputs(altered, case)
        finally:
            path.write_bytes(data)
    assert tool._inputs(altered, case) == (original, (copies[1] / case.path).read_bytes(), raw)


@pytest.mark.parametrize("scenario,expected", [
    ("green", "survived"), ("other line", "unexpected failure"), ("exception", "unexpected failure"),
    ("skipped", "infrastructure"), ("setup", "infrastructure"), ("teardown", "infrastructure"),
    ("missing", "infrastructure"), ("wrong node", "infrastructure"), ("timeout", "infrastructure"),
    ("changed witness", "invalid"),
])
def test_mutant_verdict(setup_case, scenario, expected):
    tool, key, source, scratch, manifest, digest = setup_case
    seen = []

    def observe(root, case):
        seen.append(root)
        if len(seen) == 1 or scenario == "green":
            return _pass(tool, case)
        if scenario == "timeout":
            raise TimeoutError()
        if scenario == "changed witness":
            (root / "server" / case.node.split("::")[0]).write_bytes(b"")
            return _failure(tool, case)
        return {
            "other line": _failure(tool, case, offset=1),
            "exception": _failure(tool, case, exception="RuntimeError"),
            "skipped": tool.Observation(case.node, ("passed", "skipped", "passed"), 0),
            "setup": tool.Observation(case.node, ("failed", "passed"), 1),
            "teardown": tool.Observation(case.node, ("passed", "failed", "failed"), 1),
            "missing": None,
            "wrong node": tool.Observation("other", ("passed", "passed", "passed"), 0),
        }[scenario]

    verdict, copies = tool.run(source, scratch, key, manifest, digest, observe)
    assert verdict == expected and len(copies) == 2
    assert all(root.is_dir() for root in copies)


def test_failed_control_never_creates_mutant(setup_case):
    tool, key, source, scratch, manifest, digest = setup_case
    verdict, copies = tool.run(source, scratch, key, manifest, digest, lambda root, case: _failure(tool, case))
    assert verdict == "invalid" and len(copies) == 1
    assert list(scratch.iterdir()) == [copies[0].parent]


@pytest.mark.parametrize("error", ["source", "witness", "overlap", "checkout", "unknown"])
def test_invalid_input_never_executes(setup_case, error):
    tool, key, source, scratch, manifest, digest = setup_case
    case = tool.CASES[key]
    if error == "source":
        (source / case.path).write_bytes(b"drift")
    elif error == "witness":
        (source / "server" / case.node.split("::")[0]).write_bytes(b"drift")
    elif error == "overlap":
        scratch = source
    elif error == "checkout":
        (source / ".git").touch()
    else:
        key = "unknown"
    assert tool.run(source, scratch, key, manifest, digest, lambda *_: pytest.fail("unexpected execution")) == ("invalid", [])


def _drift(root, action):
    helper = root / "server/tests/test_print_settlement.py"
    if action == "edit":
        data = helper.read_bytes()
        original = b'return [r["spool"] for r in rows]'
        assert data.count(original) == 1
        helper.write_bytes(data.replace(original, b"return []"))
    elif action == "remove":
        helper.unlink()
    elif action == "add":
        (helper.parent / "unexpected.py").touch()
    elif action == "type":
        helper.unlink()
        helper.mkdir()
    elif action == "redirect":
        target = root.parent / "outside"
        helper.rename(target)
        helper.symlink_to(target)


@pytest.mark.parametrize("setup_case", ["replay"], indirect=True)
@pytest.mark.parametrize("action", ["edit", "remove", "add", "type"])
@pytest.mark.parametrize("where", ["export", "control", "mutant", "earlier copy"])
def test_dependency_drift_withholds_detection(setup_case, action, where):
    tool, key, source, scratch, manifest, digest = setup_case
    seen = []

    def observe(root, case):
        seen.append(root)
        if len(seen) == 1:
            if where in ("export", "control"):
                _drift(source if where == "export" else root, action)
            return _pass(tool, case)
        assert where in ("mutant", "earlier copy")
        _drift(root if where == "mutant" else seen[0], action)
        return _failure(tool, case)

    verdict, copies = tool.run(source, scratch, key, manifest, digest, observe)
    assert verdict == "invalid" and seen == copies
    assert len(seen) == (1 if where in ("export", "control") else 2)
    assert all(path.is_dir() for path in copies)


@pytest.mark.parametrize("setup_case", ["replay"], indirect=True)
def test_second_copy_checked_before_dispatch(setup_case, monkeypatch):
    tool, key, source, scratch, manifest, digest = setup_case
    copytree = shutil.copytree
    calls = []

    def corrupt(src, dst, *args, **kwargs):
        result = copytree(src, dst, *args, **kwargs)
        if src == source and calls:
            _drift(dst, "edit")
        return result

    def observe(root, case):
        calls.append(root)
        return _pass(tool, case)

    monkeypatch.setattr(shutil, "copytree", corrupt)
    verdict, copies = tool.run(source, scratch, key, manifest, digest, observe)
    assert verdict == "invalid" and len(copies) == 2 and calls == copies[:1]


@pytest.mark.parametrize("setup_case", ["replay"], indirect=True)
def test_reject_rebound_inventory(setup_case):
    tool, key, source, scratch, manifest, digest = setup_case
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    assert tool.run(source, scratch, key, manifest, digest, lambda *_: pytest.fail("unbound")) == ("invalid", [])


@pytest.mark.parametrize("setup_case", ["replay"], indirect=True)
def test_redirected_dependency(setup_case):
    import os
    tool, key, source, scratch, manifest, digest = setup_case
    if os.name == "nt":
        import _winapi
        folder = source / "server/tests"
        displaced = folder.rename(source.parent / "outside")
        _winapi.CreateJunction(str(displaced), str(folder))
    else:
        _drift(source, "redirect")
    assert tool.run(source, scratch, key, manifest, digest, lambda *_: pytest.fail("redirect")) == ("invalid", [])


def test_separate_output_survives(setup_case):
    tool, key, source, scratch, manifest, digest = setup_case
    seen = []

    def observe(root, case):
        seen.append(root)
        (root.parent / "witness.log").write_bytes(b"retained")
        return _pass(tool, case) if len(seen) == 1 else _failure(tool, case)

    verdict, copies = tool.run(source, scratch, key, manifest, digest, observe)
    assert verdict == "detected" and len(copies) == 2
    assert all((root.parent / "witness.log").read_bytes() == b"retained" for root in copies)
