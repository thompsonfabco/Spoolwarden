"""A resumed list rename must still address the original inventory and spools."""
import copy
import sqlite3
from contextlib import closing

import pytest

from spoolwarden import backup_io, config, csv_io, event_sink, events, inventory_identity, storage, storage_api
from spoolwarden.inventory_backends import NATIVE_URL
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.inventory_port import inventory_provider

HEADER = "name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed\n"  # the column row of a storage CSV
CSV = HEADER + 'Box,containers,,110,"Annex  ",any,,no,no,no\n'  # the import that renames the box's prefix
EDIT = HEADER + "Peer,bulk,17,,,any,,no,no,no\n"  # an unrelated change, to import while the rename is pending
OLD = ("Box 01", "Box 07", "Box 101")  # the spools' places before the rename
NEW = ("Annex  01", "Annex  07", "Annex  101")  # their places after it
# when each spool was registered, by id: tells one inventory's spools from another's
BIRTH = {i: f"2026-10-0{i}T12:00:00Z" for i in range(1, 4)}


class Interrupted(Exception):
    pass


class Client:
    """Native SQLite behind the same observation adapter used by the selected client."""
    inventory_backend_key = "native"  # the adapter names itself as the native backend
    base_url = NATIVE_URL  # the address the inventory identity is taken from

    def __init__(self, path, places=OLD, registrations=BIRTH):
        self.path = path
        self.moves = []
        self.stop = None
        self.after_patch = None
        with closing(sqlite3.connect(path)) as db:
            import_inventory(db, vendors=[], filaments=[{"id": 1, "name": "PLA", "weight": 1000}],
                             spools=[{"id": sid, "filament_id": 1, "location": text, "initial_weight": 1000,
                                      "used_weight": 0, "registered": registrations[sid]}
                                     for sid, text in enumerate(places, 1)])

    def get(self, key):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            native = NativeInventory(db)
            return native.list_spools() if key == "spool" else native.get_spool(int(key.split("/")[1]))

    def patch(self, key, body):
        sid = int(key.split("/")[1])
        with closing(sqlite3.connect(self.path)) as db:
            row = NativeInventory(db).update_spool(sid, body)
        self.moves.append(sid)
        if self.after_patch:
            self.after_patch(sid)
        if sid == self.stop:
            raise Interrupted
        return row

    def positions(self):
        return tuple(row["location"] for row in self.get("spool"))


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        folder = tmp_path / name
        folder.mkdir(exist_ok=True)
        for prefix in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(prefix + name.upper(), str(folder))
    assert storage._file() == tmp_path / "state" / "storage.xml"
    cfg = config.load()
    cfg.update(inventory_backend="native", spoolman_url=NATIVE_URL, modules={"server": True})
    config.save(cfg)
    monkeypatch.setattr(storage, "_cache", None)
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(events.EventStore()))
    storage.save(storage.Storage([
        storage.Location("Peer", limit=10, fill=storage.ANY),
        storage.Location("Box", storage.CONTAINERS, count=110, fill=storage.ANY),
        storage.Location("Overflow", overflow=True, default_overflow=True),
        storage.Location("Sealed", sealed=True),
    ]))
    return Client(tmp_path / "initial.db")


def reopen():
    return storage.from_xml(storage._file().read_text(encoding="utf-8"))


def request_body(sm):
    base = storage_api.current_view(sm)["locations"]
    return {"base_locations": base, "locations": copy.deepcopy(base)}


def interrupt(sm, after=1):
    sm.stop = after
    with pytest.raises(Interrupted):
        csv_io.import_locations(CSV, sm=sm, dry_run=False)
    sm.stop = None
    assert sm.moves == list(range(1, after + 1))
    assert sm.positions() == NEW[:after] + OLD[after:]
    plan = reopen().rename_plan
    assert plan["spools"] == [[i, old, new] for i, (old, new) in enumerate(zip(OLD, NEW), 1)]
    assert plan["containers"] == {"Box ": ["loc-2", "Box"]}
    assert plan["authority"] == inventory_identity.client_authority(sm)
    assert plan["registered"] == BIRTH
    assert csv_io.import_locations(EDIT, sm=sm, dry_run=False)["change"] == 1
    assert reopen().rename_plan == plan and reopen().by_name("Peer").limit == 17
    assert not events.EventStore().last_id()
    return plan


def refuse(sm, *, mismatch=False):
    original = storage._file().read_bytes()
    rows = sm.get("spool")
    moves = list(sm.moves)
    with event_sink.capture() as recorded, pytest.raises(storage_api.StorageRefused) as error:
        storage_api.save(sm, request_body(sm))
    assert error.value.status == 409 and storage_api.say("storage_fix_review_inventory") in str(error.value)
    reason = "storage_error_inventory_mismatch" if mismatch else "storage_error_inventory_identity"
    assert storage_api.say(reason) in str(error.value)
    assert sm.get("spool") == rows and sm.moves == moves
    assert storage._file().read_bytes() == original
    assert not recorded and not events.EventStore().last_id()


