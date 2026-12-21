"""T06-5b: the independent look asks the file stores and the imported database the same questions through the
program's own readers. A record an adapter misreads passes the validation, which reads through that adapter, and is
caught here. The inventory fixtures are those of the T03-9 adapter tests."""
from __future__ import annotations

import ast
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, inventory_database
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store import import_registry
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look, import_rows

RUN = "5" * 32                                                          # the run of these tests
QUESTION = {q.name: q for q in import_look.QUESTIONS}                  # by name
INVENTORY = (QUESTION["inventory"],)                                    # the question the PostgreSQL tests ask
I01 = next(a for a in import_rows.ADAPTERS if a.codes == ("I01",))      # the adapter of the inventory records


@pytest.fixture
def source(tmp_path) -> core.Source:
    found = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "var" / "inventory")
    for folder in (found.etc, found.state, found.web, found.inventory):
        folder.mkdir(parents=True)
    return found


@pytest.fixture
def connection(pg_db, pg_cluster):
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) as found:
        yield found


def _inventory(source: core.Source) -> None:
    """One vendor, one filament and two spools, as test_w01_t03_9 makes them."""
    path = source.inventory / "inventory.db"
    inventory_database.create_empty(path)
    with closing(sqlite3.connect(path)) as db:
        inventory_database.import_inventory(
            db, vendors=[{"id": 3, "name": "Acme"}],
            filaments=[{"id": 4, "name": "PLA", "vendor": {"id": 3, "name": "Acme"}}],
            spools=[{"id": 5, "filament": {"id": 4}, "used_weight": 1.5, "location": "Shelf A"},
                    {"id": 9, "filament": {"id": 4}, "used_weight": 0}])


def _misreading(adapter: core.Adapter) -> core.Adapter:
    """The adapter, but it reads spool 5 as used 2.5 g and in another place: a fault the validation cannot see."""
    def read(source):
        for row in adapter.read(source):
            if isinstance(row, core.Row) and row.table == "inventory.spool" and row.key == (5,):
                payload = json.loads(row.values["payload"])
                payload.update(used_weight=2.5, location="Shelf B")
                row = core.Row(row.table, row.key, {**row.values, "payload": json.dumps(payload)})
            yield row
    return core.Adapter(adapter.codes, adapter.version, adapter.tables, read, adapter.control)


def _imported(connection, source, adapters) -> None:
    ci.open_run(connection, RUN, "cut-5b", adapters)
    ci.import_all(connection, connection, RUN, source, adapters)    # secrets need the second connection


def test_a_misreading_adapter_passes_the_validation_and_the_look_catches_it(connection, source, tmp_path):
    _inventory(source)
    adapters = (_misreading(I01),)
    _imported(connection, source, adapters)
    assert cv.validate(connection, RUN, source, adapters, trail=lambda connection: True).ok
    report = import_look.look(connection, source, run_id=RUN, questions=INVENTORY, work=tmp_path / "look")
    found = {(d.record, d.field): (d.source, d.target) for d in report.differences}
    assert found[("spool 5", "used_weight")] == ("1.5", "2.5")
    assert found[("spool 5", "location")] == ("Shelf A", "Shelf B")
    assert {record for record, _field in found} == {"spool 5"}
    assert not (tmp_path / "look").exists()


def test_a_true_import_answers_the_same(connection, source, tmp_path):
    _inventory(source)
    _imported(connection, source, (I01,))
    report = import_look.look(connection, source, run_id=RUN, questions=INVENTORY, work=tmp_path / "look")
    assert report.ok and report.asked == ["inventory"]


def test_a_missing_record_is_named(connection, source, tmp_path):
    _inventory(source)
    _imported(connection, source, (I01,))
    with connection.transaction():
        connection.execute("DELETE FROM inventory.spool WHERE id = 9")
    report = import_look.look(connection, source, run_id=RUN, questions=INVENTORY, work=tmp_path / "look")
    assert [(d.record, d.field, d.source, d.target) for d in report.differences] == [
        ("spool 9", "", "present", import_look.NONE)]


