"""A preset install that was stopped, or whose folder moved, always has a way on that changes no preset."""
from dataclasses import replace
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest

from sw_sync import __main__ as cli, export_install, prusa, store, sync_slicers

TAG = "v0.8.2"  # the release whose receipts must be freed, and which must read them again
ONE, TWO = "Spoolwarden 1 PLA.ini", "Spoolwarden 2 PLA.ini"  # the presets the Hub offers
HINT = "spoolwarden-sync recover --target prusa --reconcile"  # the command a refusal ends with
CHILD_EXIT = 7  # the child ended where it was told to


def _preset(temperature):
    return f"filament_type = PLA\ntemperature = {temperature}\nfirst_layer_temperature = {temperature}\n".encode()


class World:
    """One PC with the real `prusa` adapter pointed at a temporary folder, and a Hub that offers two presets."""

    def __init__(self, root, monkeypatch, capsys=None):
        self.root, self.capsys = Path(root), capsys
        self.live = self.root / "slicer" / "filament"  # today's preset folder
        self.open = False  # whether the slicer is running
        self.files = {ONE: _preset(210), TWO: _preset(220)}
        self.state = self.root / "local" / store.OLD_DATA_NAME / "native-installs"  # where this PC keeps receipts
        self.ledger = self.state / "prusa.json"
        adapter = replace(prusa.ADAPTER, destination=lambda: self.live, running=lambda: self.open)
        self.adapter = adapter
        row = {"target": "prusa", "format": "ini", "files": 2, "version": 1, "schema_version": 1,
               "manifest_sha256": "0" * 64}
        hub = SimpleNamespace(export_state=lambda: {"stamp": "1", "exports": [row]},
                              export=lambda *args, **kwargs: dict(self.files))
        monkeypatch.setattr(sync_slicers, "native_adapters", lambda: {"prusa": self.adapter})
        monkeypatch.setattr(store, "load_config", lambda dirs: {"host": "hub", "fp": "pin"})
        monkeypatch.setattr(store, "active_token", lambda dirs: "paired")
        monkeypatch.setattr(cli.client, "Client", lambda *args: hub)

    def main(self, *args):
        code = cli.main(["--localappdata", str(self.root / "local"), *args])
        return code, self.capsys.readouterr().out if self.capsys else ""

    def plan(self):
        return self.main("exports", "--target", "prusa", "--plan")

    def install(self):
        return self.main("exports", "--target", "prusa", "--install")

    def recover(self, apply=False):
        return self.main("recover", "--target", "prusa", "--reconcile", *(["--apply"] if apply else []))

    def receipt(self):
        return json.loads(self.ledger.read_bytes())

    def aside(self):
        return sorted(self.state.glob("prusa.json.old-*"))


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    made = World(tmp_path, monkeypatch, capsys)
    made.live.mkdir(parents=True)
    return made


def _tree(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def _die_while_writing(root):
    """Run in the child: install, and end the process with half of the first new preset written."""
    with pytest.MonkeyPatch.context() as patch:
        world = World(root, patch)
        real = Path.open

        def opened(path, mode="r", *args, **kwargs):
            handle = real(path, mode, *args, **kwargs)
            if mode == "xb":
                write = handle.write

                def half(data):
                    write(data[:len(data) // 2])
                    handle.flush()
                    os._exit(CHILD_EXIT)

                handle.write = half
            return handle

        patch.setattr(Path, "open", opened)
        world.install()


def _killed_install(world):
    here = Path(__file__).resolve().parent
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(here), str(here.parent), *sys.path]))
    got = subprocess.run([sys.executable, "-c", "import sys, test_install_recovery as t; "
                          "t._die_while_writing(sys.argv[1])", str(world.root)], env=env, capture_output=True, text=True,
                         timeout=120)
    assert got.returncode == CHILD_EXIT, got.stdout + got.stderr


