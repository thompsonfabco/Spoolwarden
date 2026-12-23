"""F91: the Hub knows a CSV spool import by what is in the file. It adds the file's spools once, however often and by whom
it is asked and wherever it stops, and a second time only when the person says so. The import runs against the real
inventory service; the stops are real ends of a child process at every step that leaves it. The tests below `shared` run
again in ENTERPRISE_PG (`test_import_once_pg`)."""
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

STOP = 73  # the exit code of a child ended at its cut
IMPORT = "8efe3008-fde2-4e3b-b9a0-e8e7305f35db"  # the import of every case
OTHER = "0b9f5a40-6c1e-4d0a-9a57-0f6f0c2b9d11"  # a second import of the same file
HEAD = "vendor,name,material,net,count,location\n"  # the file's columns
FILE = HEAD + "Acme,Grey,PLA,1000,2,\nAcme,Red,PLA,1000,2,\nAcme,Grey,PLA,1000,1,\n"  # five spools of two products
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go
PART = 2  # spools of one save here, so five spools are three saves
STEPS = 110  # at least as many cuts as the import has (`test_the_sweep_covers_every_step`)


def _child(root: Path, step: dict) -> None:
    from fakes.local_inventory import Local, make_inventory
    from starlette.testclient import TestClient

    from spoolwarden import csv_io, event_sink, events, pairing, safe_fs
    from spoolwarden.inventory import import_once, save_records
    from spoolwarden.native_inventory_service import create_app

    db, seen, armed = root / "native.db", [], []
    if not db.exists():
        make_inventory(db)
    import_once.PART = PART

    def tick(name):
        if armed:
            seen.append(name)
            if step.get("cut") == len(seen):
                os._exit(STOP)

    def around(module, attribute, name):
        real = getattr(module, attribute)

        def wrapped(*args, **kw):
            label = name(*args)
            if label is None:
                return real(*args, **kw)
            tick("before " + label)
            result = real(*args, **kw)
            tick("after " + label)
            return result
        setattr(module, attribute, wrapped)

    around(pairing, "_write_atomic", lambda path, *_: "record" if save_records.FOLDER in Path(path).parts else None)
    around(safe_fs, "fsync_dir", lambda path: "record folder" if Path(path).name == save_records.FOLDER else None)
    around(events.EventStore, "write", lambda store, kind, *_: "event " + kind)
    event_sink.set_sink(event_sink.StoreSink(events.EventStore()))

    with TestClient(create_app(db), base_url="http://localhost") as service:
        client = Local(service)
        client.before = lambda method, path, body: method != "GET" and tick(f"before {method} {path}")
        client.after = lambda method, path, body: method != "GET" and tick(f"after {method} {path}")
        out = {}
        if step["phase"] == "again":        # what a preview says before the repeat
            preview = csv_io.import_spools(client, FILE, rules=RULES, import_id=IMPORT)
            out = {"before": preview["before"], "add": preview["add"]}
        else:
            armed.append(1)
        made = csv_io.import_spools(client, FILE, dry_run=False, rules=RULES, import_id=IMPORT)
        out.update(added=made["add"], ids=made["spool_ids"], steps=seen,
                   filaments=len(client.get("filament")), vendors=len(client.get("vendor")))
    (root / "result.json").write_text(json.dumps(out))


class Hub:
    """Runs one child after the other on the same folders, and reads what they left."""

    def __init__(self, root: Path):
        self.root = root  # the folders of every child

    def run(self, phase: str, cut: int | None = None) -> dict | None:
        paths = [str(Path(__file__).parents[1]), os.environ.get("PYTHONPATH", "")]
        (self.root / "result.json").unlink(missing_ok=True)
        done = subprocess.run([sys.executable, __file__, str(self.root), json.dumps({"phase": phase, "cut": cut})],
                              env=dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in paths if p)),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        assert done.returncode in ((0, STOP) if cut else (0,)), done.stdout + done.stderr
        return None if done.returncode else json.loads((self.root / "result.json").read_text())

    def spools(self) -> int:
        if not (self.root / "native.db").exists():
            return 0
        with closing(sqlite3.connect(self.root / "native.db")) as conn:
            return conn.execute("SELECT count(*) FROM spool").fetchone()[0]