def test_a_reader_that_fails_is_a_failure_never_empty(source, tmp_path):
    (source.inventory / "inventory.db").write_bytes(b"not a database at all")
    with pytest.raises(import_look.LookFailed) as raised:
        import_look.look(None, source, questions=INVENTORY, work=tmp_path / "look")
    assert raised.value.question == "inventory"
    assert not (tmp_path / "look").exists()


def test_a_database_that_does_not_answer_is_a_failure(source, tmp_path):
    class Gone:
        def execute(self, *a, **k):
            raise OSError("connection refused")

    with pytest.raises(import_look.LookFailed, match="database"):
        import_look.look(Gone(), source, questions=INVENTORY, work=tmp_path / "look")


def test_a_secret_shows_only_that_it_differs():
    printers = QUESTION["printers"]
    found = import_look.compare(printers, {"printer a": {"name": "A", "access_code": "1234"}},
                                {"printer a": {"name": "B", "access_code": "9999"}})
    assert [(d.field, d.source, d.target) for d in found] == [
        ("access_code", import_look.SECRET, import_look.SECRET), ("name", "A", "B")]
    secrets = import_look.compare(QUESTION["secrets"], {"anthropic key": "k1"}, {"anthropic key": "k2"})
    assert [(d.source, d.target) for d in secrets] == [(import_look.SECRET, import_look.SECRET)]
    assert "k1" not in repr(secrets) and "9999" not in repr(found)


def test_token_hashes_and_code_digests_never_show(source, monkeypatch):
    """Review 4: a device's token hash and a request's digest differ as "differs", in the text and in look.json."""
    left, right = "ab" * 32, "cd" * 32
    found = import_look.compare(QUESTION["devices and pairings"],
                                {"device d1": {"hash": left, "name": "A"}, "station request r1 approved":
                                 {"request_id": left, "digest": left}},
                                {"device d1": {"hash": right, "name": "A"}, "station request r1 approved":
                                 {"request_id": right, "digest": right}})
    assert {(d.field, d.source, d.target) for d in found} == {
        (name, import_look.SECRET, import_look.SECRET) for name in ("hash", "request_id", "digest")}
    report = import_look.Report(["devices and pairings"], found)
    monkeypatch.setattr(import_look, "look", lambda owner, src, run_id=None, left_out_by=(): report)
    with pytest.raises(freezer.FreezeRefused) as refused:
        import_look.check_frozen(None, SimpleNamespace(source=source, run_id=RUN))
    saved = (source.state.parent / import_look.REPORT).read_text(encoding="utf-8")
    for text in (str(refused.value), saved, repr(found)):
        assert left not in text and right not in text


def test_a_security_event_leaves_the_look_only_as_counts(connection, source, tmp_path, monkeypatch):
    """D534: the look reads security events for the root command line; no kind, actor or text reaches the owner."""
    from spoolwarden.events.sqlite_backend import EventStore

    EventStore(source.state / "events").write("auth.login_failed", "hub", {"type": "user", "name": "canary-actor"},
                                              {"username": "canary-text", "method": "local"})
    report = import_look.look(connection, source, run_id=RUN, questions=(QUESTION["events"],), work=tmp_path / "look")
    assert report.differences      # the event is in the files and not in the database
    monkeypatch.setattr(import_look, "look", lambda owner, src, run_id=None, left_out_by=(): report)
    with pytest.raises(freezer.FreezeRefused) as refused:
        import_look.check_frozen(None, SimpleNamespace(source=source, run_id=RUN))
    for text in (import_look.describe(report), str(refused.value)):
        assert not any(word in text for word in ("auth.login_failed", "canary-actor", "canary-text"))


def test_numbers_and_flags_are_compared_as_values():
    question = QUESTION["inventory"]
    assert not import_look.compare(question, {"r": {"at": 1.0000001, "n": 1}}, {"r": {"at": 1.0000004, "n": 1.0}})
    assert import_look.compare(question, {"r": {"on": True}}, {"r": {"on": 1}})
    assert import_look.compare(question, {"r": {"w": 1.5}}, {"r": {"w": 1.6}})


