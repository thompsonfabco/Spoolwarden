"""The file of one save's record: what is read back, what is refused, and the tag it reserves."""
import json
import os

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
            "result": None, "lined": False, "audited": True, "history": {"source": "phone"}, "recorded": "due",
            "actor": {"type": "user"}, "batch": "b-1", **change}


@pytest.fixture(autouse=True)
def folders(tmp_path, monkeypatch):
    for name in ("state",):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(records, "_kept", {})
    monkeypatch.setattr(records, "_seen", {})


def test_a_record_reads_back_as_it_was_written():
    records.store(_record())
    assert records.load(KEY) == _record() and records.keys() == [KEY] and records.load(OTHER) is None
    path, = records.folder().iterdir()
    assert os.name == "nt" or path.stat().st_mode & 0o777 == 0o600
    records.remove(KEY)
    assert records.keys() == [] and list(records.folder().iterdir()) == []


@pytest.mark.parametrize("change", [{"phase": "x"}, {"tag": None}, {"uid": 7}, {"rows": [{"id": 1}]}, {"rows": None}, {"events": [7]},
                                    {"placed": [{}]}, {"stamp": "x"}, {"phase": records.MADE}, {"key": OTHER}, {"version": 0},
                                    {"actor": "me"}, {"recorded": "x"}, {"history": 5}])
def test_a_record_with_something_wrong_is_damaged(change):
    records.store(_record())
    path, = records.folder().iterdir()
    path.write_bytes(records.statexml.dumps(records.TAG, _record(**change)))
    with pytest.raises(ValueError):
        records.load(KEY)
    assert "hub.saves-damaged" in {r.key for r in status.save_rows()}
    records.tidy()
    assert [p.name for p in records.folder().iterdir()] == [f"{KEY}.xml.unreadable"] and records.keys() == []


def test_a_newer_record_is_not_damaged_and_stays():
    records.store(_record())
    path, = records.folder().iterdir()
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