@pytest.fixture
def folders(tmp_path, monkeypatch):
    for name in ("state", "etc", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    return tmp_path


@pytest.mark.parametrize("cut", range(1, STEPS + 1))
def test_an_import_stopped_at_any_write_is_finished_once_by_the_same_import(folders, cut):
    hub = Hub(folders)
    if hub.run("save", cut) is not None:
        return                                  # the import has fewer steps
    there = hub.spools()
    out = hub.run("again")
    assert (out["before"], out["add"], out["added"]) == (there, 5 - there, 5 - there)
    assert hub.spools() == 5 and out["vendors"] == 1 and out["filaments"] == 3      # one vendor, two new products
    from spoolwarden import events
    added = events.EventStore().read(kinds="spool.added")["events"]
    assert len(added) == 5 == len({e["data"]["save"] for e in added})
    assert len(list((folders / "state" / "intake-saves").glob("*.xml"))) == 3


def test_the_sweep_covers_every_step(folders):
    steps = Hub(folders).run("save")["steps"]
    assert len(steps) <= STEPS, len(steps)
    for name in ("record", "record folder", "POST vendor", "POST filament", "POST spool/save", "event spool.added"):
        assert all(any(s.startswith(f"{side} {name}") for s in steps) for side in ("before", "after")), (name, steps)


# ---------------------------------------------------------------- in this process

class Killed(BaseException):
    """The Hub ends here: no handler of `Exception` sees it."""


@pytest.fixture(params=["home", "legacy_split"])
def sm(request, folders, monkeypatch):
    """The Hub's client on the real inventory service, in both modes that keep the records in files."""
    from fakes.local_inventory import Local, make_inventory
    from starlette.testclient import TestClient

    from spoolwarden import datastore_mode, event_sink, events
    from spoolwarden.inventory import import_once, mutations, save_records, save_replay
    from spoolwarden.native_inventory_service import create_app

    if request.param == "legacy_split":
        split = datastore_mode.ModeState(datastore_mode.LEGACY_SPLIT)
        monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: split)
        monkeypatch.setattr(datastore_mode, "guard_store", lambda *a, **k: split)
    monkeypatch.setattr(import_once, "PART", PART)
    monkeypatch.setattr(save_replay, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(events.EventStore()))
    save_records._kept.clear()
    make_inventory(folders / "native.db")
    with TestClient(create_app(folders / "native.db"), base_url="http://localhost") as service:
        yield Local(service)
    save_records._kept.clear()


def _import(sm, data=FILE, *, import_id=IMPORT, dry_run=False, **kw):
    from spoolwarden import csv_io
    return csv_io.import_spools(sm, data, dry_run=dry_run, rules=RULES, import_id=import_id, **kw)


def _count(sm) -> int:
    return len(sm.get("spool"))


def _at_spool(sm, number: int, error: BaseException, hook: str = "before") -> None:
    """The `number`-th request for a spool raises, once."""
    seen = []

    def cut(method, path, body):
        if method == "POST" and path.startswith("spool/save"):
            seen.append(1)
            if len(seen) == number:
                setattr(sm, hook, lambda *a: None)
                raise error
    setattr(sm, hook, cut)


def _added_entries() -> int:
    from spoolwarden import events
    return len(events.EventStore().read(kinds="spool.added")["events"])


def _in_pg() -> bool:
    """The activity is then kept in the database, which `_added_entries` does not read."""
    from spoolwarden import datastore_mode
    return datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG


def _cli(sm, monkeypatch, tmp_path, again=False) -> tuple[int, list[dict]]:
    """(the exit code, the JSON documents) of `spoolwarden import spools`."""
    from spoolwarden import csv_io, history_cli
    documents: list[dict] = []
    monkeypatch.setattr(history_cli, "_need_root", lambda command: None)
    monkeypatch.setattr(history_cli, "confirmed", lambda *a, **k: None)
    monkeypatch.setattr(history_cli.output, "emit", documents.append)
    monkeypatch.setattr(csv_io.storage, "current", lambda: RULES)
    (tmp_path / "spools.csv").write_text(FILE, encoding="utf-8")
    code = history_cli.cmd_import(lambda: sm, kind="spools", file=str(tmp_path / "spools.csv"), again=again)
    return code, documents


def _keeper_finishes(sm, monkeypatch) -> None:
    from spoolwarden.inventory import save_records, save_replay
    monkeypatch.setattr(save_replay, "THEIRS_S", 0)
    for key in save_records.keys():
        save_replay._take_up(sm, key)


# ---------------------------------------------------------------- shared: also run in ENTERPRISE_PG

