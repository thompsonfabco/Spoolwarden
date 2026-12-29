"""ENTERPRISE_PG: the profile lines (C01), the profile records (C03 C05 C06 C07 C08) and the owner's catalog entries
(C11) are written to and read from PostgreSQL; no state file is read or written for them."""
from __future__ import annotations

import json

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import library, moved_store
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.profiles import builds, index, lines, statexml, store_tx, updates

STAMP = "20260102-030405"   # the one build these tests publish
PC = "pc-1"                 # the paired sync PC's device id


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(library, "_load_cache", None)
    monkeypatch.setattr(builds.pairing, "devices", lambda: [{"id": PC}])


def state_files(tmp_path) -> list[str]:
    """Data files under the state folder (lock files and the empty build trigger are not data)."""
    root = tmp_path / "state"
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and not p.name.endswith(".lock") and p.name != "rebuild-request")


def a_line(line_id: str = "sunlu-pla", fid: str = "P0000001", filaments=(1, 2)) -> lines.Line:
    return lines.Line(line_id=line_id, vendor="SUNLU", product="PLA", material="PLA", bambu_parent=None,
                      parent_source="none", filament_id=fid, created="2026-01-02", filaments=list(filaments))


def line_rows() -> list[tuple]:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT line_id, revision FROM profiles.line ORDER BY seq")
        return list(tx.cur.fetchall())


def make_build(root):
    """A finished build folder with one Bambu Studio preset, as the builder leaves it before publishing."""
    manifest = {"stamp": STAMP, "lines": {}, "presets": [], "filaments": {}}
    (root / "base").mkdir(parents=True)
    (root / "base" / "x.json").write_bytes(b'{"name": "x"}')
    (root / "BUILD.json").write_text(json.dumps(manifest), encoding="utf-8")
    statexml.write_plain(root / "BUILD.json", manifest)
    return manifest


# ---------- C01 lines ----------

def test_lines_round_trip_in_file_order_with_invalid_rows_kept(moved_pg, tmp_path):
    ls = lines.LineSet({"b-line": a_line("b-line", "P0000002", (3,)), "a-line": a_line("a-line")})
    ls.invalid.append({"line_id": "broken"})
    lines.save(ls)
    got = lines.load()
    assert list(got) == ["a-line", "b-line"] and got["a-line"].filaments == [1, 2]
    assert got.invalid == [{"line_id": "broken"}]
    assert [r[0] for r in line_rows()] == ["a-line", "b-line"]
    assert state_files(tmp_path) == []


def test_line_revision_rises_only_when_the_line_changes(moved_pg):
    lines.save(lines.LineSet({"a-line": a_line("a-line"), "b-line": a_line("b-line", "P0000002", (3,))}))
    ls = lines.load()
    ls["a-line"].filaments = [1, 2, 9]
    lines.save(ls)
    assert dict(line_rows()) == {"a-line": 1, "b-line": 0}


def test_line_transaction_saves_nothing_when_the_block_fails(moved_pg):
    lines.save(lines.LineSet({"a-line": a_line("a-line")}))
    with pytest.raises(RuntimeError):
        with lines.transaction() as ls:
            del ls["a-line"]
            ls["c-line"] = a_line("c-line", "P0000003")
            lines.save(ls)                  # joins the open transaction: rolled back with it
            raise RuntimeError("stop")
    assert list(lines.load()) == ["a-line"]


def test_a_damaged_stored_invalid_row_is_an_error_not_an_empty_set(moved_pg):
    with moved_store.write() as tx:
        tx.cur.execute("INSERT INTO profiles.line_invalid (seq, raw) VALUES (0, 'not json')")
    with pytest.raises(lines.LineStoreError, match="damaged"):
        lines.load()


# ---------- C03 C05 C06 C07 C08 records ----------

@pytest.mark.parametrize("name, row", [
    (builds.OWNER_EDITS, "owner_edits"), ("current.json", "current"), ("deleted.json", "deleted"),
    ("build-state.json", "build_state"), ("installed.json", "installed"), ("updates.json", "updates"),
    (builds.HEARTBEAT, "pc_heartbeat"),
])
def test_each_state_file_is_its_record(moved_pg, tmp_path, name, row):
    path = builds._dir() / name
    assert builds._state_obj(path) == {} and not builds._state_exists(path)
    builds._write_json(path, {"k": 1})
    builds._write_json(path, {"k": 2})
    assert builds._state_obj(path) == {"k": 2} and store_tx.document(row) == {"k": 2}
    builds._drop_state(path)
    assert builds._state_obj(path) == {} and store_tx.document(row) is None
    assert state_files(tmp_path) == []


def test_build_state_is_changed_in_place(moved_pg):
    builds._set_state(last_attempt={"at": 1.0, "ok": True})
    builds._set_state(wait_live=True)
    assert builds._state() == {"last_attempt": {"at": 1.0, "ok": True}, "wait_live": True}


def test_rebuild_request_and_restore_flag_are_records(moved_pg, tmp_path):
    assert builds._request() is None
    builds.request_rebuild("test", "h1", orca_live_hash="h2")
    req = builds._request()
    assert req["live_hash"] == "h1" and req["orca_live_hash"] == "h2" and req["at"] > 0
    assert (builds._dir() / "rebuild-request").read_bytes() == b""     # the path unit's trigger holds nothing
    builds._set_state(handled={"started": req["at"] + 1})
    assert builds._pending_request() is None
    builds.restore_deleted_next()
    assert store_tx.document("restore_deleted") is not None
    assert state_files(tmp_path) == []


