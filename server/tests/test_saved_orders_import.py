"""A saved order history that cannot be read is kept as it is: an import is refused and the display stays up."""
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import orders_import

NEW = json.dumps([{"order_id": "B1", "weight_g": "1000", "qty": "1"}])  # a valid order to import


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    return tmp_path


@pytest.mark.parametrize("content", [b'[{"id": "a"}', b"\xff\xfe\x00", b'"text"', b'{"orders": 3}', b'[{"id": "a"}, 7]',
                                     b"", pytest.param(b"[" * 100000, id="deeply-nested")])
def test_a_damaged_file_refuses_the_import_and_stays_as_it_is(state_env, content):
    path = orders_import.orders_path()
    path.write_bytes(content)
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json")
    assert err.value.code == "orders_unreadable" and err.value.status == 409
    assert str(path) in str(err.value) and "Repair it, or move it elsewhere" in str(err.value)
    assert path.read_bytes() == content
    assert orders_import.orders_damaged() is True


def test_one_odd_entry_still_shows_the_good_orders(state_env):
    orders_import.orders_path().write_text('[{"id": "a"}, null, {"id": "b"}]', encoding="utf-8")
    assert [o["id"] for o in orders_import.load_orders()] == ["a", "b"]
    assert orders_import.orders_damaged() is True and orders_import.summarize_orders()["count"] == 2


@pytest.mark.parametrize("content", [b'[{"id": "a"}', b'[{"id": "a"}, 7]'])
def test_replace_keeps_the_damaged_file_under_another_name(state_env, content):
    path = orders_import.orders_path()
    path.write_bytes(content)
    out = orders_import.import_orders(NEW, fmt="json", replace=True)
    kept = Path(out["kept_as"])  # where the old content is now
    assert kept.parent == path.parent and kept != path and kept.read_bytes() == content
    assert out["total"] == 1 and orders_import.orders_damaged() is False


def test_replace_of_a_readable_file_keeps_no_other_copy(state_env):
    orders_import.orders_path().write_text('[{"id": "old"}]', encoding="utf-8")
    out = orders_import.import_orders(NEW, fmt="json", replace=True)
    assert out["kept_as"] is None and out["total"] == 1


@pytest.mark.skipif(os.name == "nt" or getattr(os, "getuid", lambda: 0)() == 0, reason="folder modes (not for root)")
@pytest.mark.parametrize("replace", [False, True])
def test_a_folder_that_cannot_be_searched_refuses_by_name(state_env, replace):
    path = orders_import.orders_path()
    path.write_text("[]", encoding="utf-8")
    path.parent.chmod(0)
    try:
        with pytest.raises(orders_import.OrderImportError) as err:
            orders_import.import_orders(NEW, fmt="json", replace=replace)
        assert err.value.code == "orders_unreadable" and orders_import.orders_damaged() is True
    finally:
        path.parent.chmod(0o700)


def test_a_folder_in_the_files_place_refuses_the_import(state_env):
    orders_import.orders_path().mkdir()
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json")
    assert err.value.code == "orders_unreadable"


@pytest.mark.parametrize("content", ['[{"id": "old"}]', '{"orders": [{"id": "old"}]}'])
def test_a_readable_file_is_added_to(state_env, content):
    orders_import.orders_path().write_text(content, encoding="utf-8")
    assert orders_import.import_orders(NEW, fmt="json")["total"] == 2


def test_replace_names_the_kept_copy_by_time_and_counter(state_env, monkeypatch):
    path = orders_import.orders_path()
    names = []
    for content in (b"first", b"second"):
        path.write_bytes(content)
        kept = Path(orders_import.import_orders(NEW, fmt="json", replace=True)["kept_as"])
        assert kept.read_bytes() == content
        names.append(kept.name)
    assert len(set(names)) == 2
    assert all(re.fullmatch(r"orders\.json\.damaged-\d{8}T\d{6}Z-\d+", name) for name in names)