def test_a_whole_import_is_never_added_again_by_itself(sm):
    first, again = _import(sm), _import(sm, import_id=OTHER)
    assert _count(sm) == 5 and len(first["spool_ids"]) == 5 and again["spool_ids"] == [] and again["add"] == 0
    preview = _import(sm, dry_run=True)
    assert (preview["imported"], preview["before"], preview["add"], preview["total"]) == ("whole", 5, 0, 5)
    assert [r["line"] for r in preview["rows"]] == ["Already added"] * 3
    assert preview["message"].startswith("This file was imported on 2") and ", 5 spools. Nothing was added." in preview["message"]
    assert "send again=true" in preview["message"]
    assert _import(sm, again=True)["add"] == 5 and _count(sm) == 10
    assert _import(sm)["add"] == 0 and _count(sm) == 10                 # the second import is the newest one now


def test_the_word_alone_asks_for_it_too(sm):
    assert _import(sm, import_id=None, again=True)["add"] == 5      # nothing to add a second time: the first import
    assert _import(sm, import_id=None, again=True)["add"] == 5 and _count(sm) == 10


def test_a_second_import_that_stopped_is_finished_by_a_plain_repeat(sm):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    _import(sm)
    _at_spool(sm, 3, InventoryError("gone"))
    with pytest.raises(csv_io.CsvError):
        _import(sm, again=True)
    assert _count(sm) == 7 and _import(sm)["add"] == 3 and _count(sm) == 10 and _import(sm)["add"] == 0


@pytest.mark.parametrize("spool", [1, 2, 3, 5])
def test_the_command_adds_nothing_after_the_keeper_finished_it(sm, monkeypatch, tmp_path, capsys, spool):
    _at_spool(sm, spool, Killed())
    with pytest.raises(Killed):
        _cli(sm, monkeypatch, tmp_path)
    _keeper_finishes(sm, monkeypatch)
    finished = _count(sm)
    code, _ = _cli(sm, monkeypatch, tmp_path)
    assert code == 0 and _count(sm) == 5 and (_in_pg() or _added_entries() == 5)
    if finished == 5:
        assert "This file was imported on" in capsys.readouterr().out
    assert _cli(sm, monkeypatch, tmp_path)[0] == 0 and _count(sm) == 5
    assert "run the command again with --again" in capsys.readouterr().out
    assert _cli(sm, monkeypatch, tmp_path, again=True)[0] == 0 and _count(sm) == 10


def test_the_count_and_row_are_right_when_the_inventory_fails_inside_a_part(sm):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    down = []

    def after(method, path, body):
        if method == "POST" and path.startswith("spool/save") and _count(sm) >= 4:
            sm.after = lambda *a: None
            down.append(1)
            raise InventoryError("lost", unsure=True)
    sm.after = after
    sm.before = lambda method, path, body: down and _raise(InventoryError("down"))
    with pytest.raises(csv_io.CsvError) as stopped:
        _import(sm)
    sm.before = lambda *a: None
    assert down and stopped.value.code == "csv_import_stopped"
    assert "At least" in str(stopped.value) and "could not count them" in str(stopped.value)
    assert stopped.value.row_unknown is not None
    assert _import(sm)["add"] == 5 - 4 and _count(sm) == 5


def _raise(error):
    raise error


def test_a_refused_placement_in_a_later_part_tells_what_was_added(sm, monkeypatch):
    from spoolwarden import csv_io, inventory
    from spoolwarden.inventory import mutations
    real = mutations._place_items

    def place(client, items, rules):
        if sum(it["count"] for it in items) == 1:       # only the third save has one spool
            raise inventory.ItemsInvalid("full", [{"item": 0, "field": "location", "message": "Every box is taken"}])
        return real(client, items, rules)
    monkeypatch.setattr(mutations, "_place_items", place)
    with pytest.raises(csv_io.CsvError) as stopped:
        _import(sm)
    assert stopped.value.code == "csv_import_stopped" and len(stopped.value.spool_ids) == 4 == _count(sm)
    assert "4 of 5 spools are added" in str(stopped.value) and "from row 3" in str(stopped.value)
    assert "Every box is taken" in str(stopped.value)
    assert [(r["n"], r["count"], len(r["spool_ids"])) for r in stopped.value.rows_added] == [(1, 2, 2), (2, 2, 2)]


