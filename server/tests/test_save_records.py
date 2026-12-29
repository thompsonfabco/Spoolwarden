"""The file of one save's record: what is read back, what is refused, and the tag it reserves."""
import json
import os
import threading

import pytest

from spoolwarden import status
from spoolwarden.inventory import save_records as records

KEY, OTHER = "a" * 64, "b" * 64  # two saves
UID = "A:B:C:D:E:F:1"  # a tag


def _record(key=KEY, **change):
    return {"version": 1, "key": key, "save": "c" * 64, "authority": "here", "digest": "d" * 64, "at": "2026-12-01T10:00:00+00:00",
            "stamp": 1796119200, "phase": records.PLANNED, "outcome": "", "refusal": "", "uid": UID, "keep_sealed": False,
            "tag": records.RESERVED, "placed": [{"_i": 0, "count": 1, "vendor": "B&W <x>", "gross": 700.5, "note": " a\nb ", "lot": None}],
            "exact": {"0": 7}, "total": 1, "rows": [{"number": 0, "id": 3, "registered": "2026"}],
            "events": [{"number": 0, "kind": "spool.added", "subject": {"id": "3"}, "data": {"spool": "3"}, "state": "due"}],
            "filaments": {"0": 7}, "looks": 0, "why": "",
            "result": None, "lined": False, "audited": True, "history": {"source": "phone"}, "recorded": "due",
            "actor": {"type": "user"}, "batch": "b-1", **change}


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for name in ("state",):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(records, "_kept", {})


def test_a_record_reads_back_as_it_was_written():
    records.store(_record())
    assert records.load(KEY) == _record() and records.keys() == [KEY] and records.load(OTHER) is None
    path = records._path(KEY)
    assert os.name == "nt" or path.stat().st_mode & 0o777 == 0o600
    assert records._tag_path(KEY).exists()
    records.remove(KEY)
    assert records.keys() == [] and list(records.folder().iterdir()) == []


@pytest.mark.parametrize("change", [{"phase": "x"}, {"tag": None}, {"uid": 7}, {"rows": [{"id": 1}]}, {"rows": None}, {"events": [7]},
                                    {"placed": [{}]}, {"stamp": "x"}, {"phase": records.MADE}, {"key": OTHER}, {"version": 0},
                                    {"actor": "me"}, {"recorded": "x"}, {"history": 5},
                                    {"filaments": {"0": "7"}}, {"looks": None}])
def test_a_record_with_something_wrong_is_damaged(change):
    records.store(_record())
    path = records._path(KEY)
    path.write_bytes(records.render(_record(**change)))
    with pytest.raises(ValueError):
        records.load(KEY)
    assert "hub.saves-damaged" in {r.key for r in status.save_rows()}
    records.tidy()
    assert [p.name for p in records.folder().glob("*.xml*")] == [f"{KEY}.xml.unreadable"] and records.keys() == []


def test_a_newer_record_is_not_damaged_and_stays():
    records.store(_record())
    path = records._path(KEY)
    path.write_bytes(records.statexml.dumps(records.TAG, {"version": 2, "anything": "else"}))
    with pytest.raises(records.NewerRecord):
        records.load(KEY)
    records.tidy()
    assert path.exists() and [r.key for r in status.save_rows()][0] == "hub.saves-newer"


class Client:
    """What `holder` asks of an inventory client."""

    inventory_backend_key = "native"  # the built-in inventory

    def paired(self, authority):
        self.paired_inventory_authority = lambda: authority
        return self


def test_only_an_unfinished_save_of_this_inventory_reserves_its_tag():
    here = Client().paired("here")
    assert records.holder(here, UID) is None
    records.store(_record())
    assert records.holder(here, UID) == KEY and records.holder(here, "other") is None
    assert records.holder(Client().paired("elsewhere"), UID) is None and records.holder(object(), UID) is None
    for done in ({"tag": "linked"}, {"tag": "refused"}, {"phase": records.CLOSED, "result": {}}):
        records.store(_record(**done))
        assert records.holder(here, UID) is None
        records.store(_record())
        assert records.holder(here, UID) == KEY
    (records.folder() / f"{KEY}.xml").write_text("damaged")
    assert records.holder(here, UID) is None


def test_a_record_the_disk_refuses_is_kept_in_memory_and_known(monkeypatch):
    with monkeypatch.context() as full:
        full.setattr(records, "store", lambda rec: (_ for _ in ()).throw(OSError("full")))
        assert records.keep(_record()) is False
    assert records.load(KEY) == _record() and records.keys() == [KEY] and records.holder(Client().paired("here"), UID) == KEY
    assert [r.key for r in status.save_rows()] == ["hub.saves-unsaved"]
    assert records.keep(_record()) is True and not records.is_kept(KEY) and list(status.save_rows()) == []