def test_the_readers_see_the_side_only_while_it_is_asked(source, monkeypatch):
    from spoolwarden import config, moved_store

    monkeypatch.delenv("SPOOLWARDEN_STATE", raising=False)
    before = (dm.read_mode, moved_store.read, moved_store.write)
    side = import_look.Side(import_look.FILES, source=source)
    with import_look._program(dm.LEGACY_SPLIT, side):
        assert dm.read_mode().mode == dm.LEGACY_SPLIT and config.paths().state == source.state
        with pytest.raises(import_look.LookFailed), moved_store.write():
            pass
    assert (dm.read_mode, moved_store.read, moved_store.write) == before
    assert "SPOOLWARDEN_STATE" not in os.environ


def test_a_difference_keeps_the_run_frozen_and_is_saved_without_secrets(source, monkeypatch):
    run = SimpleNamespace(source=source, run_id=RUN)
    report = import_look.Report(["secrets", "inventory"], [
        import_look.Difference("secrets", "anthropic key", "", import_look.SECRET, import_look.SECRET),
        import_look.Difference("inventory", "spool 5", "used_weight", "1.5", "2.5")])
    monkeypatch.setattr(import_look, "look", lambda owner, src, run_id=None, left_out_by=(): report)
    with pytest.raises(freezer.FreezeRefused, match="spool 5 used_weight: files 1.5, database 2.5"):
        import_look.check_frozen(None, run)
    saved = Path(source.state.parent / import_look.REPORT)
    assert len(json.loads(saved.read_text())["differences"]) == 2 and json.loads(saved.read_text())["not_asked"]
    if os.name != "nt":
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600


def test_a_failed_look_keeps_the_run_frozen(source, monkeypatch):
    def failing(owner, src, run_id=None, left_out_by=()):
        raise import_look.LookFailed("events", "OSError")

    monkeypatch.setattr(import_look, "look", failing)
    with pytest.raises(freezer.FreezeRefused, match="could not be compared"):
        import_look.check_frozen(None, SimpleNamespace(source=source, run_id=RUN))


@pytest.mark.skipif(os.name == "nt", reason="root and second file names are POSIX")
def test_the_readers_copy_has_no_second_names_and_root_reads_it(source, tmp_path, monkeypatch):
    """As root safe_fs refuses a file with two names; the look's copy must be a real copy (review 1)."""
    from spoolwarden import pairing, safe_fs, storage

    for root, name in (("etc", "SPOOLWARDEN_ETC"), ("state", "SPOOLWARDEN_STATE")):
        monkeypatch.setenv(name, str(getattr(source, root)))
    loc = storage.Location
    storage.save(storage.Storage([loc("Shelf", limit=10, fill=storage.ANY),
                                  loc("Overflow", overflow=True, default_overflow=True),
                                  loc("Sealed", sealed=True)]))
    pairing._write("devices.json", [{"id": "0123456789ab", "name": "bench", "hash": "ab" * 32, "paired": 1000.0}])
    assert (source.state / "storage.xml").is_file() and (source.state / "devices.xml").is_file()
    copied = import_look._copy(source, tmp_path / "look")
    files = [Path(folder) / name for folder, _dirs, names in os.walk(tmp_path / "look") for name in names]
    assert files and all(path.stat().st_nlink == 1 for path in files)
    monkeypatch.setattr(safe_fs, "_as_root", lambda: True)
    side = import_look.Side(import_look.FILES, source=copied)
    assert import_look._ask(QUESTION["storage locations"], side, dm.LEGACY_SPLIT)["storage locations"]
    devices = import_look._ask(QUESTION["devices and pairings"], side, dm.LEGACY_SPLIT)
    assert "device 0123456789ab" in devices


def test_a_refusal_names_one_record_exactly():
    key = import_look.left_out.refusal_key
    assert key("C13", "devices.xml device d1") == ("C13", "d1")
    assert key("C15", "station-requests.json request number 2") == ("C15", "#2")
    assert key("C15", "station-requests.xml entry number 3") == ("C15", "#3")
    assert key("S04", "printers.xml printer P1") == ("S04", "P1")
    assert key("C01", "lines.xml line L1") == ("C01", "L1")
    assert key("C13", "devices.xml") is None and key("C14", "pending.xml entry number 1") is None
    assert key("C13", "printers.xml device d1") is None        # another file