@pytest.mark.parametrize("again", [False, True])
def test_a_stopped_command_gives_its_document(sm, monkeypatch, tmp_path, capsys, again):
    from spoolwarden.inventory_client import InventoryError
    if again:
        assert _cli(sm, monkeypatch, tmp_path)[0] == 0
    _at_spool(sm, 3, InventoryError("gone", status=422))
    code, documents = _cli(sm, monkeypatch, tmp_path, again=again)
    doc = documents[-1]
    assert code != 0 and doc["ok"] is False and len(doc["spool_ids"]) == 2 and doc["row_unknown"] is None
    assert [(r["n"], r["count"], r["spool_ids"]) for r in doc["rows_added"]] == [(1, 2, doc["spool_ids"])]
    assert doc["error"].startswith("The import stopped.") and doc["fix"].startswith("Run the same command again")
    assert ("Leave out --again." in doc["fix"]) is again


def test_a_repeat_beside_another_one_counts_only_its_own_spools(sm, monkeypatch):
    from spoolwarden.inventory import import_once
    early = import_once.status(sm, _items())
    assert _import(sm)["add"] == 5
    real, told = import_once.status, []

    def stale(*a, **k):
        told.append(1)
        return early if len(told) == 1 else real(*a, **k)
    monkeypatch.setattr(import_once, "status", stale)       # asked before the other one made anything
    out = _import(sm)
    assert out["add"] == 0 and out["spool_ids"] == [] and out["imported"] == "whole" and _count(sm) == 5


def _items() -> list[dict]:
    from spoolwarden import csv_io
    return [csv_io._spool_row_to_item(row)[0] for row in csv_io._decode_csv(FILE)]


def test_a_removed_spool_leaves_the_import_done(sm):
    _import(sm)
    sm._request("DELETE", f"spool/{sm.get('spool')[0]['id']}")
    out = _import(sm)
    assert out["add"] == 0 and ", 5 spools." in out["message"] and _count(sm) == 4


def test_a_stopped_import_is_finished_without_making_a_removed_spool_again(sm):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, 2, InventoryError("gone"))
    with pytest.raises(csv_io.CsvError):
        _import(sm)
    sm._request("DELETE", f"spool/{sm.get('spool')[0]['id']}")
    assert _import(sm)["add"] == 4 and _count(sm) == 4


def _tidy_all() -> None:
    import time

    from spoolwarden.inventory import save_records
    save_records.tidy(time.time() + save_records.KEEP_S + 60)


def test_after_the_records_are_pruned_nothing_is_added_by_itself(sm):
    _import(sm)
    _tidy_all()
    out = _import(sm)
    assert out["imported"] == "whole" and out["add"] == 0 and _count(sm) == 5
    assert "no longer keeps the details. 5 of its 5 spools were added" in out["message"]
    assert _import(sm, again=True)["add"] == 5 and _count(sm) == 10


def test_a_stopped_import_whose_first_record_is_pruned_is_still_finished(sm):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, 3, InventoryError("gone"))
    with pytest.raises(csv_io.CsvError):
        _import(sm)
    _tidy_all()
    assert _import(sm)["add"] == 3 and _count(sm) == 5


@pytest.mark.parametrize(("spool", "made", "row", "code", "after"), [
    (3, 2, 2, "csv_import_stopped", 5),     # the first spool of the second save: nothing of it is there
    (4, 3, 2, "csv_import_partly", 3),      # the second one: the inventory's refusal ends that save for good
])
def test_a_refusal_part_way_tells_count_and_row(sm, spool, made, row, code, after):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, spool, InventoryError("no room", status=422))
    with pytest.raises(csv_io.CsvError) as stopped:
        _import(sm)
    assert stopped.value.code == code and len(stopped.value.spool_ids) == made == _count(sm)
    assert f"{made} of 5 spools are added; the first one that is missing is from row {row}." in str(stopped.value)
    out = _import(sm)
    assert out["add"] == after - made and _count(sm) == after
    if code == "csv_import_partly":
        assert out["imported"] == "ended" and _import(sm, again=True)["add"] == 5 and _count(sm) == 8


def test_a_changed_file_is_another_import(sm):
    _import(sm)
    assert _import(sm, FILE.replace("Red", "Blue"))["add"] == 5 and _count(sm) == 10


# ---------------------------------------------------------------- file modes only

def test_without_an_id_an_import_works_as_before(sm):
    for _ in range(2):
        out = _import(sm, import_id=None)
    assert _count(sm) == 10 and "before" not in out and len(out["spool_ids"]) == 5


def test_an_inventory_without_marks_imports_as_without_an_id(sm):
    sm.inventory_backend_key = "external"
    out = _import(sm)
    assert _count(sm) == 5 and "before" not in out and len(out["spool_ids"]) == 5