def test_a_key_tells_the_sender_and_the_id_apart():
    assert len({records.key_of("a", "b"), records.key_of("ab", ""), records.key_of("b", "a")}) == 3
    assert json.dumps(records.digest({"b": 1, "a": 2})) == json.dumps(records.digest({"a": 2, "b": 1}))


def test_one_wrong_character_anywhere_makes_a_record_a_damaged_one():
    records.store(_record())
    path = records._path(KEY)
    whole = path.read_bytes()
    for at in range(len(whole)):
        path.write_bytes(whole[:at] + (b"x" if whole[at:at + 1] != b"x" else b"y") + whole[at + 1:])
        with pytest.raises(ValueError):
            records.load(KEY)
    path.write_bytes(whole)
    assert records.load(KEY) == _record()


def test_asking_for_a_tag_reads_only_the_records_that_may_reserve_one(monkeypatch):
    here, finished = Client().paired("here"), [f"{n:064x}" for n in range(50)]
    for key in finished:
        records.store(_record(key=key, phase=records.CLOSED, tag="linked", result={}))
    records.store(_record())
    read, load = [], records.load
    monkeypatch.setattr(records, "load", lambda key: read.append(key) or load(key))
    assert records.holder(here, UID) == KEY and records.holder(here, "other") is None
    assert read == [KEY, KEY]
    records.store(_record(tag="linked"))
    assert records.holder(here, UID) is None and read == [KEY, KEY]


@pytest.mark.parametrize("name", [f"{OTHER}.xml.x1_y.tmp", f"{OTHER}.tag"])
def test_a_file_that_another_save_may_be_writing_is_left(name):
    records.store(_record())
    left = records.folder() / name
    left.write_text("")
    records.tidy()
    assert left.exists()
    old = left.stat().st_mtime - records.WRITE_S - 60
    os.utime(left, (old, old))
    records.tidy()
    assert not left.exists() and records.load(KEY) == _record()


def test_the_key_of_a_removed_record_stays_known_after_a_write_that_was_cut_off():
    old, newer = "1" * 64, "2" * 64
    records.store(_record(key=old, phase=records.CLOSED, result={}, stamp=1))
    records.tidy()
    assert records.keys() == [] and records.is_finished(old) and not records.is_finished(newer)
    with open(records.folder() / records.FINISHED, "ab") as fh:
        fh.write(newer[:30].encode())           # the Hub stopped in the middle of a line
    records.store(_record(key=newer, phase=records.CLOSED, result={}, stamp=1))
    assert not records.is_finished(newer)
    records.tidy()
    assert records.is_finished(old) and records.is_finished(newer)


def test_a_remove_during_a_store_leaves_no_stray_tag(monkeypatch):
    write = records.pairing._write_atomic
    other = threading.Thread(target=records.remove, args=(KEY,))

    def write_then_remove(path, *args, **kw):
        write(path, *args, **kw)
        if path.suffix == ".xml":
            other.start()
            other.join(0.5)        # the remove comes between the record and its .tag file, and has to wait

    monkeypatch.setattr(records.pairing, "_write_atomic", write_then_remove)
    records.store(_record())
    other.join(5)
    assert not other.is_alive() and list(records.folder().iterdir()) == []


def _save_rows() -> dict:
    return {r.key: r.state for r in status.save_rows() if r.state != status.DETAIL}     # not the lines naming the files


def test_one_look_guards_the_records_folder_once(monkeypatch):
    for key in (KEY, OTHER, "c" * 64):
        records.store(_record(key))
        os.utime(records._path(key), (1, 1))
    guard, guarded = records.datastore_mode.guard_store, []
    monkeypatch.setattr(records.datastore_mode, "guard_store",
                        lambda code, path=None, **kw: guarded.append(path) or guard(code, path, **kw))
    records.problems()          # every file is new to it: it is read, with the read's own guard
    guarded.clear()
    monkeypatch.setattr(records.safe_fs, "settled_signature", lambda path: ("same",))
    records.problems()
    guarded.clear()
    assert records.problems() == ([], [], 0, [])
    assert guarded == [records.folder()]


def test_a_damaged_and_a_sealed_record_are_still_reported(monkeypatch):
    monkeypatch.setattr(records.safe_fs, "SETTLED_NS", 0)     # the new files are kept at once, as older ones are
    records.store(_record())
    records.store(_record(OTHER))
    records.problems()
    records._path(KEY).write_bytes(b"torn")
    assert _save_rows() == {"hub.saves-damaged": status.FAIL}
    seal = records.datastore_mode.seal_path(records._path(OTHER))
    seal.write_text("cut-1", encoding="utf-8")
    with pytest.raises(records.datastore_mode.DatastoreRefused):
        records.problems()
    assert _save_rows() == {"hub.saves": status.FAIL}
    seal.unlink()
    records.datastore_mode.seal_path(records.folder()).write_text("cut-1", encoding="utf-8")
    with pytest.raises(records.datastore_mode.DatastoreRefused):
        records.problems()
