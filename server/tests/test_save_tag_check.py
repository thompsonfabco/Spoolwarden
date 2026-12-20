"""A spool's tag is checked once more while the inventory is locked: that it is still on the reader, and that no unfinished
save has reserved it. What a slow reader costs the others is measured here too."""
import json
import socket
import threading
import time
from contextlib import closing

import pytest

pytest.importorskip("mcp")

from fakes import readers_fake  # noqa: E402
from fakes.claude_fake import FakeClaude  # noqa: E402
from fakes.hub_settings import native_at  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from spoolwarden import config, inventory, modules, pairing, station_flow, tags, tagsources  # noqa: E402
from spoolwarden.api import create_app  # noqa: E402
from spoolwarden.inventory import mutations, save_records  # noqa: E402
from spoolwarden.inventory_client import InventoryClient  # noqa: E402
from spoolwarden.inventory_port import inventory_provider  # noqa: E402
from spoolwarden.web import mcp_tools  # noqa: E402
from spoolwarden.web.errors import TapChanged  # noqa: E402

RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go
UID, UID2 = "A:B:C:D:E:F:1", "A:B:B:D:E:F:1"  # two tags
ITEM = {"vendor": "SUNLU", "name": "PETG Red", "material": "PETG", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
        "density": 1.24, "count": 1, "sealed": False}  # one opened spool, which can take a tag
CHANGES = {
    "changed": ({"status": "ok", "nfc_id": UID2, "read_at_unix": 1001, "age_seconds": 0}, "tap_changed",
                "Another tag is on the reader now. Nothing was saved."),
    "gone": ({"status": "none"}, "tap_changed", "No tag is on the reader. Nothing was saved."),
    "silent": (None, "tag_reader_silent", "The tag reader does not answer. Nothing was saved; your entry is kept."),
}  # what the reader says while a save waits for the lock, and what the person is told


@pytest.fixture
def hub(tmp_path, monkeypatch, fake_inventory):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_check_parents", lambda items: None)
    monkeypatch.setattr(tagsources, "_failed", {})
    monkeypatch.setattr(tagsources, "_hung", set())
    data = readers_fake.new_data()
    data["tag"] = {"status": "ok", "nfc_id": UID, "read_at_unix": 1000, "age_seconds": 3}
    sm = InventoryClient(fake_inventory)
    with readers_fake.Served(readers_fake.app(data)) as url:
        config.save({**native_at(fake_inventory), "placement": RULES, "tag_sources": [{"name": "printer", "url": url + "/last-tag"}],
                     "modules": {n: True for n in modules.MODES["server"]}})
        sm.ensure_fields()
        yield sm, data


def stock(sm):
    return json.dumps(sm.get("spool?allow_archived=true"), sort_keys=True)


def sealed(sm):
    return inventory.add_spools(sm, [{**ITEM, "sealed": True}], RULES, dry=False).spool_ids[0]


def reserve(monkeypatch, uid=UID, key="another save"):
    """An unfinished save that still has to link `uid`."""
    monkeypatch.setattr(save_records, "holder", lambda sm, asked: key if asked == uid else None)


def while_waiting(save, change):
    """`save` up to the inventory's lock, then `change`, then the rest of it: what it raised or returned."""
    done, at_lock = [], threading.Event()

    class Watched:
        """The lock, which tells when somebody waits for it."""

        def __enter__(self):
            at_lock.set()
            lock.acquire()

        def __exit__(self, *_exc):
            lock.release()

    def run():
        try:
            done.append(save())
        except Exception as e:  # noqa: BLE001 - the test looks at it
            done.append(e)
    lock = mutations._LOCK
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mutations, "_LOCK", Watched())
        thread = threading.Thread(target=run)
        with lock:
            thread.start()
            assert at_lock.wait(20)
            change()
        thread.join(30)
    assert not thread.is_alive()
    return done[0]


def deduct(sm, spool_id):
    """A print's deduction as the settlement sends it: under the inventory's lock."""
    with inventory._LOCK:
        return inventory_provider(sm).record_usage(spool_id, 10)


