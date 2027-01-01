"""Inventory provider guarantees shared by catalogue, lookup and stock consumers."""

import sqlite3
from contextlib import closing

import pytest

from spoolwarden import demo, inventory_identity, inventory_port, storage
from spoolwarden.inventory import provider, queries
from spoolwarden.inventory_backends import CompatibleClient
from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_database import NativeInventory, import_inventory
from spoolwarden.inventory_port import inventory_provider


# Each row describes one public call and the corresponding wire request.
CASES = [
    ("list_spools", (), {}, "GET", "spool", None),
    ("list_spools", (), {"archived": True}, "GET", "spool?allow_archived=true", None),
    ("get_spool", (71,), {}, "GET", "spool/71", None),
    ("list_filaments", (), {}, "GET", "filament", None),
    ("get_filament", (23,), {}, "GET", "filament/23", None),
    ("list_vendors", (), {}, "GET", "vendor", None),
    ("create_vendor", ({"name": "Alpha"},), {}, "POST", "vendor", {"name": "Alpha"}),
    ("create_filament", ({"vendor_id": 5},), {}, "POST", "filament", {"vendor_id": 5}),
    ("create_spool", ({"filament_id": 23},), {}, "POST", "spool", {"filament_id": 23}),
    ("update_spool", (71, {"location": "A"}), {}, "PATCH", "spool/71", {"location": "A"}),
    ("update_filament", (23, {"name": "Blue"}), {}, "PATCH", "filament/23", {"name": "Blue"}),
    ("record_usage", (71, 4.25), {}, "PUT", "spool/71/use", {"use_weight": 4.25}),
    ("record_usage", (71, -1.5), {}, "PUT", "spool/71/use", {"use_weight": -1.5}),
]


def test_public_surface():
    for name in ("InventoryProvider", _compatibility_adapter().__name__, "inventory_provider"):
        assert getattr(provider, name) is getattr(inventory_port, name)
    published = {name for name, value in vars(provider.InventoryProvider).items()
                 if not name.startswith("_") and callable(value)}
    assert published == {row[0] for row in CASES}


@pytest.mark.parametrize("case", CASES, ids=[
    "active", "archived", "spool", "filaments", "filament", "vendors", "new-vendor",
    "new-filament", "new-spool", "move", "rename", "debit", "return",
])
def test_contributed_request_and_refusal(monkeypatch, case):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    name, args, kwargs, method, path, body = case
    calls = []
    reply = [{"id": 7}] if name.startswith("list_") else {"id": 7}

    def request(*received):
        calls.append(received)
        if len(calls) == 1:
            raise InventoryError("private detail", status=409, body={"used_by": [3]})
        return reply

    call = getattr(inventory_provider(CompatibleClient("http://inventory.invalid", 2, request)), name)
    with pytest.raises(InventoryError) as error:
        call(*args, **kwargs)
    assert calls == [(method, path, body)]
    assert error.value.status == 409 and error.value.body == {"used_by": [3]}
    assert "private detail" not in str(error.value)
    assert not error.value.unsure
    assert call(*args, **kwargs) == reply
    assert calls == [(method, path, body)] * 2