def _requests(source, monkeypatch, tmp_path):
    """Two devices and two station requests in the files; the database answer lacks one of each."""
    from spoolwarden import pairing

    for root, name in (("etc", "SPOOLWARDEN_ETC"), ("state", "SPOOLWARDEN_STATE")):
        monkeypatch.setenv(name, str(getattr(source, root)))
    pairing._write("devices.json", [{"id": f"d{n}", "name": f"bench {n}", "hash": f"{n}" * 64, "paired": 1000.0}
                                    for n in (1, 2)])
    pairing._write("station-requests.json", [{"id": f"r{n}", "request_id": f"{n}" * 64, "state": "approved",
                                              "expires": 1000.0} for n in (1, 2)])
    side = import_look.Side(import_look.FILES, source=import_look._copy(source, tmp_path / "look"))
    question = QUESTION["devices and pairings"]
    files = import_look._ask(question, side, dm.LEGACY_SPLIT)
    assert set(files) == {"device d1", "device d2", "station request r1 approved", "station request r2 approved"}
    database = {k: v for k, v in files.items() if k not in ("device d1", "station request r1 approved")}
    return (question,), {question.name: (files, database)}, side.notes


def test_a_record_left_out_with_the_owners_yes_is_no_difference(source, monkeypatch, tmp_path):
    """Review 3: an accepted refusal that names the record (by id, or by position) makes it "left out"."""
    questions, answers, notes = _requests(source, monkeypatch, tmp_path)
    refusals = [SimpleNamespace(code="C13", place="devices.xml device d1"),
                SimpleNamespace(code="C15", place="station-requests.xml request number 1")]
    report = import_look.judge(questions, answers, notes, refusals)
    assert report.ok
    assert sorted(d.record for d in report.left_out) == ["device d1", "station request r1 approved"]
    assert '"left_out"' in import_look.describe(report)


def test_a_record_missing_without_a_refusal_naming_it_is_a_difference(source, monkeypatch, tmp_path):
    questions, answers, notes = _requests(source, monkeypatch, tmp_path)
    others = [SimpleNamespace(code="C13", place="devices.xml device d2"),        # names a record that is there
              SimpleNamespace(code="C15", place="station-requests.xml request r9"),
              SimpleNamespace(code="C13", place="devices.xml")]                   # a whole file names no record
    report = import_look.judge(questions, answers, notes, others)
    assert sorted(d.record for d in report.differences) == ["device d1", "station request r1 approved"]
    assert not report.left_out


def test_pairing_codes_are_not_asked_and_say_why(source, tmp_path, monkeypatch):
    """The import never carries pending and spent codes over (C14): they are no difference (review 2)."""
    from spoolwarden import pairing

    for root, name in (("etc", "SPOOLWARDEN_ETC"), ("state", "SPOOLWARDEN_STATE")):
        monkeypatch.setenv(name, str(getattr(source, root)))
    pairing._write("pending.json", [{"code": "123456", "device": "d1", "expires": 1000.0, "attempts": 0}])
    pairing._write("spent.json", [{"hash": "cd" * 32, "at": 1000.0}])
    side = import_look.Side(import_look.FILES, source=import_look._copy(source, tmp_path / "look"))
    assert import_look._ask(QUESTION["devices and pairings"], side, dm.LEGACY_SPLIT) == {}
    assert any("C14" in line and "pairing codes" in line for line in import_look.NOT_ASKED)
    assert any(line.startswith("Hub settings") for line in import_look.NOT_ASKED)


def test_the_look_uses_neither_the_adapters_nor_their_rows():
    tree = ast.parse(Path(import_look.__file__).read_text(encoding="utf-8"))
    names = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    names |= {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
              for alias in node.names}
    assert not any("import_adapters" in n or "import_rows" in n for n in names)


def test_the_conversion_asks_the_look_before_anything_is_final():
    from spoolwarden.enterprise.store import conversion_recovery
    text = Path(conversion_recovery.__file__).read_text(encoding="utf-8")
    verify = text[text.index("def _verify"):text.index("def resolve")]
    assert verify.index("_validate(owner, run)") < verify.index("import_look.check_frozen(owner, run, agreed)")
    assert verify.index("run.accepted +=") < verify.index("import_look.check_frozen(owner, run, agreed)")