def add(tools):
    return lambda: tools.add_spools([dict(ITEM)], dry_run=False, link_tag=UID)


@pytest.mark.parametrize("way", ["add", "open"])
@pytest.mark.parametrize("found", list(CHANGES))
def test_a_tag_that_left_the_reader_while_the_save_waited_changes_nothing(hub, monkeypatch, found, way):
    sm, data = hub
    tools = mcp_tools.Tools(sm)
    sid = sealed(sm)
    before = stock(sm)
    reply, code, words = CHANGES[found]

    def change():
        if reply is None:
            monkeypatch.setattr(tagsources, "_get", lambda *_: (_ for _ in ()).throw(OSError("no route")))
        else:
            data["tag"] = reply
    refused = while_waiting(add(tools) if way == "add" else lambda: tools.open_spool(spool=sid, dry_run=False), change)
    assert isinstance(refused, TapChanged) and (refused.code, str(refused)) == (code, words)
    assert stock(sm) == before


@pytest.mark.parametrize("way", ["add", "open"])
def test_a_tag_that_is_still_there_is_linked(hub, way):
    sm, _ = hub
    tools = mcp_tools.Tools(sm)
    sid = sealed(sm)
    out = while_waiting(add(tools) if way == "add" else lambda: tools.open_spool(spool=sid, dry_run=False), lambda: None)
    assert tags.stored(sm.get(f"spool/{sid if way == 'open' else out['spool_ids'][0]}")) == tags.normalize_uid(UID)


@pytest.mark.parametrize("against", [*CHANGES, "reserved", "on another spool"])
def test_a_preview_is_shown_whatever_stands_against_the_tag(hub, monkeypatch, against):
    sm, data = hub
    if against == "reserved":
        reserve(monkeypatch, tags.normalize_uid(UID))
        words = "Another save is using this tag"
    elif against == "on another spool":
        inventory.link_tag(sm, sealed(sm), UID, force=False, dry=False)
        words = "is already linked to"
    else:
        reply, _, words = CHANGES[against]
        data["tag"] = reply
        if reply is None:
            monkeypatch.setattr(tagsources, "_get", lambda *_: (_ for _ in ()).throw(OSError("no route")))
    before, held, ask = stock(sm), [], tagsources.still_there

    def asked(cfg, uid):
        free = []
        other = threading.Thread(target=lambda: free.append(mutations._LOCK.acquire(blocking=False)) or (free[0] and mutations._LOCK.release()))
        other.start()
        other.join()
        held.append(not free[0])
        return ask(cfg, uid)
    monkeypatch.setattr(tagsources, "still_there", asked)
    shown = mcp_tools.Tools(sm).add_spools([dict(ITEM)], dry_run=True, link_tag=UID)
    assert shown["dry"] and shown["items"] and words in shown["tag_text"] and "would link" not in shown["output"]
    assert stock(sm) == before and not any(held)
    assert "tag_text" not in mcp_tools.Tools(sm).add_spools([dict(ITEM)], dry_run=True)


def _reserved(reply):
    assert reply.status_code == 409, reply.text
    return reply.json()


@pytest.mark.parametrize("way", ["web add", "web open", "hub link", "station link", "station add", "link", "add"])
def test_a_tag_reserved_while_the_save_waited_is_refused(hub, monkeypatch, way):
    sm, _ = hub
    tools, sid = mcp_tools.Tools(sm), sealed(sm)
    other = sealed(sm)
    web = TestClient(create_app(sm=sm, claude=FakeClaude({"questions": [], "items": []})))
    head = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue().code)}"}
    ways = {
        "web add": add(tools),
        "web open": lambda: tools.open_spool(spool=sid, dry_run=False),
        "hub link": lambda: web.post(f"/api/spools/{sid}/link", headers=head, json={"tag": UID, "dry_run": False}),
        "station link": lambda: station_flow.save(sm, RULES, {"uid": UID, "spool_id": sid, "gross_g": 1100}),
        "station add": lambda: station_flow.save(sm, RULES, {"uid": UID, "item": dict(ITEM), "gross_g": 1100}),
        "link": lambda: inventory.link_tag(sm, sid, UID, force=True, dry=False),
        "add": lambda: inventory.add_and_link(sm, [dict(ITEM)], RULES, False, UID),
    }
    before = stock(sm)
    out = while_waiting(ways[way], lambda: reserve(monkeypatch, tags.normalize_uid(UID)))
    if way == "hub link":
        assert _reserved(out)["reason"] == "tag_save_pending"
    elif way.startswith("station"):
        assert isinstance(out, station_flow.FlowError) and (out.status, out.code) == (409, "tag_save_pending")
    else:
        assert isinstance(out, inventory.TagReserved)
    assert stock(sm) == before
    assert inventory.link_tag(sm, other, UID2, force=False, dry=False).patch is not None        # another tag is free