@pytest.mark.parametrize("step", ["write", "name", "swap"])
def test_a_full_disk_at_any_step_of_a_replace_leaves_the_file_as_it_was(state_env, monkeypatch, step):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")
    full = OSError(errno.ENOSPC, "No space left on device")
    real_replace, real_open = os.replace, os.open

    def failing_replace(src, dst, *args, **kwargs):
        if str(dst) == str(path) and step == "swap":
            raise full
        return real_replace(src, dst, *args, **kwargs)

    def failing_open(name, flags, *args, **kwargs):
        if step == "name" and ".copy-" in str(name):
            raise full
        return real_open(name, flags, *args, **kwargs)

    def failing(*args, **kwargs):
        raise full

    monkeypatch.setattr(os, "replace", failing_replace)
    monkeypatch.setattr(os, "open", failing_open)
    if step == "name":
        monkeypatch.setattr(os, "link", failing)
    if step == "write":
        monkeypatch.setattr(orders_import.pairing, "_write_atomic", failing)
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json", replace=True)
    monkeypatch.undo()
    assert err.value.code == "orders_not_saved" and "No space left on device" in str(err.value)
    assert path.read_bytes() == b"damaged"
    assert [p.name for p in path.parent.iterdir() if p.name.startswith("orders.json")] == ["orders.json"]


def test_a_file_system_without_hard_links_keeps_a_copy(state_env, monkeypatch):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")

    def refused(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refused)
    out = orders_import.import_orders(NEW, fmt="json", replace=True)
    assert Path(out["kept_as"]).read_bytes() == b"damaged" and out["total"] == 1


@pytest.mark.parametrize("content", ['[{"id": "old"}]', None])
def test_a_replace_of_the_damaged_only_refuses_a_history_that_is_not_damaged(state_env, content):
    path = orders_import.orders_path()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json", replace=True, only_damaged=True)
    assert err.value.code == ("orders_missing" if content is None else "orders_readable") and err.value.status == 409
    assert ("is missing" if content is None else "is readable again") in str(err.value)
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == content


def test_a_second_replace_after_the_first_one_leaves_the_history(state_env):
    orders_import.orders_path().write_bytes(b"damaged")
    orders_import.import_orders(NEW, fmt="json", replace=True, only_damaged=True)
    orders_import.import_orders(json.dumps([{"order_id": "B2", "weight_g": 1000}]), fmt="json")
    before = orders_import.orders_path().read_bytes()  # two orders by now
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json", replace=True, only_damaged=True)
    assert err.value.code == "orders_readable" and orders_import.orders_path().read_bytes() == before


def test_a_quantity_that_is_no_number_counts_as_unreadable(state_env):
    content = '[{"id": "g", "qty": "x"}, {"id": "h", "qty": [1]}, {"id": "a", "qty": 2}]'
    orders_import.orders_path().write_text(content, encoding="utf-8")
    assert [o["id"] for o in orders_import.load_orders()] == ["a"] and orders_import.orders_damaged() is True
    assert orders_import.summarize_orders()["total_spools"] == 2
    assert orders_import.summarize_orders([{"qty": "x", "price": 2.0}])["total_spools"] == 0


def test_a_folder_in_the_files_place_is_named_as_that(state_env):
    orders_import.orders_path().mkdir()
    assert orders_import.orders_is_folder() is True
    for replace in (False, True):
        with pytest.raises(orders_import.OrderImportError) as err:
            orders_import.import_orders(NEW, fmt="json", replace=replace, only_damaged=True)
        assert err.value.code == "orders_unreadable" and "is a folder" in str(err.value)
    assert [p.name for p in orders_import.orders_path().parent.iterdir()
            if p.name.startswith("orders.json")] == ["orders.json"]


