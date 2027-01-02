"""Real worker directories and isolated Python children, with no product dependency."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools"))
    from qualification.fixtures import isolated
    return isolated


@pytest.mark.parametrize("worker", ["", "../escape", "a/b", "a\\b", "C:", ".", "w" * 33, None])
def test_worker_must_be_a_label(isolated, tmp_path, worker):
    with pytest.raises(ValueError), isolated(tmp_path, worker=worker, mode="HOME"):
        pytest.fail("invalid worker admitted")
    assert not list(tmp_path.iterdir())


def test_reject_implicit_mode_and_unscoped_paths(isolated, tmp_path):
    for parent, mode in [(tmp_path, "home"), (tmp_path, None), (Path("."), "HOME"),
                         (tmp_path / "..", "HOME"), (Path(tmp_path.anchor), "HOME")]:
        with pytest.raises(ValueError), isolated(parent, worker="w", mode=mode):
            pytest.fail("unsafe allocation")


def test_child_environment_ignores_ambient_search_paths(isolated, tmp_path, monkeypatch):
    with isolated(tmp_path, worker="env", mode="HOME") as box:
        clean = box.environment()
        for key in ("LD_LIBRARY_PATH", "LD_PRELOAD", "LD_AUDIT", "DYLD_LIBRARY_PATH",
                    "DYLD_INSERT_LIBRARIES", "PATH", "PYTHONHOME", "PYTHONPATH", "PGDATABASE"):
            monkeypatch.setenv(key, f":.:{box.root}:$ORIGIN:{box.root}::")
        assert box.environment() == clean
        assert not any(k.startswith(("LD_", "DYLD_")) and k != "LD_LIBRARY_PATH" for k in clean)
        if "LD_LIBRARY_PATH" in clean:
            assert sys.platform == "linux"
            assert clean["LD_LIBRARY_PATH"] == str(Path("/proc/self/exe").resolve(strict=True).parent.parent / "lib")
        if os.name == "nt":
            assert clean["WINDIR"] == clean["SYSTEMROOT"] == os.environ["SYSTEMROOT"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux runtime mapping")
def test_only_trusted_mapped_runtime_is_eligible(isolated, tmp_path, monkeypatch):
    from qualification import fixtures

    # Model a private tool cache without installing or loading a substitute library.
    base = Path("/opt/fixture-tool/Python/3.12.16/x64")
    binary = base / "bin/python3.12"
    soname = "libpython3.12.so.1.0"
    library = base / "lib" / soname
    row = f"1000-2000 r-xp 0000 08:02 27 {library}\n"
    modes = {binary: 0o100755, library: 0o100644}
    original = Path.lstat

    def info(path):
        if path in modes or path in library.parents or path == binary.parent:
            return os.stat_result((modes.get(path, 0o40755), 27, os.makedev(8, 2), 1, 0, 0, 0, 0, 0, 0))
        return original(path)

    monkeypatch.setattr(Path, "lstat", info)
    monkeypatch.setattr(Path, "samefile", lambda path, other: path == binary and other == "/proc/self/exe")

    def select(rows=(row,), prefix=base, program=binary, root=tmp_path):
        return fixtures._runtime_library(prefix, program, soname, rows, root)

    assert select((row, row)) == str(base / "lib")
    assert select(()) is None
    assert select((row.replace("08:02", "08:03"),)) is None
    assert select((row.replace(" 27 ", " 28 "),)) is None
    assert select((row, row.replace(str(base), "/other"))) is None
    assert select((row.rstrip() + " (deleted)\n",)) is None
    assert select(program=base / "bin/other") is None
    assert select(root=base.parent) is None
    assert select(prefix=Path(fixtures.__file__).resolve().parents[2] / "tool") is None
    assert select(prefix=tmp_path / "tool") is None
    for prefix in ("relative", "/x/../y", "/x:y", "/x;y", "/$ORIGIN"):
        assert select(prefix=Path(prefix)) is None
    for path, mode in ((library.parent, 0o40777), (base.parent, 0o40775),
                       (library, 0o120777), (binary, 0o100777)):
        with monkeypatch.context() as patch:
            patch.setitem(modes, path, mode)
            assert select() is None

    def replaced():
        yield row
        modes[library.parent] = 0o120777

    assert select(replaced()) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux tool-cache alias")
def test_tool_cache_alias_never_becomes_a_loader_path(isolated, tmp_path, monkeypatch):
    from qualification import fixtures

    # A real intermediate link, as in a venv whose home names another runner's
    # tool cache. No Python or library is executed from this synthetic tree.
    tool = tmp_path / "runner" / "_work" / "_tool"
    suffix = Path("Python/3.12.16/x64")
    physical = tool / suffix
    program = physical / "bin/python3.12"
    library = physical / "lib/libpython3.12.so.1.0"
    for path in (program, library):
        path.parent.mkdir(parents=True)
        path.touch()
    alias = tmp_path / "runner-5" / "_work" / "_tool"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(tool, target_is_directory=True)
    logical = alias / suffix
    assert logical != physical and logical.samefile(physical)
    info = library.stat()
    device = f"{os.major(info.st_dev):x}:{os.minor(info.st_dev):x}"
    row = f"1000-2000 r-xp 0000 {device} {info.st_ino} {library}\n"
    original = Path.lstat
    writable = {alias.parent}

    def metadata(path):
        # Model protected physical ancestry even under a shared pytest temp
        # parent. Keep actual inode, device and file type, including links.
        data = list(original(path))
        data[0] = (data[0] & ~0o022) | (0o020 if path in writable else 0)
        return os.stat_result(data)

    def select(prefix=logical, mapping=row, fixture=tmp_path / "case"):
        return fixtures._runtime_library(prefix, program, library.name, [mapping], fixture)

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(Path, "samefile", lambda path, other: path == program and other == "/proc/self/exe")
    assert select() == select(physical) == str(library.parent)
    assert select(mapping=row.replace(str(physical), str(logical))) is None
    assert select(fixture=tool) is None
    assert select(fixture=alias.parent) is None
    writable.add(tool.parent)
    assert select() is None
    writable.clear()
    other = tmp_path / "another" / suffix
    other.mkdir(parents=True)
    alias.unlink()
    alias.symlink_to(tmp_path / "another", target_is_directory=True)
    assert select() is None
    alias.unlink()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux shared Python loader")
def test_relocated_python_child(isolated, tmp_path, record_testsuite_property):
    """A copied venv launcher loses its installation-relative library lookup."""
    import shutil

    require_gap = os.environ.get("PRE010_REQUIRE_LOADER_GAP") == "1"
    if require_gap:
        assert sys.version_info[:3] == (3, 12, 16)
    original = Path("/proc/self/exe").resolve(strict=True)
    with isolated(tmp_path, worker="relocated", mode="HOME") as parent:
        with parent.child() as child:
            scripts = child.root / "bin"
            scripts.mkdir(mode=0o700)
            copy = scripts / "python"
            shutil.copyfile(original, copy)
            copy.chmod(0o700)
            (child.root / "pyvenv.cfg").write_text(
                f"home = {original.parent}\ninclude-system-site-packages = false\n", encoding="utf-8")
            env = child.environment()
            witness = """
