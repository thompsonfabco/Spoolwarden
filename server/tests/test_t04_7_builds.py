"""ENTERPRISE_PG: the live profile trees (C02) and the builds (C04, M18) are written to and read from PostgreSQL."""
import io
import json
import os
import zipfile

import pytest
import test_builds as tb

from spoolwarden import hostlayout, library, moved_store
from spoolwarden.apply import systemd_units
from spoolwarden.bridge import registry
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.profiles import builds, statexml

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401

STAMP = "20260102-030405"  # the one build these tests publish


def make_tree(root, files: dict):
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def make_build(root, extra: dict | None = None):
    """A finished build folder, as the builder leaves it before publishing."""
    manifest = {"stamp": STAMP, "lines": {}, "presets": [], "filaments": {}}
    make_tree(root, {"base/x.json": b'{"name": "x"}', "base/x.info": b"setting_id = A\n",
                     "held/base/x.json": b'{"name": "x", "k": "1"}', "exports/t/manifest.json": b"{}",
                     **(extra or {})})
    (root / "BUILD.json").write_text(json.dumps(manifest), encoding="utf-8")
    statexml.write_plain(root / "BUILD.json", manifest)
    return manifest


def counts() -> tuple[int, int, int]:
    """The stored rows: builds, build files, held copies."""
    with moved_store.read() as tx:
        return (len(builds._BUILD.rows(tx)), len(builds._BUILD_FILES.rows(tx)), len(builds._BUILD_HELD.rows(tx)))


def test_live_tree_is_stored_replaced_and_read_back(moved_pg, tmp_path):
    first = make_tree(tmp_path / "one", {"base/a.json": b"{}", "base/a.info": b"i"})
    builds._store_live("user", first, {"owner": "a", "live_hash": builds.tree_hash(first)})
    assert builds.tree_hash(builds._live() / "user") == builds.tree_hash(first)
    assert builds.meta()["owner"] == "a"
    second = make_tree(tmp_path / "two", {"base/b.json": b"{}"})
    system = make_tree(tmp_path / "sys", {"s.json": b"{}"})
    builds._store_live("user", second, {"owner": "a", "live_hash": builds.tree_hash(second)})
    builds._store_live("system", system, {**builds.meta(), "system_hash": builds.tree_hash(system)})
    assert builds.tree_hash(builds._live() / "user") == builds.tree_hash(second)
    assert builds._system_hash(builds.meta()) == builds.tree_hash(system)
    assert not (builds._dir() / "live").exists()  # no file copy of the authority


def test_meta_alone_is_saved_in_the_database(moved_pg):
    builds._write_json(builds._live() / "meta.json", {"owner": "a"})
    builds._write_json(builds._live() / "meta.json", {"owner": "b"})
    assert builds.meta() == {"owner": "b"}


def test_build_is_published_read_and_removed_with_its_files(moved_pg, tmp_path):
    manifest = make_build(tmp_path / "b")
    assert builds.manifest(STAMP) is None
    builds._store_build(STAMP, tmp_path / "b", manifest)
    assert builds.manifest(STAMP) == manifest and builds._has_build(STAMP)
    with zipfile.ZipFile(io.BytesIO(builds.build_zip(STAMP))) as zf:
        assert zf.read("base/x.json") == b'{"name": "x"}'
        assert zf.read("BUILD.json") == (tmp_path / "b" / "BUILD.json").read_bytes()
    held = builds._build_folder(STAMP) / "held" / "base" / "x.json"
    assert held.read_bytes() == b'{"name": "x", "k": "1"}'
    assert not (builds._dir() / "builds" / STAMP).exists()
    builds._remove_build(builds._builds() / STAMP)
    assert counts() == (0, 0, 0)
    assert builds.manifest(STAMP) is None and not builds._has_build(STAMP)


def test_run_build_on_the_database_leaves_the_old_build_folder_alone(moved_pg, monkeypatch):
    monkeypatch.setattr(library, "load", lambda: tb.TG.make_lib())
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    tb.pair("a")
    sm = tb.FakeSm(tb.SUNLU)
    old = tb.profiles_dir() / "builds"
    # the stamp this build takes, and an unfinished folder that a file-mode build would sweep away
    make_tree(old, {"20270115-080000/base/x.json": b"old", "20261111-121314.tmp/x": b"left"})
    before = sorted(old.rglob("*")), tb.tree_files(old)

    tb.synced(sm)
    result = builds.run_build(sm, now=tb.TG.NOW)

    assert result["ok"] is True and result["error"] is None, result
    assert builds.current()["stamp"] == result["stamp"] and builds.manifest(result["stamp"])["presets"]
    assert counts()[0] == 1
    assert (sorted(old.rglob("*")), tb.tree_files(old)) == before