def test_the_restore_record_is_consumed_only_as_it_was_read(moved_pg):
    builds.restore_deleted_next()
    read = store_tx.document_row("restore_deleted")
    builds.restore_deleted_next()               # asked again after the build read it
    assert store_tx.drop_document("restore_deleted", read) == 0
    assert store_tx.document("restore_deleted") is not None


def test_accepted_updates_are_the_updates_record(moved_pg):
    updates.save_accepted(builds._dir(), {"base": {"x": "h"}}, builds._write_json)
    assert updates.accepted(builds._dir()) == {"base": {"x": "h"}, "orca": {}}
    assert store_tx.document("updates") == {"accepted": {"base": {"x": "h"}, "orca": {}}}


def test_a_record_that_is_not_an_object_is_damaged(moved_pg):
    with moved_store.write() as tx:
        tx.cur.execute("INSERT INTO profiles.document (name, body) VALUES ('current', '[1]')")
    with pytest.raises(StoreError, match="damaged"):
        builds.current()


def test_publish_is_one_transaction(moved_pg, tmp_path):
    """The build, its lines and `current` commit together: a failure before the end leaves none of them."""
    manifest = make_build(tmp_path / "b")
    with pytest.raises(RuntimeError):
        with store_tx.writing(*store_tx.ORDER):
            builds._store_build(STAMP, tmp_path / "b", manifest)
            lines.save(lines.LineSet({"a-line": a_line("a-line")}))
            builds._write_json(builds._dir() / "current.json", {"stamp": STAMP})
            raise RuntimeError("stop")
    assert not builds._has_build(STAMP) and builds.current() is None and list(lines.load()) == []


def test_install_report_heartbeat_and_status_read_the_records(moved_pg, pg_role_conn, tmp_path):
    pg_role_conn("postgres", autocommit=True).execute(    # the sync PC is paired: its reports ask for that (T05-3)
        "INSERT INTO devices.paired_device (device_id, name, token_hash, paired_at, claimed_at)"
        " VALUES (%s, 'pc', %s, now(), now())", (PC, "e" * 64))
    builds._store_build(STAMP, tmp_path / "b", make_build(tmp_path / "b"))
    builds._write_json(builds._live() / "meta.json", {"owner": PC})
    builds._write_json(builds._dir() / "current.json", {"stamp": STAMP, "presets": 1})
    builds._write_json(builds._dir() / builds.OWNER_EDITS, {"stamp": None, "inapp": {}, "notes": {}})
    before = builds._change_key(builds._dir() / "current.json")
    view = builds.record_installed(STAMP, PC, install_id="install-0001")
    assert view["stamp"] == STAMP
    assert store_tx.document("installed")["install_ids"] == ["install-0001"]
    assert store_tx.document("owner_edits") is None         # the installed build carries them now
    assert builds.record_installed(STAMP, PC, install_id="install-0001") == view    # a repeat changes nothing
    builds.record_heartbeat(PC, builds.WAITING, 5.0, "Bambu Studio")
    assert store_tx.document("pc_heartbeat")["outcome"] == builds.WAITING
    assert builds.state_view(PC)["installed"]["stamp"] == STAMP
    assert builds.status()["build"]["stamp"] == STAMP
    builds._write_json(builds._dir() / "current.json", {"stamp": STAMP, "presets": 2})
    assert builds._change_key(builds._dir() / "current.json") != before
    assert index._build() is not None
    assert state_files(tmp_path) == []


@pytest.mark.parametrize("read", [
    lambda: lines.load(), lambda: builds.current(), lambda: builds._state(), lambda: builds._request(),
    lambda: builds._installed(), lambda: updates.accepted(builds._dir()), lambda: library.local_list(),
])
def test_unreachable_database_never_reads_as_empty(moved_unreachable, read):
    with pytest.raises(moved_store.Unreachable):
        read()


# ---------- C11 the owner's catalog entries ----------

ENTRY = {"vendor": "Acme", "product": "PLA Basic", "material": "PLA",   # one of the owner's own entries
         "fields": {"nozzle_temperature_range_low": ["200"], "nozzle_temperature_range_high": ["220"]},
         "published_ranges": {"bed_all_plates": "60"}}


def test_owner_entries_are_added_listed_read_and_removed(moved_pg, tmp_path):
    stored, lid = library.add_local(json.dumps(ENTRY).encode("utf-8"))
    rows = library.local_list()["entries"]
    assert [r["brand"] for r in rows] == ["Acme"] and rows[0]["id"] == lid
    assert library.load().lookup("Acme", "PLA Basic").local is not None
    assert library.remove_local(lid) is True and library.remove_local(lid) is False
    assert library.local_list() == {"entries": []} and library.load().local_count == 0
    assert not (tmp_path / "state" / "library-local").exists()


def test_a_stored_entry_that_does_not_load_is_skipped_and_kept(moved_pg):
    with moved_store.write() as tx:
        tx.cur.execute("INSERT INTO profiles.library_local_entry (entry_id, body) VALUES ('acme--bad', '{}')")
    assert library.local_list() == {"entries": []}
    assert library.remove_local("acme--bad") is False


def test_orca_advice_does_not_read_an_unreachable_database_as_no_advice(monkeypatch):
    from spoolwarden.profiles import orca_guidance

    def down():
        raise moved_store.Unreachable("no database", reason="test")

    monkeypatch.setattr(orca_guidance.registry, "peek", down)
    with pytest.raises(moved_store.Unreachable):
        orca_guidance.needed({})