@pytest.mark.parametrize("case", ["partial", "all-moved", "moved-away"])
def test_same_inventory(client, case):
    interrupt(client, 3 if case == "all-moved" else 1)
    if case == "moved-away":
        with closing(sqlite3.connect(client.path)) as db:
            NativeInventory(db).update_spool(2, {"location": "Peer"})
    with event_sink.acting({"type": "user", "id": "resumer"}):
        reply = storage_api.save(client, request_body(client))
    assert reply["saved"] and reply["updated"] == (2 if case == "moved-away" else 3)
    assert client.moves == ([1, 3] if case == "moved-away" else [1, 2, 3])
    assert client.positions() == ((NEW[0], "Peer", NEW[2]) if case == "moved-away" else NEW)
    final = reopen()
    assert not final.rename_pending and final.by_name("Peer").limit == 17
    assert (final.by_name("Box").id, final.by_name("Box").prefix) == ("loc-2", "Annex  ")
    journal = events.EventStore()
    assert journal.last_id() == 1 and journal.get(1)["actor"]["id"] == "resumer"


@pytest.mark.parametrize("case", ["generation", "first-moved", "reassigned", "last", "missing", "untagged"])
def test_wrong_inventory_refused_before_any_move(client, case, tmp_path):
    plan = interrupt(client)
    births = dict(BIRTH)
    if case in ("first-moved", "reassigned", "last"):
        births[{"first-moved": 1, "reassigned": 2, "last": 3}[case]] = "2026-12-01T12:00:00Z"
    if case == "missing":
        births[3] = None
    positions = OLD if case == "generation" else client.positions()
    replacement = Client(tmp_path / "replacement.db", positions, births)
    if case == "generation":
        inventory_identity.rotate(config.load(), expected=plan["authority"])
    if case == "untagged":
        replacement.inventory_backend_key = None
    observed = inventory_provider(replacement).list_spools()
    assert [row.get("registered") for row in observed] == list(births.values())
    if case != "untagged":
        assert (observed[0].authority != plan["authority"]) == (case == "generation")
    refuse(replacement, mismatch=case not in ("missing", "untagged"))
    assert reopen().rename_plan == plan and client.positions() == (NEW[0], OLD[1], OLD[2])


@pytest.mark.parametrize("sid", [2, 3])
def test_generation_changed_during_resume(client, sid):
    plan = interrupt(client)

    def rotate(moved):
        if moved == sid:
            inventory_identity.rotate(config.load(), expected=plan["authority"])

    client.after_patch = rotate
    before = storage._file().read_bytes()
    with pytest.raises(storage_api.StorageRefused) as exc:
        storage_api.save(client, request_body(client))
    assert exc.value.status == 409
    assert client.moves == list(range(1, sid + 1))
    assert client.positions() == NEW[:sid] + OLD[sid:]
    assert storage._file().read_bytes() == before and not events.EventStore().last_id()


def test_managed_rotation_does_not_rebind(client):
    plan = interrupt(client)
    backup_io.rotate_restored_inventory()
    assert inventory_identity.client_authority(client) != plan["authority"]
    refuse(client, mismatch=True)
    assert reopen().rename_plan == plan


def test_missing_registration_at_creation(tmp_path, client):
    incomplete = Client(tmp_path / "missing.db", registrations={**BIRTH, 3: None})
    original = storage._file().read_bytes()
    with pytest.raises(csv_io.CsvError) as error:
        csv_io.import_locations(CSV, sm=incomplete, dry_run=False)
    assert error.value.status == 409 and not incomplete.moves
    assert storage._file().read_bytes() == original and not events.EventStore().last_id()


def test_unbound_legacy_plan_refuses_tagged_client(client):
    storage.set_rename_plan({"renames": [["Box ", "Annex  ", True]],
                             "spools": [[i, old, new] for i, (old, new) in enumerate(zip(OLD, NEW), 1)]})
    refuse(client)


def test_direct_untagged_registration_is_checked_without_inventing_an_origin(client, tmp_path):
    client.inventory_backend_key = None
    client.stop = 1
    with pytest.raises(Interrupted):
        csv_io.import_locations(CSV, sm=client, dry_run=False)
    plan = reopen().rename_plan
    assert "authority" not in plan and plan["registered"] == BIRTH
    other = Client(tmp_path / "other.db", client.positions(), {**BIRTH, 3: "2026-12-01T12:00:00Z"})
    other.inventory_backend_key = None
    refuse(other, mismatch=True)
    client.stop = None
    assert storage_api.save(client, request_body(client))["saved"]
    assert client.positions() == NEW and client.moves == [1, 2, 3]