def test_the_build_unit_can_open_a_stored_access_code(moved_pg, monkeypatch, tmp_path):
    """The build reads the registry, whose access codes are sealed with the master key: run it with what its unit's
    drop-ins give it, the key only as a credential."""
    monkeypatch.setattr(library, "load", lambda: tb.TG.make_lib())
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "12345678", True))
    tb.pair("a")
    sm = tb.FakeSm(tb.SUNLU)
    tb.synced(sm)
    credstore, loaded = tmp_path / "credstore", tmp_path / "credentials"
    for folder in (credstore, loaded):
        folder.mkdir()
    monkeypatch.setenv("SPOOLWARDEN_CREDSTORE", str(credstore))
    secrets_store.credential_path().write_bytes(b"sealed")             # credential mode: there is no key file
    if hostlayout.BUILD_UNIT in systemd_units.ENTERPRISE_KEY_UNITS:    # what systemd hands the unit
        (loaded / secrets_store.CREDENTIAL_NAME).write_text(os.environ["SPOOLWARDEN_SECRETS_KEY"], encoding="ascii")
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(loaded))

    result = builds.run_build(sm, now=tb.TG.NOW)

    assert result["ok"] is True and result["error"] is None, result


def test_build_with_a_file_that_cannot_be_stored_is_not_visible(moved_pg, tmp_path):
    manifest = make_build(tmp_path / "b", {"zz/unknown.json": b"{}"})
    with pytest.raises(StoreError):
        builds._store_build(STAMP, tmp_path / "b", manifest)
    assert counts() == (0, 0, 0) and builds.manifest(STAMP) is None


def test_damaged_live_file_is_not_served(moved_pg, tmp_path):
    tree = make_tree(tmp_path / "t", {"base/a.json": b"{}"})
    builds._store_live("user", tree, {"owner": "a", "live_hash": builds.tree_hash(tree)})
    with moved_store.write() as tx:
        builds._LIVE_FILES.change(tx, {"tree": "user", "rel_path": "base/a.json"}, {"content": b"changed"})
    with pytest.raises(StoreError, match="damaged"):
        builds._live()


def test_damaged_build_file_is_not_served(moved_pg, tmp_path):
    builds._store_build(STAMP, tmp_path / "b", make_build(tmp_path / "b"))
    with moved_store.write() as tx:
        builds._BUILD_FILES.change(tx, {"stamp": STAMP, "tree": "base", "name": "x.json"}, {"content": b"changed"})
    with pytest.raises(StoreError, match="damaged"):
        builds.build_zip(STAMP)


@pytest.mark.parametrize("read", [
    lambda: builds.manifest(STAMP), lambda: builds.meta(), lambda: builds.system_store(),
    lambda: builds.orca_store(), lambda: builds.build_zip(STAMP), lambda: builds._has_build(STAMP),
])
def test_unreachable_database_never_reads_as_empty(moved_unreachable, read):
    with pytest.raises(moved_store.Unreachable):
        read()


def test_copy_of_a_removed_build_is_dropped_when_another_is_copied(moved_pg, tmp_path):
    manifest = make_build(tmp_path / "b")
    builds._store_build(STAMP, tmp_path / "b", manifest)
    old = builds._pg_build(STAMP)
    assert old.is_dir()
    with moved_store.write() as tx:     # pruned by another process: the row goes, this process's copy stays
        builds._BUILD.delete(tx, {"stamp": STAMP})
    later = "20260103-030405"  # the build that replaces it
    builds._store_build(later, tmp_path / "b", {**manifest, "stamp": later})
    assert builds._pg_build(later).is_dir()
    assert not old.exists() and old not in builds._copied


def test_copy_the_builder_made_of_the_live_folder_survives_the_copy_of_a_build(moved_pg, monkeypatch):
    monkeypatch.setattr(library, "load", lambda: tb.TG.make_lib())
    registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    tb.pair("a")
    sm = tb.FakeSm(tb.SUNLU)
    tb.synced(sm)
    first = builds.run_build(sm, now=tb.TG.NOW)["stamp"]
    builds.record_installed(first, "a")
    tb.tick()
    name = tb.TG.sunlu(tb.TG.H2D, "0.4")  # the preset edited in the slicer
    files = tb.tree_files(builds._build_folder(first) / "base")  # the installed build, as the PC holds it
    cfg = json.loads(files[f"{name}.json"])
    flow = ["0.91"] * len(cfg["filament_flow_ratio"])  # the edited value
    files[f"{name}.json"] = json.dumps({**cfg, "filament_flow_ratio": flow}).encode("utf-8")
    builds.store_upload("live", io.BytesIO(tb.zip_of({f"base/{n}": data for n, data in files.items()})), device_id="a", user_id="1")
    tb.tick()
    monkeypatch.setattr(builds, "_copy_root", None)  # the build unit is a new process each time
    builds._copied.clear()

    result = builds.run_build(sm, now=tb.TG.NOW + 1)

    assert result["ok"] is True, result
    assert builds.manifest(result["stamp"])["inapp"][name] == {"filament_flow_ratio": flow}