def test_uncertain_usage_is_not_repeated(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    calls = []

    def lost(*received):
        calls.append(received)
        raise TimeoutError("private detail")

    port = inventory_provider(CompatibleClient("http://inventory.invalid", 2, lost))
    with pytest.raises(InventoryError) as error:
        port.record_usage(71, 4.25)
    assert error.value.unsure and not error.value.unsent and error.value.status is None
    assert "private detail" not in str(error.value)
    assert calls == [("PUT", "spool/71/use", {"use_weight": 4.25})]


def test_dynamic_proxy_uses_real_transport():
    class Partial:
        def __getattr__(self, name):
            return lambda *args: pytest.fail(name)

        def get(self, path):
            assert path == "vendor"
            return [{"id": 5, "name": "Alpha", "empty_spool_weight": 90}]

    assert queries.vendors(Partial()) == [{"id": 5, "name": "Alpha", "tare": 90}]


def test_generation_change_and_recovery(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: False)
    generation = "a" * 64
    calls = []

    def identity(key, url, demo_mode):
        assert (key, url, demo_mode) == ("extra.transport", "http://inventory.invalid", False)
        return generation

    def request(method, path, body):
        nonlocal generation
        calls.append((method, path, body))
        if len(calls) == 1:
            generation = "b" * 64
        elif method == "POST":
            generation = "c" * 64
        return {"id": 71, "registered": "reg"}

    monkeypatch.setattr(inventory_identity, "dataset_id", identity)
    client = CompatibleClient("http://inventory.invalid", 2, request)
    client.inventory_backend_key = "extra.transport"
    port = inventory_provider(client)
    with pytest.raises(ValueError, match="generation changed"):
        port.get_spool(71)
    assert len(calls) == 1
    recovered = port.get_spool(71)
    assert inventory_identity.observation(recovered) == {
        "inventory_authority": "b" * 64, "spool_registered": "reg",
    }
    assert dict(recovered) == {"id": 71, "registered": "reg"}
    acknowledged = port.create_spool({"filament_id": 23})
    assert acknowledged == dict(recovered) and inventory_identity.observation(acknowledged) == {}
    assert calls == [("GET", "spool/71", None)] * 2 + [("POST", "spool", {"filament_id": 23})]


def test_bound_lookup_distinguishes_absence_from_unavailable():
    def missing(sid):
        raise InventoryError("missing", status=404)

    def down(sid):
        raise InventoryError("unavailable", status=503)

    assert inventory_port.unlisted_spool(missing, 1) is None
    with pytest.raises(InventoryError, match="unavailable"):
        inventory_port.unlisted_spool(down, 1)
    for row in (None, {}, {"id": True}, {"id": 2}):
        with pytest.raises(storage.InventoryChanged):
            inventory_port.unlisted_spool(lambda sid: row, 1)


def _catalogue_and_stock(port):
    assert inventory_provider(port) is port
    vendor = port.create_vendor({"name": "Workshop"})
    vid = vendor["id"]
    assert [v["id"] for v in port.list_vendors()] == [vid]
    assert queries.vendors(port)[0]["name"] == "Workshop"
    fid = port.create_filament({"vendor_id": vid, "weight": 100})["id"]
    assert port.update_filament(fid, {"name": "Blue"})["name"] == "Blue"
    assert port.get_filament(fid)["vendor"]["id"] == vid
    assert [f["name"] for f in port.list_filaments()] == ["Blue"]
    sid = port.create_spool({"filament_id": fid, "initial_weight": 100})["id"]
    port.update_filament(fid, {"name": "Ocean"})
    assert port.get_spool(sid)["filament"]["name"] == "Ocean"
    assert port.update_spool(sid, {"location": "Shelf"})["location"] == "Shelf"
    assert [s["id"] for s in port.list_spools()] == [sid]
    assert [s["id"] for s in queries.find(port, f"#{sid}", False)] == [sid]
    port.record_usage(sid, 10)
    assert port.get_spool(sid)["remaining_weight"] == 90
    port.record_usage(sid, -3)
    final = port.get_spool(sid)
    assert (final["remaining_weight"], final["used_weight"], final["location"]) == (93, 7, "Shelf")
    with pytest.raises(InventoryError) as error:
        port.get_spool(sid + 1)
    assert error.value.status == 404
    assert port.get_spool(sid)["remaining_weight"] == 93


def test_home_provider():
    with closing(sqlite3.connect(":memory:")) as db:
        import_inventory(db, vendors=[], filaments=[], spools=[])
        _catalogue_and_stock(NativeInventory(db))


def _compatibility_adapter():
    import test_inventory_provider as legacy  # Explicit public class import, independent of the factory.
    assert len(provider.__all__) == 3 and {"InventoryProvider", "inventory_provider"} <= set(provider.__all__)
    adapter, = set(provider.__all__) - {"InventoryProvider", "inventory_provider"}
    cls = getattr(provider, adapter)
    assert isinstance(cls, type) and cls.__name__ == adapter
    assert cls is getattr(inventory_port, adapter) is getattr(legacy, adapter)
    return cls


def test_demo_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(demo, "folder", lambda: tmp_path)
    monkeypatch.setattr(demo, "is_on", lambda: True)
    (tmp_path / "inventory.xml").write_text("<inventory/>", encoding="utf-8")
    client = CompatibleClient("http://inventory.invalid", 2, lambda *args: pytest.fail("external request"))
    _catalogue_and_stock(inventory_provider(client))


def test_external_provider_requires_every_operation():
    # The extension has no REST methods and does not inherit from the port.
    class Extension:
        def list_spools(self, *, archived=False):
            return [{"id": 9, "archived": True}] if archived else []

        def list_vendors(self):
            return [{"id": 4, "name": "Vendor"}]

        def unexpected(self, *args, **kwargs):
            pytest.fail("query attempted another operation")

        get_spool = list_filaments = get_filament = record_usage = unexpected
        create_spool = create_filament = create_vendor = unexpected
        update_spool = update_filament = unexpected

    external = Extension()
    assert inventory_provider(external) is external
    assert queries.find(external, "", False) == []
    assert queries.find(external, "#9", False) == [{"id": 9, "archived": True}]
    assert queries.vendors(external) == [{"id": 4, "name": "Vendor", "tare": None}]
    adapter = _compatibility_adapter()
    for name in {row[0] for row in CASES}:
        partial = type("Partial", (Extension,), {name: None})()
        assert isinstance(inventory_provider(partial), adapter)


def test_contributed_catalogue_readback(tmp_path, monkeypatch):
    # Use the isolated XML store behind a contributed request callback.
    from spoolwarden.demo import inventory

    monkeypatch.setattr(demo, "folder", lambda: tmp_path)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    (tmp_path / inventory.FILE).write_text("<inventory/>", encoding="utf-8")
    calls = []

    def request(method, path, body):
        calls.append((method, path))
        return InventoryClient._demo(method, path, body)

    client = CompatibleClient("http://inventory.invalid", 2, request)
    _catalogue_and_stock(inventory_provider(client))
    assert calls.count(("PATCH", "filament/1")) == 2
    assert calls.count(("PUT", "spool/1/use")) == 2


def test_preset_lookup_outage_keeps_last_good_and_recovers(monkeypatch):
    import test_builds as fixtures
    from spoolwarden import library
    from spoolwarden.bridge import registry
    from spoolwarden.bridge.registry import Printer
    from spoolwarden.profiles import builds, generate

    monkeypatch.setattr(library, "load", lambda: fixtures.TG.make_lib())
    registry.upsert(Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    fixtures.pair("a")
    client = fixtures.FakeSm(fixtures.SUNLU)
    fixtures.synced(client)
    port = inventory_provider(client)
    lookup = port.list_filaments
    generate_all = generate.build_all
    events = []
    offline = False

    def list_filaments():
        events.append("lookup")
        if offline:
            raise InventoryError("catalogue unavailable", status=503)
        return lookup()

    def record_generation(**kwargs):
        events.append("generate")
        return generate_all(**kwargs)

    monkeypatch.setattr(port, "list_filaments", list_filaments)
    monkeypatch.setattr(generate, "build_all", record_generation)
    now = fixtures.TG.NOW
    good = builds.run_build(port, now=now)
    assert good["ok"] and events == ["lookup", "generate"]
    builds.record_installed(good["stamp"], "a")
    previous = builds.current()
    assert previous["stamp"] == good["stamp"]
    root = fixtures.profiles_dir() / "builds"
    files = fixtures.tree_files(root / good["stamp"])
    assert files

    offline = True
    failed = builds.run_build(port, now=now + 60)
    assert events == ["lookup", "generate", "lookup"]
    assert failed["ok"] is False and failed["stamp"] is None
    assert failed["error"] == "InventoryError: catalogue unavailable"
    attempt = builds.state_view("a")["last_attempt"]
    assert attempt["ok"] is False and attempt["error"] == failed["error"]
    assert builds.current() == previous
    assert builds.state_view("a")["installed"]["stamp"] == good["stamp"]
    assert fixtures.tree_files(root / good["stamp"]) == files
    assert not list(root.glob("*.tmp"))

    offline = False
    recovered = builds.run_build(port, now=now + 120)
    assert events == ["lookup", "generate", "lookup", "lookup", "generate"]
    assert recovered["ok"] and recovered["stamp"] != good["stamp"]
    assert builds.current()["stamp"] == recovered["stamp"]
    attempt = builds.state_view("a")["last_attempt"]
    assert attempt["ok"] is True and not attempt["error"]
    assert builds.state_view("a")["installed"]["stamp"] == good["stamp"]
    assert not list(root.glob("*.tmp"))

    # An available but empty catalogue is real input and reaches generation.
    client.filaments = []
    empty = builds.run_build(port, now=now + 180)
    assert events[5:] == ["lookup", "generate"]
    assert empty["ok"] and builds.current()["stamp"] == empty["stamp"]
    assert builds.state_view("a")["installed"]["stamp"] == good["stamp"]