@pytest.mark.parametrize("bad", ["partial", "mixed", "blank", "invalid", "duplicate"])
def test_invalid_initial_evidence_is_refused_before_recording(client, monkeypatch, bad):
    from spoolwarden.inventory_port import SpoolmanInventory

    def observed(provider, *, archived=False):
        origin = inventory_identity.client_authority(client)
        rows = [inventory_identity.ObservedSpool(row, origin) for row in client.get("spool")]
        if bad == "partial":
            rows[-1] = dict(rows[-1])
        elif bad == "mixed":
            rows[-1].authority = "a" * 64 if origin != "a" * 64 else "b" * 64
        elif bad == "blank":
            rows[-1]["registered"] = ""
        elif bad == "invalid":
            rows[-1]["registered"] = "not-a-time"
        else:
            rows.append(rows[-1])
        return rows

    monkeypatch.setattr(SpoolmanInventory, "list_spools", observed)
    original = storage._file().read_bytes()
    with pytest.raises(csv_io.CsvError) as exc:
        csv_io.import_locations(CSV, sm=client, dry_run=False)
    assert exc.value.status == 409 and not client.moves
    assert storage._file().read_bytes() == original and not events.EventStore().last_id()


@pytest.mark.parametrize("value", [None, "", "not-a-generation"])
def test_failed_paired_reader_never_downgrades(client, value):
    client.inventory_backend_key = None
    client.paired_inventory_authority = lambda: value
    original = storage._file().read_bytes()
    with pytest.raises(csv_io.CsvError) as exc:
        csv_io.import_locations(CSV, sm=client, dry_run=False)
    assert exc.value.status == 409
    assert not client.moves and storage._file().read_bytes() == original


def test_no_move_edit_ignores_absent_generation(client):
    client.inventory_backend_key = None
    client.paired_inventory_authority = lambda: None
    assert csv_io.import_locations(EDIT, sm=client, dry_run=False)["change"] == 1
    assert not client.moves and reopen().by_name("Peer").limit == 17


@pytest.mark.parametrize("fault", ["partial", "invalid", "empty-authority"])
def test_bad_binding_is_not_a_legacy_plan(client, fault):
    from xml.etree import ElementTree

    interrupt(client)
    root = ElementTree.parse(storage._file()).getroot()
    if fault == "empty-authority":
        root.find("rename").set("inventory-authority", "")
    else:
        last = root.findall("rename/spool")[-1]
        if fault == "partial":
            del last.attrib["registered"]
        else:
            last.set("registered", "bad")
    with pytest.raises(storage.Unreadable):
        storage.from_xml(ElementTree.tostring(root, encoding="unicode"))


def test_bulk_plan_cannot_be_finalized_by_an_inventory_only_call(client):
    from spoolwarden import inventory

    with closing(sqlite3.connect(client.path)) as db:
        NativeInventory(db).update_spool(1, {"location": "Peer"})
    body = request_body(client)
    body["locations"][0]["name"] = "Bulk"
    client.stop = 1
    with pytest.raises(Interrupted):
        storage_api.save(client, body)
    plan = reopen().rename_plan
    assert plan["authority"] == inventory_identity.client_authority(client)
    assert plan["registered"] == {1: BIRTH[1]}
    with pytest.raises(inventory.RenamePending):
        inventory.rename_locations(client, [])
    assert reopen().rename_plan == plan and not events.EventStore().last_id()


@pytest.mark.parametrize("paired", [False, True])
def test_authority_from_observations_or_paired_reader(client, paired):
    origin = inventory_identity.client_authority(client)
    client.inventory_backend_key = None
    if paired:
        client.paired_inventory_authority = lambda: origin
    else:
        read = client.get

        def observe(key):
            rows = read(key)
            if isinstance(rows, list):
                return [inventory_identity.ObservedSpool(row, origin) for row in rows]
            return inventory_identity.ObservedSpool(rows, origin)

        client.get = observe
    client.stop = 1
    with pytest.raises(Interrupted):
        csv_io.import_locations(CSV, sm=client, dry_run=False)
    assert reopen().rename_plan["authority"] == origin
    if paired:
        client.paired_inventory_authority = lambda: None
        refuse(client)
        client.paired_inventory_authority = lambda: origin
    assert storage_api.save(client, request_body(client))["saved"]
    assert client.moves == [1, 2, 3] and client.positions() == NEW


@pytest.mark.parametrize("at", ["apply", "publish"])
def test_last_registration_disappears(client, at):
    plan = interrupt(client)
    before = storage._file().read_bytes()
    read = client.get

    def lose_registration(key):
        result = read(key)
        if at == "apply" and key == "spool/3":
            result.pop("registered")
        if at == "publish" and key == "spool" and client.moves == [1, 2, 3]:
            result[-1].pop("registered")
        return result

    client.get = lose_registration
    with pytest.raises(storage_api.StorageRefused) as exc:
        storage_api.save(client, request_body(client))
    assert exc.value.status == 409
    assert client.moves == ([1, 2] if at == "apply" else [1, 2, 3])
    assert reopen().rename_plan == plan and not events.EventStore().last_id()
    assert storage._file().read_bytes() == before
