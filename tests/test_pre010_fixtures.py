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