import os, sys, tempfile
from pathlib import Path
print("entered", flush=True)
assert sys.flags.isolated and sys.dont_write_bytecode
assert Path.home() == Path.cwd() / "home"
assert Path(tempfile.gettempdir()) == Path.cwd() / "tmp"
assert sys.version.split()[0] == sys.argv[1]
if "LD_LIBRARY_PATH" in os.environ:
    path = Path(os.environ["LD_LIBRARY_PATH"]) / sys.argv[2]
    info = path.stat()
    rows = [line.split(None, 5) for line in Path("/proc/self/maps").read_bytes().splitlines()]
    assert any(len(r) == 6 and r[5] == os.fsencode(path) and int(r[4]) == info.st_ino
               and tuple(int(x, 16) for x in r[3].split(b":")) == (os.major(info.st_dev), os.minor(info.st_dev))
               for r in rows)
"""
            name = f"libpython{sys.version_info.major}.{sys.version_info.minor}{sys.abiflags}.so.1.0"

            def launch(mapping):
                return subprocess.run([str(copy), "-I", "-B", "-c", witness, sys.version.split()[0], name],
                                      env=mapping, cwd=child.root, stdin=subprocess.DEVNULL,
                                      capture_output=True, timeout=60, check=False)

            assert copy.read_bytes() == original.read_bytes()
            bare = {k: v for k, v in env.items() if k != "LD_LIBRARY_PATH"}
            before = launch(bare)
            record_testsuite_property("pre010_loader_negative_exit", before.returncode)
            if require_gap or before.returncode:
                assert before.returncode == 127 and not before.stdout, before
                assert f"{name}: cannot open shared object file".encode() in before.stderr
                physical = original.parent.parent
                assert Path(sys.base_prefix).resolve(strict=True) == physical
                assert env == {**bare, "LD_LIBRARY_PATH": str(physical / "lib")}
                record_testsuite_property("pre010_loader_base", sys.base_prefix)
                record_testsuite_property("pre010_loader_physical", str(physical))
            after = launch(env)
            record_testsuite_property("pre010_loader_positive_exit", after.returncode)
            assert after.returncode == 0 and after.stdout == b"entered\n", after
            assert copy.read_bytes() == original.read_bytes()
        assert not child.root.exists()


def test_concurrent_invocations_and_children(isolated, tmp_path, monkeypatch):
    monkeypatch.setenv("PGDATABASE", "not-a-fixture")
    monkeypatch.setenv("PYTHONPATH", "not-a-fixture")
    before = {name: os.environ.get(name) for name in ("HOME", "TEMP", "APPDATA", "PGDATABASE", "PYTHONPATH")}
    barrier = Barrier(4, timeout=60)

    def run(index):
        with isolated(tmp_path, worker=f"gw{index % 2}", mode="HOME") as parent:
            env = parent.environment()
            assert all(key not in env for key in ("PGDATABASE", "PYTHONPATH"))
            env["HOME"] = "changed"
            assert parent.environment()["HOME"] != env["HOME"]
            marker = Path(env["XDG_DATA_HOME"]) / "owner"
            with marker.open("x") as stream:
                stream.write(str(index))
            with parent.child() as child:
                assert child.worker == parent.worker and child.mode == parent.mode
                assert child.root.parent == parent.root
                barrier.wait()
                subprocess.run([sys.executable, "-I", "-B", "-c", """