SERIAL = "01S00A000000001"                                              # the seeded printer


def _every_compared_store(hub) -> None:
    """What split_enterprise lacks of the stores the look compares: a printer and its slot map, a line, a preference,
    a station request and the three single secrets. Each through the program's own writer."""
    from spoolwarden import library, local_reader, pairing
    from spoolwarden.bridge import ams, registry
    from spoolwarden.cli import context
    from spoolwarden.inventory_client import InventoryClient
    from spoolwarden.profiles import lines
    from spoolwarden.setup_console import inventory_preferences_tab as preferences

    registry.upsert(registry.Printer(SERIAL, name="Bench", model="X1C", ip="192.168.1.50", access_code="12345678",
                                     configured=True))
    ams.save_map(SERIAL, ams.SlotMap(slots={"A1": {"ams_id": 0, "tray_id": 0, "global_id": 0}}, calibrated=True))
    with lines.locked():
        lines.save({"acme-pla": lines.Line("acme-pla", "Acme", "PLA", "PLA", None, "none", "P0a1b2c3",
                                           "2026-01-02T03:04:05Z", [1])})
    client = InventoryClient(hub.url)
    first = preferences.preferences(client, "account:source-admin", hub.authority)
    preferences.preferences(client, "account:source-admin", hub.authority,
                            {"authority": hub.authority, "revision": first["revision"], "action": "favorite",
                             "filament_id": 1})
    pairing._write("station-requests.json", [{"id": "0123456789ab", "request_id": "ef" * 32, "state": "approved",
                                              "expires": 4102444800.0, "name": "bench"}])
    context.write_key("look-test-key")
    local_reader.write_token("look-reader-token")
    library.write_token("look-library-token")


def test_a_true_import_of_a_filled_hub_answers_the_same_to_every_question(split_enterprise, connection, tmp_path,
                                                                          monkeypatch):
    """Review 5: every compared store holds a record, all adapters import it, and the look finds no difference."""
    from spoolwarden import config

    _every_compared_store(split_enterprise)
    paths = config.paths()
    live = core.Source(paths.etc, paths.state, paths.web, split_enterprise.inventory, paths.backups)
    source = import_look._copy(live, tmp_path / "snapshot")    # the inventory service still runs: freeze as a move does
    _imported(connection, source, import_registry.ADAPTERS)    # every store, as the conversion imports them
    asked, ask = {}, import_look._ask

    def counted(question, side, mode):
        found = ask(question, side, mode)
        asked.setdefault(question.name, {})[side.kind] = len(found)
        return found

    monkeypatch.setattr(import_look, "_ask", counted)
    report = import_look.look(connection, source, run_id=RUN, work=tmp_path / "look")
    assert report.differences == [] and report.left_out == []
    assert report.asked == [q.name for q in import_look.QUESTIONS]
    empty = [name for name, sides in asked.items() if not sides.get(import_look.FILES)]
    assert empty == [], f"the seed holds nothing for {empty}"


def test_the_api_replay_catches_what_a_misreading_adapter_imports(connection, source, tmp_path):
    """D500 4: the inventory service's API reads, replayed in process on both sides, differ for the misread spool."""
    _inventory(source)
    _imported(connection, source, (_misreading(I01),))
    report = import_look.look(connection, source, run_id=RUN, questions=(QUESTION["api replay"],),
                              work=tmp_path / "look")
    found = {(d.record, d.field): (d.source, d.target) for d in report.differences}
    spool = "GET " + import_look.look_replay.SPOOL
    assert found[(spool.format(5), "body.used_weight")] == ("1.5", "2.5")
    assert (spool.format(10), "status") not in found                # one past the highest: not found on both sides


def test_only_the_look_builds_the_replays_database_provider():
    """The provider over the look's connection skips the binding check: no service module may import it."""
    root = Path(import_look.__file__).resolve().parents[1]
    importers = []
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        names |= {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                  for alias in node.names}
        if any(name.endswith("look_replay") for name in names):
            importers.append(path.relative_to(root).as_posix())
    assert importers == ["inventory/import_look.py"]