def test_a_lost_answer_of_a_spool_is_told_and_the_repeat_finishes(sm):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError

    def down(method, path, body):
        if method == "POST" and path.startswith("spool/save") and _count(sm) >= 3:
            raise InventoryError("lost", unsure=True)
    sm.after = down
    with pytest.raises(csv_io.CsvError) as stopped:
        _import(sm)
    assert stopped.value.code == "csv_import_stopped"
    sm.after = lambda *a: None
    there = _count(sm)
    assert _import(sm)["add"] == 5 - there and _count(sm) == 5


def test_no_save_of_an_import_holds_more_than_a_part(sm):
    from spoolwarden.inventory import import_once, save_records
    _import(sm)
    assert sorted(save_records.load(k)["total"] for k in save_records.keys()) == [1, 2, 2]
    big = [{"count": 3000}, {"count": 2000}]
    sizes = [sum(it["count"] for _, it in part) for part in import_once.parts(big)]
    assert sum(sizes) == 5000 and max(sizes) == PART


def test_the_shipped_part_is_small(folders):
    from spoolwarden.inventory import import_once
    assert import_once.PART <= 100


def test_the_keeper_leaves_the_command_lines_save_alone_while_it_is_young(sm, monkeypatch):
    from spoolwarden.inventory import save_records, save_replay
    _at_spool(sm, 2, Killed())
    with pytest.raises(Killed):
        _import(sm, import_id=None, command_line=True)
    key, = save_records.keys()
    assert save_replay._take_up(sm, key) is False and _count(sm) == 1
    monkeypatch.setattr(save_replay, "THEIRS_S", 0)
    save_replay._take_up(sm, key)
    assert _count(sm) == 2


@pytest.mark.parametrize("spool", [1, 2, 3, 5])
def test_the_same_command_finishes_a_stopped_import(sm, monkeypatch, tmp_path, capsys, spool):
    _at_spool(sm, spool, Killed())
    with pytest.raises(Killed):
        _cli(sm, monkeypatch, tmp_path)
    assert _count(sm) == spool - 1
    assert _cli(sm, monkeypatch, tmp_path)[0] == 0 and _count(sm) == 5
    assert "was imported" not in capsys.readouterr().out


def test_one_client_finishes_what_another_began(sm, monkeypatch, tmp_path):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, 3, InventoryError("gone"))
    with pytest.raises(csv_io.CsvError):
        _import(sm)
    assert _cli(sm, monkeypatch, tmp_path)[0] == 0 and _count(sm) == 5
    assert _import(sm, import_id=OTHER)["add"] == 0 and _count(sm) == 5


def test_the_command_does_not_add_again_after_an_import_that_cannot_be_finished(sm, monkeypatch, tmp_path):
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, 4, InventoryError("no room", status=422))
    assert _cli(sm, monkeypatch, tmp_path)[0] != 0 and _count(sm) == 3
    assert _cli(sm, monkeypatch, tmp_path)[0] != 0 and _count(sm) == 3
    assert _cli(sm, monkeypatch, tmp_path, again=True)[0] == 0 and _count(sm) == 8


def test_the_api_and_the_setup_page_pass_the_id_and_the_word_on(folders, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from spoolwarden import csv_io
    from spoolwarden.api import routes_spools
    from spoolwarden.setup_console import history_tab

    seen = []
    monkeypatch.setattr(csv_io, "import_spools",
                        lambda sm, text, **kw: seen.append((kw.get("import_id"), kw.get("again"))) or {})
    monkeypatch.setattr(routes_spools, "get_ctx", lambda request: SimpleNamespace(sm=None, rules=lambda: RULES))

    async def stream():
        yield FILE.encode()
    request = SimpleNamespace(stream=stream, query_params={"dry_run": "0", "import_id": IMPORT, "again": "true"})
    asyncio.run(routes_spools.import_spools_route(request))
    monkeypatch.setattr(history_tab, "configured_client", lambda *a, **k: None)
    history_tab._call_import(SimpleNamespace(), "spools", FILE, False, {"type": "cli"}, IMPORT, True)
    assert seen == [(IMPORT, True), (IMPORT, True)]


def test_a_wrong_id_is_refused(sm):
    from spoolwarden import csv_io
    with pytest.raises(csv_io.CsvError) as refused:
        _import(sm, import_id="7")
    assert refused.value.status == 400 and _count(sm) == 0


if __name__ == "__main__":
    _child(Path(sys.argv[1]), json.loads(sys.argv[2]))