# A child that replaces the damaged history and dies at its `stop`th file operation, before or after it
KILLED = """
import json, os, sys
from spoolwarden import orders_import

stop = int(sys.argv[1])
seen = [0]

def refused(*args, **kwargs):  # a file system without hard links
    raise OSError(1, "Operation not permitted")

def step():
    seen[0] += 1
    if seen[0] == stop:
        os._exit(9)

def wrap(real):
    def call(*args, **kwargs):
        step()
        out = real(*args, **kwargs)
        step()
        return out
    return call

for name in ("open", "write", "fsync", "close", "link", "replace", "rename", "unlink", "chmod", "fchmod", "fchown"):
    real = getattr(os, name)
    wrapped = wrap(real)
    for group in (os.supports_dir_fd, os.supports_follow_symlinks):
        if real in group:
            group.add(wrapped)
    setattr(os, name, wrapped)
if sys.argv[3] == "copy":
    os.link = refused
orders_import.import_orders(sys.argv[2], fmt="json", replace=True, only_damaged=True)
"""


@pytest.mark.skipif(os.name == "nt", reason="os._exit between POSIX file steps")
@pytest.mark.parametrize("how", ["link", "copy"])
def test_a_kill_at_any_step_of_a_replace_leaves_a_whole_history_file(state_env, how):
    path = orders_import.orders_path()
    env = dict(os.environ)  # carries the Hub folders to the children
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + os.pathsep + env.get("PYTHONPATH", "")
    seen = set()  # which of old and new a kill left
    for stop in range(1, 400):
        for left in path.parent.glob("orders.json*"):
            left.unlink()
        path.write_bytes(b"damaged")
        code = subprocess.run([sys.executable, "-c", KILLED, str(stop), NEW, how], env=env, timeout=60).returncode
        assert path.exists(), f"no orders.json after a kill at step {stop}"
        for kept in path.parent.glob("orders.json.damaged-*"):  # a kept name only ever holds the whole file
            assert kept.read_bytes() == b"damaged", stop
        content = path.read_bytes()
        if content == b"damaged":
            seen.add("old")
        else:
            assert [o["id"] for o in json.loads(content)] == [orders_import.parse_orders(NEW)[0]["id"]], stop
            seen.add("new")
        if code == 0:
            break
        assert code == 9
    assert code == 0 and seen == {"old", "new"}


def _refuse_links(monkeypatch):
    def refused(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refused)


def test_a_copy_never_takes_the_place_of_an_older_kept_file(state_env, monkeypatch):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")
    older = path.with_name("orders.json.damaged-older")  # a name already taken
    older.write_bytes(b"older")
    _refuse_links(monkeypatch)
    with pytest.raises(FileExistsError):
        orders_import._second_name(path, older)
    assert older.read_bytes() == b"older"
    assert sorted(p.name for p in path.parent.glob("orders.json*")) == ["orders.json", older.name]


def test_a_copy_is_synced_before_it_gets_its_name_and_only_the_owner_reads_it(state_env, monkeypatch):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")
    path.chmod(0o644)
    name = path.with_name("orders.json.damaged-x")  # the kept name
    synced = []  # whether the kept name existed at each sync
    real = os.fsync
    _refuse_links(monkeypatch)
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(name.exists()), real(fd)))
    orders_import._second_name(path, name)
    assert synced == [False] and name.read_bytes() == b"damaged"
    if os.name != "nt":
        assert name.stat().st_mode & 0o777 == 0o600


def test_a_copy_that_fails_leaves_nothing_behind(state_env, monkeypatch):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    _refuse_links(monkeypatch)
    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError):
        orders_import._second_name(path, path.with_name("orders.json.damaged-x"))
    assert [p.name for p in path.parent.glob("orders.json*")] == ["orders.json"]


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
def test_a_link_in_the_files_place_is_kept_as_a_link(state_env):
    path = orders_import.orders_path()
    target = path.with_name("elsewhere.json")  # what the link names
    target.write_bytes(b"damaged")
    path.symlink_to(target)
    kept = Path(orders_import.import_orders(NEW, fmt="json", replace=True)["kept_as"])
    assert kept.is_symlink() and os.readlink(kept) == str(target) and target.read_bytes() == b"damaged"