def test_the_save_that_reserved_a_tag_links_it(hub, monkeypatch):
    sm, _ = hub
    sid = sealed(sm)
    reserve(monkeypatch, tags.normalize_uid(UID), key="mine")
    assert mutations.link_tag(sm, sid, UID, force=False, dry=True).dry      # a preview refuses nothing for it
    with pytest.raises(inventory.TagReserved):
        mutations.link_tag(sm, sid, UID, force=False, dry=False)
    mutations.link_tag(sm, sid, UID, force=False, dry=False, _save="mine")
    assert tags.stored(sm.get(f"spool/{sid}")) == tags.normalize_uid(UID)


# ---------------------------------------------------------------- what a slow reader costs

class Reader:
    """A reader that takes the connection and then says nothing (`silent`), or one byte every half second (`dripping`)."""

    def __init__(self, kind):
        self.kind, self.stop = kind, threading.Event()  # how it answers, and the end of the test
        self.listener = socket.create_server(("127.0.0.1", 0))  # its port
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}/last-tag"  # what the Hub asks
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while not self.stop.is_set():
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.answer, args=(peer,), daemon=True).start()

    def answer(self, peer):
        with closing(peer):
            try:
                if self.kind == "dripping":
                    peer.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
                while not self.stop.wait(0.5):
                    if self.kind == "dripping":
                        peer.sendall(b" ")
            except OSError:
                pass


@pytest.fixture
def readers():
    made = []

    def make(kind):
        made.append(Reader(kind))
        return made[-1].url
    yield make
    for reader in made:
        reader.stop.set()
        reader.listener.close()


@pytest.mark.parametrize("kind", ["silent", "dripping"])
def test_readers_that_do_not_answer_hold_the_lock_for_one_short_wait_in_all(hub, readers, kind, record_property):
    sm, _ = hub
    config.save({**config.load_raw(), "tag_sources": [{"name": f"r{n}", "url": readers(kind)} for n in range(4)]})
    used = sealed(sm)
    before, took = stock(sm), {}

    def timed(name, action):
        started = time.monotonic()
        try:
            action()
        except TapChanged as e:
            assert e.code == "tag_reader_silent"
        took[name] = time.monotonic() - started
    tools = mcp_tools.Tools(sm)
    save = threading.Thread(target=timed, args=("save", add(tools)))
    save.start()
    time.sleep(0.5)                                  # the save holds the lock now
    if free := mutations._LOCK.acquire(blocking=False):
        mutations._LOCK.release()
    assert not free
    others = [threading.Thread(target=timed, args=(name, action)) for name, action in (
        ("print", lambda: deduct(sm, used)),
        ("other save", lambda: inventory.add_spools(sm, [{**ITEM, "name": "PETG Blue"}], RULES, dry=False)))]
    for thread in others:
        thread.start()
    for thread in (save, *others):
        thread.join(40)
    for name, seconds in took.items():
        record_property(name, round(seconds, 2))
    print("LOCK", kind, {name: round(seconds, 2) for name, seconds in took.items()})
    assert len(took) == 3 and max(took.values()) < 5.5, took
    assert len(json.loads(stock(sm))) == len(json.loads(before)) + 1
    timed("again", add(tools))                       # the readers rest now: nobody waits for them
    assert took["again"] < 1