import os, tempfile
from pathlib import Path
root = Path.cwd()
assert Path.home() == root / "home"
assert Path(tempfile.gettempdir()) == root / "tmp"
assert "PGDATABASE" not in os.environ and "PYTHONPATH" not in os.environ
for key in ("APPDATA", "LOCALAPPDATA", "ProgramFiles", "ProgramW6432", "ProgramFiles(x86)",
            "USERPROFILE", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
    assert Path(os.environ[key]).resolve(strict=True).parent == root
with (Path(os.environ["XDG_DATA_HOME"]) / "owner").open("x") as target:
    target.write("child")
"""], cwd=child.root, env=child.environment(), check=True, timeout=60)
                assert (child.root / "data/owner").read_text() == "child"
                barrier.wait()
            assert not child.root.exists()
            assert marker.read_text() == str(index)
            return parent.root

    with ThreadPoolExecutor(max_workers=4) as pool:
        roots = list(pool.map(run, range(4)))
    assert len(set(roots)) == 4 and not list(tmp_path.iterdir())
    assert {name: os.environ.get(name) for name in before} == before


def test_interrupt_and_fresh_restart(isolated, tmp_path):
    with pytest.raises(KeyboardInterrupt), isolated(tmp_path, worker="gw0", mode="LEGACY_SPLIT") as first:
        with first.child() as nested:
            (nested.root / "tmp/partial").touch()
            raise KeyboardInterrupt
    assert not first.root.exists()
    with isolated(tmp_path, worker="gw0", mode="ENTERPRISE_PG") as second:
        assert second.root != first.root and second.mode == "ENTERPRISE_PG"
        assert not list((second.root / "tmp").iterdir())
    with pytest.raises(FileNotFoundError):
        second.environment()


def test_replaced_root_is_preserved(isolated, tmp_path):
    with pytest.raises(RuntimeError, match="replaced"), isolated(tmp_path, worker="w", mode="HOME") as box:
        box.root.rename(tmp_path / "original")
        box.root.mkdir()
        (box.root / "foreign").touch()
    assert (box.root / "foreign").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation requires Windows privileges")
def test_redirected_parent_and_nested_link(isolated, tmp_path):
    target = tmp_path / "other"
    target.mkdir()
    marker = target / "untouched"
    marker.touch()
    link = tmp_path / "alias"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError), isolated(link, worker="w", mode="HOME"):
        pytest.fail("redirected parent")
    with pytest.raises(ValueError, match="redirected"), isolated(tmp_path, worker="w", mode="HOME") as box:
        (box.root / "home").rmdir()
        (box.root / "home").symlink_to(target, target_is_directory=True)
        with pytest.raises(ValueError):
            box.environment()
    assert marker.exists()


def test_abrupt_child_does_not_poison_next_child(isolated, tmp_path):
    with isolated(tmp_path, worker="gw0", mode="HOME") as parent:
        with parent.child() as interrupted:
            result = subprocess.run([sys.executable, "-I", "-B", "-c", """
import os
from pathlib import Path
Path("data/partial").touch()
os._exit(19)
"""], cwd=interrupted.root, env=interrupted.environment(), timeout=60)
            assert result.returncode == 19
            assert (interrupted.root / "data/partial").exists()
        assert not interrupted.root.exists()
        with parent.child() as restarted:
            assert not (restarted.root / "data/partial").exists()
        assert not list((parent.root / "data").iterdir())


@pytest.mark.parametrize("caught", [False, True])
def test_parent_preserves_refused_child(isolated, tmp_path, caught):
    with pytest.raises(RuntimeError, match="preserved" if caught else "replaced"):
        with isolated(tmp_path, worker="w", mode="HOME") as parent:
            try:
                with parent.child() as child:
                    (child.root / "original").touch()
                    displaced = child.root.rename(parent.root / "displaced")
                    child.root.mkdir()
                    marker = child.root / "foreign"
                    marker.touch()
            except RuntimeError as exc:
                assert "replaced" in str(exc)
                if not caught:
                    raise
    assert marker.is_file() and (displaced / "original").is_file()


def test_sibling_checks_displaced_child_before_first_cleanup(isolated, tmp_path):
    with pytest.raises(RuntimeError, match="replaced"):
        with isolated(tmp_path, worker="w", mode="HOME") as parent:
            with parent.child() as first, parent.child() as second:
                (first.root / "owned").touch()
                moved = first.root.rename(second.root / "displaced")
                first.root.mkdir()
                (first.root / "foreign").touch()
    assert (first.root / "foreign").is_file() and (moved / "owned").is_file()


def test_delayed_child_rejects_recreated_parent(isolated, tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="preserved"):
        with isolated(tmp_path, worker="w", mode="HOME") as parent:
            pending = parent.child()
            parent.root.rename(tmp_path / "displaced")
            parent.root.mkdir()
            with monkeypatch.context() as patch:
                patch.setattr("tempfile.mkdtemp", lambda **kw: pytest.fail("attempted allocation"))
                with pytest.raises(RuntimeError, match="replaced"), pending:
                    pytest.fail("entered replacement")
            assert not list(parent.root.iterdir())
    assert not list(parent.root.iterdir())


def test_delayed_child_checks_grandparent_even_when_parent_inode_survives(isolated, tmp_path):
    with pytest.raises(RuntimeError, match="replaced"):
        with isolated(tmp_path, worker="w", mode="HOME") as outer:
            with outer.child() as inner:
                pending = inner.child()
                displaced = outer.root.rename(tmp_path / "displaced")
                outer.root.mkdir()
                (displaced / inner.root.name).rename(inner.root)
                before = set(inner.root.iterdir())
                with pending:
                    pytest.fail("entered under changed ancestor")
    assert set(inner.root.iterdir()) == before
    assert displaced.exists()


def test_delayed_child_after_retirement(isolated, tmp_path):
    with isolated(tmp_path, worker="w", mode="HOME") as parent:
        pending = parent.child()
    parent.root.mkdir()
    with pytest.raises(FileNotFoundError, match="retired"), pending:
        pytest.fail("entered expired context")
    assert not list(parent.root.iterdir())


def _redirect(alias, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(alias))
    else:
        alias.symlink_to(target, target_is_directory=True)


def test_sibling_refuses_before_removing_nested_link_target(isolated, tmp_path):
    with pytest.raises(ValueError, match="redirected"):
        with isolated(tmp_path, worker="w", mode="HOME") as parent:
            with parent.child() as first, parent.child() as second:
                marker = second.root / "owned"
                marker.touch()
                alias = first.root / "data" / "link"
                _redirect(alias, second.root)
    assert marker.is_file() and alias.samefile(second.root)


@pytest.mark.parametrize("location", ["root", "nested"])
def test_nested_redirection_preserves_evidence(isolated, tmp_path, location):
    target = tmp_path / "target"
    target.mkdir()
    marker = target / "foreign"
    marker.touch()
    with pytest.raises(RuntimeError, match="preserved"):
        with isolated(tmp_path, worker="w", mode="HOME") as parent:
            with pytest.raises(ValueError, match="redirected"):
                with parent.child() as child:
                    (child.root / "original").touch()
                    saved = child.root
                    if location == "root":
                        saved = child.root.rename(parent.root / "saved")
                        alias = child.root
                    else:
                        alias = child.root / "data" / "nested"
                    _redirect(alias, target)
    assert marker.is_file() and (saved / "original").is_file()
    assert alias.samefile(target)


def test_clean_nested_siblings_retire_in_order(isolated, tmp_path):
    with isolated(tmp_path, worker="w", mode="HOME") as parent:
        with parent.child() as first:
            with parent.child() as second, second.child() as nested:
                (nested.root / "data" / "owned").touch()
            assert not nested.root.exists() and not second.root.exists()
            assert first.environment()["HOME"] == str(first.root / "home")
        assert not first.root.exists()
    assert not list(tmp_path.iterdir())
