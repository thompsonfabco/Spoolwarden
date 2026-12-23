"""F91: a CSV spool import with an id adds the file's spools once, however often it is asked and wherever it stops. The
import runs against the real inventory service; the stops are real ends of a child process at every step that leaves it."""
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


def test_a_repeat_adds_nothing_and_the_same_file_on_purpose_adds_again(sm):
    first, again = _import(sm), _import(sm)
    assert _count(sm) == 5 and len(first["spool_ids"]) == 5 and again["spool_ids"] == [] and again["add"] == 0
    preview = _import(sm, dry_run=True)
    assert (preview["before"], preview["add"], preview["total"]) == (5, 0, 5)
    assert [r["line"] for r in preview["rows"]] == ["Already added"] * 3
    assert _import(sm, import_id=OTHER)["add"] == 5 and _count(sm) == 10


def test_without_an_id_an_import_works_as_before(sm):
    for _ in range(2):
        out = _import(sm, import_id=None)
    assert _count(sm) == 10 and "before" not in out and len(out["spool_ids"]) == 5


def test_an_inventory_without_marks_imports_as_without_an_id(sm):
    sm.inventory_backend_key = "external"
    out = _import(sm)
    assert _count(sm) == 5 and "before" not in out and len(out["spool_ids"]) == 5


def test_a_file_changed_between_two_tries_is_refused(sm):
    from spoolwarden import csv_io
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, 3, InventoryError("gone"))
    with pytest.raises(csv_io.CsvError):
        _import(sm)
    assert _count(sm) == 2                       # the first save is whole, the rest is not begun
    changed = FILE.replace("Acme,Grey,PLA,1000,1,", "Acme,Blue,PLA,1000,1,")       # only the last row differs
    for dry_run in (True, False):
        with pytest.raises(csv_io.CsvError) as refused:
            _import(sm, changed, dry_run=dry_run)
        assert refused.value.code == "csv_import_changed" and "nothing was added" in str(refused.value)
    assert _count(sm) == 2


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
    if code == "csv_import_partly":
        with pytest.raises(csv_io.CsvError):
            _import(sm)
    else:
        assert _import(sm)["add"] == after - made
    assert _count(sm) == after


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


def _cli(sm, monkeypatch, tmp_path) -> int:
    from spoolwarden import csv_io, history_cli
    monkeypatch.setattr(history_cli, "_need_root", lambda command: None)
    monkeypatch.setattr(history_cli, "confirmed", lambda *a, **k: None)
    monkeypatch.setattr(csv_io.storage, "current", lambda: RULES)
    (tmp_path / "spools.csv").write_text(FILE, encoding="utf-8")
    return history_cli.cmd_import(lambda: sm, kind="spools", file=str(tmp_path / "spools.csv"))


@pytest.mark.parametrize("spool", [1, 2, 3, 5])
def test_the_same_command_finishes_a_stopped_import(sm, monkeypatch, tmp_path, capsys, spool):
    _at_spool(sm, spool, Killed())
    with pytest.raises(Killed):
        _cli(sm, monkeypatch, tmp_path)
    assert _count(sm) == spool - 1
    assert _cli(sm, monkeypatch, tmp_path) == 0 and _count(sm) == 5
    assert "imported before" not in capsys.readouterr().out


def test_the_command_run_again_after_a_whole_import_says_so_and_adds_again(sm, monkeypatch, tmp_path, capsys):
    assert _cli(sm, monkeypatch, tmp_path) == 0
    assert "imported before" not in capsys.readouterr().out
    assert _cli(sm, monkeypatch, tmp_path) == 0 and _count(sm) == 10
    assert "This file was imported before. Going on adds its spools a second time." in capsys.readouterr().out


def test_the_command_does_not_stick_to_an_import_that_cannot_be_finished(sm, monkeypatch, tmp_path):
    from spoolwarden.inventory_client import InventoryError
    _at_spool(sm, 4, InventoryError("no room", status=422))
    assert _cli(sm, monkeypatch, tmp_path) != 0 and _count(sm) == 3
    assert _cli(sm, monkeypatch, tmp_path) == 0 and _count(sm) == 8


def test_the_api_and_the_setup_page_pass_the_id_on(folders, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from spoolwarden import csv_io
    from spoolwarden.api import routes_spools
    from spoolwarden.setup_console import history_tab

    seen = []
    monkeypatch.setattr(csv_io, "import_spools", lambda sm, text, **kw: seen.append(kw.get("import_id")) or {})
    monkeypatch.setattr(routes_spools, "get_ctx", lambda request: SimpleNamespace(sm=None, rules=lambda: RULES))

    async def stream():
        yield FILE.encode()
    request = SimpleNamespace(stream=stream, query_params={"dry_run": "0", "import_id": IMPORT})
    asyncio.run(routes_spools.import_spools_route(request))
    monkeypatch.setattr(history_tab, "configured_client", lambda *a, **k: None)
    history_tab._call_import(SimpleNamespace(), "spools", FILE, False, {"type": "cli"}, IMPORT)
    assert seen == [IMPORT, IMPORT]


def test_a_wrong_id_is_refused(sm):
    from spoolwarden import csv_io
    with pytest.raises(csv_io.CsvError) as refused:
        _import(sm, import_id="7")
    assert refused.value.status == 400 and _count(sm) == 0


if __name__ == "__main__":
    _child(Path(sys.argv[1]), json.loads(sys.argv[2]))