def test_an_endless_quantity_counts_as_unreadable(state_env):
    orders_import.orders_path().write_text('[{"id": "i", "qty": Infinity}, {"id": "a"}]', encoding="utf-8")
    assert [o["id"] for o in orders_import.load_orders()] == ["a"] and orders_import.orders_damaged() is True


@pytest.mark.skipif(os.name == "nt", reason="symbolic links")
def test_a_link_is_not_turned_into_a_copy_where_hard_links_are_refused(state_env, monkeypatch):
    path = orders_import.orders_path()
    target = path.with_name("elsewhere.json")  # what the link names
    target.write_bytes(b"damaged")
    path.symlink_to(target)
    _refuse_links(monkeypatch)
    with pytest.raises(orders_import.OrderImportError) as err:
        orders_import.import_orders(NEW, fmt="json", replace=True)
    assert err.value.code == "orders_not_saved" and path.is_symlink() and target.read_bytes() == b"damaged"
    assert [p.name for p in path.parent.glob("orders.json*")] == ["orders.json"]


@pytest.mark.parametrize("content", [b"damaged", b'[{"id": "old"}]'])
def test_an_unfinished_copy_is_removed_by_the_next_good_replace(state_env, content):
    path = orders_import.orders_path()
    path.write_bytes(content)
    part = path.with_name("orders.json.copy-0123abcd.part")  # left by a killed replace
    other = path.with_name("other.part")  # not a copy of the history
    for left in (part, other):
        left.write_bytes(b"dam")
    if content != b"damaged":
        orders_import.import_orders(NEW, fmt="json")
    assert part.exists()  # only a replace removes it
    orders_import.import_orders(NEW, fmt="json", replace=True)
    assert not part.exists() and other.exists()


# a replace that stops before the copy gets its name; argv: the orders, its "here" file, the "go on" file
PAUSED = """
import os, sys, time
from pathlib import Path
from spoolwarden import orders_import

def refused(*args, **kwargs):  # a file system without hard links
    raise OSError(1, "Operation not permitted")

real = os.rename

def rename(src, dst):
    Path(sys.argv[2]).touch()
    while not os.path.exists(sys.argv[3]):
        time.sleep(0.02)
    real(src, dst)

os.link, os.rename = refused, rename
orders_import.import_orders(sys.argv[1], fmt="json", replace=True)
"""


@pytest.mark.skipif(os.name == "nt", reason="the lock between processes is POSIX")
def test_the_copy_of_a_running_replace_is_not_touched(state_env, tmp_path):
    path = orders_import.orders_path()
    path.write_bytes(b"damaged")
    env = dict(os.environ)  # carries the Hub folders to the child
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + os.pathsep + env.get("PYTHONPATH", "")
    paused, go = tmp_path / "paused", tmp_path / "go"  # the child is mid-replace; it may go on
    child = subprocess.Popen([sys.executable, "-c", PAUSED, NEW, str(paused), str(go)], env=env)
    second = threading.Thread(target=orders_import.import_orders, args=(NEW, "json"), kwargs={"replace": True})
    try:
        until = time.monotonic() + 30  # for the child to get there
        while not paused.exists():
            assert child.poll() is None and time.monotonic() < until
            time.sleep(0.02)
        [part] = path.parent.glob("orders.json.copy-*.part")
        second.start()
        second.join(1)
        assert part.exists() and second.is_alive()
        go.touch()
        assert child.wait(30) == 0
    finally:
        go.touch()
        child.kill()
        child.wait()
        if second.ident:
            second.join(30)
    assert [p.read_bytes() for p in path.parent.glob("orders.json.damaged-*")] == [b"damaged"]
