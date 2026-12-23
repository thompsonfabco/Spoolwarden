"""F47: the preflight and the half-done check read the live folders without following a link."""
from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing

import pytest

from spoolwarden.enterprise.store import conversion_preflight as cp
from spoolwarden.import_adapters import core

pytestmark = pytest.mark.skipif(os.name == "nt", reason="folder descriptors are POSIX")   # every test here
SECRET = b"root's own"      # what a planted link points at; it must never be read


@pytest.fixture
def source(tmp_path):
    made = core.Source(*(tmp_path / name for name in ("etc", "state", "web", "inventory", "backups")))
    for folder in (made.etc, made.state / "sub", made.web, made.inventory, made.backups, tmp_path / "outside"):
        folder.mkdir(parents=True)
    (made.state / "sub" / "a.xml").write_bytes(b"<a/>")
    (tmp_path / "outside" / "a.xml").write_bytes(SECRET)
    return made


def _link_file(source, tmp_path) -> None:
    (source.state / "sub" / "a.xml").unlink()
    (source.state / "sub" / "a.xml").symlink_to(tmp_path / "outside" / "a.xml")


def _link_folder(source, tmp_path) -> None:
    shutil.rmtree(source.state / "sub")
    (source.state / "sub").symlink_to(tmp_path / "outside")


@pytest.mark.parametrize("plant", [_link_file, _link_folder])
def test_a_link_is_refused_by_name_and_not_read(source, tmp_path, plant):
    plant(source, tmp_path)
    with core.anchored(source), pytest.raises(core.Linked) as refused:
        core.read_bytes(source.state / "sub" / "a.xml")
    assert refused.value.path in (str(source.state / "sub"), str(source.state / "sub" / "a.xml"))


@pytest.mark.parametrize("plant", [_link_file, _link_folder])
def test_a_link_swapped_in_after_the_listing_is_refused(source, tmp_path, plant):
    with core.anchored(source):
        (listed,) = core.entries(source.state / "sub")
        assert core.read_bytes(listed) == b"<a/>"
        plant(source, tmp_path)
        with pytest.raises(core.Linked):
            core.read_bytes(listed)


def test_a_database_below_a_linked_folder_is_not_opened(source, tmp_path):
    with closing(sqlite3.connect(tmp_path / "outside" / "q.db")) as db, db:
        db.execute("CREATE TABLE t (v)")
    _link_folder(source, tmp_path)
    with core.anchored(source), pytest.raises(core.Linked):
        with core.database_file(source.state / "sub" / "q.db"):
            pass


def test_normal_data_reads_as_before(source):
    path = source.state / "sub" / "a.xml"
    with closing(sqlite3.connect(source.state / "q.db")) as db, db:
        db.execute("CREATE TABLE t (v)")
        db.execute("INSERT INTO t VALUES (1)")
    plain = (core.read_bytes(path), core.entries(source.state / "sub"), core.read_bytes(source.state / "no" / "x"))
    size = cp.source_size(source)
    with core.anchored(source):
        assert (core.read_bytes(path), core.entries(source.state / "sub"),
                core.read_bytes(source.state / "no" / "x")) == plain
        with core.database_file(source.state / "q.db") as copy:
            with closing(sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                assert db.execute("SELECT v FROM t").fetchall() == [(1,)]
        assert not copy.exists()
    assert size == 4 + (source.state / "q.db").stat().st_size and cp.unfinished_work(source) == ()


def test_the_half_done_check_names_a_link_it_would_have_followed(source, tmp_path):
    (source.state / "intake-saves").symlink_to(tmp_path / "outside")
    found = cp.unfinished_work(source)
    assert any(str(source.state / "intake-saves") in f"{r.message} {r.action}" for r in found)


def test_the_census_does_not_read_a_database_through_a_linked_folder(source, tmp_path):
    source.inventory.rmdir()
    source.inventory.symlink_to(tmp_path / "outside", target_is_directory=True)
    with closing(sqlite3.connect(tmp_path / "outside" / "inventory.db")) as db, db:
        db.execute("CREATE TABLE t (v)")
    user_data, stopping, _listed = cp.read_sources(source)
    assert user_data and any("inventory.db" in r.message and core.LINK_FOLDER in r.message for r in stopping)