def test_killed_while_writing_a_new_preset(world):
    _killed_install(world)
    half = (world.live / ONE).read_bytes()
    assert half == world.files[ONE][:len(world.files[ONE]) // 2]
    code, out = world.install()
    assert code == 1 and ONE in out and out.strip().endswith(HINT)
    before = world.ledger.read_bytes()
    code, out = world.recover()
    assert code == 1 and out.startswith("conflict: ") and ONE in out and "--apply" in out
    assert world.ledger.read_bytes() == before and (world.live / ONE).read_bytes() == half
    code, out = world.recover(apply=True)
    assert code == 0 and out.startswith("conflict: ") and "delete it and install again" in out
    assert world.receipt()["pending"] is None and (world.live / ONE).read_bytes() == half
    code, out = world.install()
    assert code == 1 and f"conflict: {ONE}" in out and f"create: {TWO}" in out
    assert (world.live / ONE).read_bytes() == half and (world.live / TWO).read_bytes() == world.files[TWO]
    (world.live / ONE).unlink()
    assert world.install()[0] == 0
    assert (world.live / ONE).read_bytes() == world.files[ONE]


def test_edit_during_an_open_update_stays(world, monkeypatch):
    assert world.install()[0] == 0
    world.files = {ONE: _preset(211), TWO: _preset(221)}
    real = store._write_atomic

    def killed(path, data, *args):
        if path == world.live / ONE:
            raise KeyboardInterrupt  # the process ends here: nothing after it runs
        return real(path, data, *args)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_atomic", killed)
        with pytest.raises(KeyboardInterrupt):
            world.install()
    world.capsys.readouterr()
    mine = b"filament_type = PLA\ntemperature = 199\nfirst_layer_temperature = 199\n"
    (world.live / ONE).write_bytes(mine)
    for step in (world.plan, world.install, world.recover, lambda: world.recover(apply=True)):
        step()
        assert (world.live / ONE).read_bytes() == mine
    assert world.receipt()["pending"] is None
    code, out = world.install()
    assert code == 1 and f"conflict: {ONE}" in out and f"update: {TWO}" in out
    assert (world.live / ONE).read_bytes() == mine and (world.live / TWO).read_bytes() == world.files[TWO]


@pytest.mark.parametrize("action", ["create", "update"])
def test_out_of_space_leaves_nothing_open(world, monkeypatch, action):
    if action == "update":
        assert world.install()[0] == 0
    old = _tree(world.live)
    world.files = {ONE: _preset(211), TWO: _preset(221)}
    full = OSError(errno.ENOSPC, "No space left on device")
    with monkeypatch.context() as patch:
        if action == "create":
            real_open = Path.open

            def opened(path, mode="r", *args, **kwargs):
                handle = real_open(path, mode, *args, **kwargs)
                if mode == "xb":
                    write = handle.write

                    def half(data):
                        write(data[:len(data) // 2])
                        raise full

                    handle.write = half
                return handle

            patch.setattr(Path, "open", opened)
        else:
            real = store._write_atomic

            def write_atomic(path, data, *args):
                if path.parent == world.live:
                    raise full
                return real(path, data, *args)

            patch.setattr(store, "_write_atomic", write_atomic)
        code, out = world.install()
    assert code == 1 and "could not be written" in out and "No space left" in out and "pairing" not in out
    assert _tree(world.live) == old
    assert world.receipt()["pending"] is None
    assert world.install()[0] == 0
    assert _tree(world.live) == world.files


def test_preset_that_appears_before_the_create_is_not_removed(world, monkeypatch):
    real = export_install._save
    theirs = b"filament_type = PETG\n"

    def save(ledger, record):
        real(ledger, record)
        if record["pending"] and record["pending"]["name"] == ONE:
            (world.live / ONE).write_bytes(theirs)

    with monkeypatch.context() as patch:
        patch.setattr(export_install, "_save", save)
        code, out = world.install()
    assert code == 1 and "could not be written" in out
    assert (world.live / ONE).read_bytes() == theirs


def test_moved_folder_keeps_edits_and_deletions(world):
    third = "Spoolwarden 3 PLA.ini"
    world.files[third] = _preset(230)
    fourth = "Spoolwarden 4 PLA.ini"
    world.files[fourth] = _preset(240)
    assert world.install()[0] == 0
    moved = world.root / "moved" / "filament"
    moved.parent.mkdir()
    shutil.move(world.live, moved)
    old, world.live = world.live, moved
    (moved / TWO).write_bytes(b"filament_type = PLA\ntemperature = 199\nfirst_layer_temperature = 199\n")
    (moved / third).unlink()
    world.files[fourth] = _preset(241)
    code, out = world.install()
    assert code == 1 and out.strip().endswith(HINT)
    before = world.ledger.read_bytes()
    code, out = world.recover()
    assert code == 0 and out.startswith("folder_moved: ") and str(old) in out and str(moved) in out
    assert world.ledger.read_bytes() == before
    assert world.recover(apply=True)[0] == 0
    assert world.receipt()["destination"] == str(moved) and not world.aside()
    out = world.plan()[1]
    assert f"unchanged: {ONE}" in out and f"conflict: {TWO}" in out
    assert f"deleted_locally: {third}" in out and f"update: {fourth}" in out


def test_fresh_folder_starts_an_empty_receipt(world, monkeypatch):
    assert world.install()[0] == 0
    old, world.live = world.live, world.root / "fresh" / "filament"
    world.live.mkdir(parents=True)
    kept, receipt = _tree(old), world.ledger.read_bytes()
    real = export_install._read_native

    def read(path):
        assert old != path.parent, "the folder named in the receipt was read"
        return real(path)

    monkeypatch.setattr(export_install, "_read_native", read)
    code, out = world.recover()
    assert code == 0 and out.startswith("new_folder: ") and str(old) in out and str(world.live) in out
    assert world.ledger.read_bytes() == receipt and not world.aside()
    assert world.recover(apply=True)[0] == 0
    (aside,) = world.aside()
    assert aside.read_bytes() == receipt and not world.ledger.exists()
    out = world.plan()[1]
    assert f"create: {ONE}" in out and f"create: {TWO}" in out
    assert _tree(old) == kept and _tree(world.live) == {}


def test_moved_folder_with_an_open_entry_ends_clean(world, monkeypatch):
    assert world.install()[0] == 0
    world.files[TWO] = _preset(221)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_atomic", _interrupt_at(world.live / TWO))
        with pytest.raises(KeyboardInterrupt):
            world.install()
    moved = world.root / "moved" / "filament"
    moved.parent.mkdir()
    shutil.move(world.live, moved)
    world.live = moved
    world.capsys.readouterr()
    assert world.recover(apply=True)[1].startswith("folder_moved: ")
    assert world.recover(apply=True)[1].startswith("not_applied: ")
    assert world.recover()[1].startswith("clean: ")


def _interrupt_at(target):
    real = store._write_atomic

    def write_atomic(path, data, *args):
        if path == target:
            raise KeyboardInterrupt
        return real(path, data, *args)

    return write_atomic


def test_linked_preset_at_an_open_entry(world):
    assert world.install()[0] == 0
    record = world.receipt()
    record["pending"] = {"name": ONE, "before": record["owned"][ONE], "after": "1" * 64}
    world.ledger.write_text(json.dumps(record))
    os.link(world.live / ONE, world.root / "second-name")
    world.files = {ONE: _preset(211), TWO: _preset(221)}
    assert world.recover()[1].startswith("conflict: ")
    assert world.recover(apply=True)[0] == 0
    out = world.install()[1]
    assert f"conflict: {ONE}" in out and f"update: {TWO}" in out
    assert (world.live / TWO).read_bytes() == world.files[TWO]
    code, out = world.main("exports", "--target", "prusa", "--status")
    assert code == 0 and f"local_edit: {ONE}" in out


@pytest.mark.parametrize("damage", [b"{", b"[]", b"\xff", b"[" * 100000, b'{"version": 1}', b" " * ((2 << 20) + 1)],
                         ids=["cut", "list", "bytes", "deep", "field", "large"])
def test_damaged_receipt_is_set_aside(world, damage):
    assert world.install()[0] == 0
    world.ledger.write_bytes(damage)
    code, out = world.install()
    assert code == 1 and "damaged" in out and out.strip().endswith(HINT)
    code, out = world.main("exports", "--target", "prusa", "--status")
    assert code == 1 and "damaged" in out
    assert world.recover()[1].startswith("damaged: ")
    assert world.ledger.read_bytes() == damage and not world.aside()
    code, out = world.recover(apply=True)
    assert code == 0 and "conflict and updates it no more until you delete it" in out
    assert [p.read_bytes() for p in world.aside()] == [damage]
    assert world.install()[0] == 1  # the presets that are there count as the user's
    assert _tree(world.live) == world.files


def test_setting_aside_replaces_no_earlier_file(world, monkeypatch):
    monkeypatch.setattr(export_install.time, "strftime", lambda *args: "20270101T000000Z")
    world.state.mkdir(parents=True)
    for content in (b"first", b"second"):
        world.ledger.write_bytes(content)
        assert world.recover(apply=True)[0] == 0
    assert [p.read_bytes() for p in world.aside()] == [b"first", b"second"]


def test_receipt_from_a_newer_version_stays(world):
    assert world.install()[0] == 0
    record = dict(world.receipt(), version=2)
    world.ledger.write_text(json.dumps(record))
    before = world.ledger.read_bytes()
    for step in (world.install, world.recover, lambda: world.recover(apply=True)):
        code, out = step()
        assert code == 1 and "newer PC Sync, update this one" in out and HINT not in out
    assert world.ledger.read_bytes() == before and not world.aside()


@pytest.mark.parametrize("state", ["pending", "moved", "fresh", "damaged"])
def test_open_slicer_refuses_every_apply(world, state):
    assert world.install()[0] == 0
    if state == "pending":
        record = world.receipt()
        record["pending"] = {"name": ONE, "before": record["owned"][ONE], "after": "1" * 64}
        world.ledger.write_text(json.dumps(record))
    elif state == "damaged":
        world.ledger.write_bytes(b"{")
    else:
        moved = world.root / "moved" / "filament"
        moved.parent.mkdir()
        if state == "moved":
            shutil.copytree(world.live, moved)
        else:
            moved.mkdir()
        world.live = moved
    before = world.ledger.read_bytes()
    world.open = True
    code, out = world.recover(apply=True)
    assert code == 1 and "close PrusaSlicer before reconciling" in out
    assert world.ledger.read_bytes() == before and not world.aside()


@pytest.mark.parametrize("target, cause, word", [
    ("superslicer", "SPOOLWARDEN_SUPERSLICER_DATADIR", "SPOOLWARDEN_SUPERSLICER_DATADIR"),
    ("prusa", "APPDATA", "APPDATA is not set")])
def test_unknown_preset_folder_is_named(world, monkeypatch, target, cause, word):
    real = sync_slicers.SLICER_ADAPTERS
    spec = next(s for s in real.values() if s.native is not None and s.native.key == target)
    world.adapter = replace(spec.native, running=lambda: False)
    monkeypatch.setattr(sync_slicers, "native_adapters", lambda: {target: world.adapter})
    if target == "prusa":
        monkeypatch.setattr(prusa, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.delenv(cause, raising=False)
    row = {"target": target, "format": "ini", "files": 2, "version": 1, "schema_version": 1,
           "manifest_sha256": "0" * 64}
    cli.client.Client().export_state = lambda: {"stamp": "1", "exports": [row]}
    for args in (("exports", "--target", target, "--plan"), ("recover", "--target", target, "--reconcile")):
        code, out = world.main(*args)
        assert code == 1 and word in out and "pairing" not in out


@pytest.fixture(scope="module")
def old_install(tmp_path_factory):
    """v0.8.2's `export_install`, from SPOOLWARDEN_V082_TREE (a tree of the tag), else from the tag itself."""
    given = os.environ.get("SPOOLWARDEN_V082_TREE")
    if given:
        tree = Path(given)
    else:
        root, git = Path(__file__).resolve().parents[2], shutil.which("git")
        if git is None:
            pytest.skip("no git and no SPOOLWARDEN_V082_TREE")
        got = subprocess.run([git, "-C", str(root), "archive", "--format=tar", TAG, "pc-sync/sw_sync"],
                             capture_output=True)
        if got.returncode:
            pytest.skip(f"no tag {TAG} and no SPOOLWARDEN_V082_TREE")
        tree = tmp_path_factory.mktemp("v082")
        with tarfile.open(fileobj=io.BytesIO(got.stdout)) as tar:
            tar.extractall(tree)
    # Loaded inside this version's package: its relative imports (store, zips) are unchanged in what it uses.
    name = "sw_sync.export_install_v082"
    spec = importlib.util.spec_from_file_location(name, tree / "pc-sync" / "sw_sync" / "export_install.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules[name]


@pytest.mark.parametrize("state", ["pending", "moved"])
def test_receipts_of_the_older_version_are_freed_and_read_again(world, old_install, state):
    old = old_install.NativeAdapter("prusa", "ini", 1, lambda: world.live, lambda: False, prusa.validate)
    old_install.install(old, world.files, world.state, apply=True)
    if state == "pending":
        record = world.receipt()
        record["pending"] = {"name": ONE, "before": record["owned"][ONE], "after": "1" * 64}
        world.ledger.write_text(json.dumps(record))
        (world.live / ONE).write_bytes(b"half")
    else:
        moved = world.root / "moved" / "filament"
        moved.parent.mkdir()
        shutil.move(world.live, moved)
        world.live = moved
    with pytest.raises(ValueError, match="needs reconciliation"):
        old_install.install(old, world.files, world.state)
    assert world.recover(apply=True)[0] == 0
    plan = old_install.install(old, world.files, world.state)
    assert plan == {ONE: "conflict" if state == "pending" else "unchanged", TWO: "unchanged"}


def test_an_update_cut_off_and_then_edited_is_written_again_after_the_delete(world):
    """The hint of a reconciled conflict is followed to its end: the preset comes back."""
    assert world.install()[0] == 0
    record = world.receipt()
    new = _preset(230)
    record["pending"] = {"name": ONE, "before": record["owned"][ONE],
                         "after": hashlib.sha256(new).hexdigest()}
    world.ledger.write_text(json.dumps(record), encoding="utf-8")
    (world.live / ONE).write_bytes(b"half of the new one, then edited\n")
    world.files[ONE] = new
    code, out = world.recover(apply=True)
    assert code == 0 and "delete it and install again" in out
    assert (world.live / ONE).read_bytes() == b"half of the new one, then edited\n"    # left as it is
    code, out = world.install()
    assert code == 1 and f"conflict: {ONE}" in out    # still the user's
    (world.live / ONE).unlink()
    assert world.install()[0] == 0
    assert (world.live / ONE).read_bytes() == new
