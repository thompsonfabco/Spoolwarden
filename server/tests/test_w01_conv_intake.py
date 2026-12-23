"""F78: a Hub with finished intake saves is converted by the real `datastore migrate` steps, and a save that is sent
again afterwards gets its first answer and books nothing."""
from __future__ import annotations

import sqlite3

import pytest
from starlette.testclient import TestClient
from test_save_clients import Door
from test_w01_t06_3 import Units, posix_only

from fakes.local_inventory import Local
from spoolwarden import config, datastore_mode as dm, hostlayout, inventory, modules, native_inventory_service as nis, pairing
from spoolwarden.api import create_app
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store import activation, conversion_freeze as freezer, conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_import as ci, conversion_preflight as preflight
from spoolwarden.enterprise.store.inventory_repo.provider import PostgresStoreProvider
from spoolwarden.import_adapters import core
from spoolwarden.inventory import mutations, save_records, save_replay, save_request
from spoolwarden.inventory_client import InventoryClient, InventoryError

FILLED = ("split_enterprise", "home_turned_enterprise")   # the two filled source Hubs
ITEM = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
        "density": 1.27, "count": 1, "sealed": False}  # one opened spool
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2, "overflow": "Overflow",
         "sealed_location": "Sealed stock"}  # where spools go
# name -> (sender, save id, tag, items, history): the reader and the page, with and without a tag, and two spools at once
SAVES = {
    "reader, tag": ("station:one", "11111111-1111-4111-8111-111111111111", "04:aa:bb:01", [ITEM],
                    {"source": "station", "weight": 900}),
    "reader, no tag": ("station:one", "22222222-2222-4222-8222-222222222222", None, [ITEM],
                       {"source": "station", "weight": 900}),
    "reader, sealed with a tag it does not link": (
        "station:one", "66666666-6666-4666-8666-666666666666", "04:aa:bb:06", [{**ITEM, "sealed": True}],
        {"source": "station", "weight": 900}),
    "page, tag": ("page", "33333333-3333-4333-8333-333333333333", "04:aa:bb:03", [ITEM], {"source": "web"}),
    "page, no tag": ("page", "44444444-4444-4444-8444-444444444444", None, [ITEM], {"source": "web"}),
    "page, two spools": ("page", "55555555-5555-4555-8555-555555555555", None, [{**ITEM, "count": 2, "sealed": True}],
                         {"source": "web"}),
}


def _save(sm, name: str):
    scope, save_id, uid, items, history = SAVES[name]
    return save_request.save(sm, [dict(it) for it in items], RULES, uid, save=(scope, save_id), history=dict(history))


@pytest.fixture(params=FILLED)
def convertible(request, tmp_path, monkeypatch):
    """A filled Hub, its inventory client and what `migrate` needs to run on it."""
    own = pytest.MonkeyPatch()      # the record's patches, undone before the harness's own check
    hub = request.getfixturevalue(request.param)
    record = tmp_path / "authority" / dm.RECORD_NAME
    own.setattr(dm, "record_path", lambda: record)
    paths = config.paths()
    own.setattr(dm, "seal_roots", lambda: (paths.etc, paths.state))
    dm.forget_cache()
    dm.ensure_folder()
    with dm.record_lock():
        dm.write_record(dm.transition(None, dm.LEGACY_SPLIT))
    live = core.Source(paths.etc, paths.state, paths.web, hub.inventory, paths.backups)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: live))
    cluster = request.getfixturevalue("pg_cluster")
    import psycopg

    with psycopg.connect(cluster.conninfo(dbname=request.getfixturevalue("pg_db"), user="postgres"),
                         autocommit=True) as admin:     # what bootstrap.sql grants on a real Hub
        admin.execute("GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO sw_owner")
    refusals = preflight._data_refusals     # the verified backup is not this test's subject
    monkeypatch.setattr(preflight, "_data_refusals", lambda facts, now: (
        r for r in refusals(facts, now) if not r.code.startswith("backup")))
    sm = InventoryClient(hub.url)
    sm.inventory_backend_key = "native"
    secrets_store.encrypt_secret("made", "up")     # a Hub with Enterprise has its master key before the move
    units = Units(hostlayout.HUB_UNIT)
    move = {"run": units.run, "is_active": units.active, "proc_root": tmp_path / "none"}
    yield hub, live, sm, move, tmp_path
    own.undo()
    dm.forget_cache()


@pytest.fixture
def filled(convertible):
    """The Hub to convert with one finished save of each kind."""
    hub, live, sm, move, tmp_path = convertible
    return hub, live, {name: _save(sm, name) for name in SAVES}, move, tmp_path


def _start(live, move, tmp_path, accept=lambda report: True, confirm=lambda lines: True):
    return recovery.start(live, accept=accept, confirm=confirm, activate=activation.activate,
                          work=tmp_path / "work", siem_targets=(), dump=lambda path, *, holder: path.write_bytes(b"d"),
                          **move)


def _after(hub, first):
    """Each save sent again to the inventory service on PostgreSQL."""
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    provider = PostgresStoreProvider()
    try:
        with TestClient(nis.create_app(hub.inventory / "inventory.db", provider=provider),
                        base_url="http://localhost") as service:
            sm = Local(service)
            sm.base_url = hub.url.rstrip("/")           # the Hub's own address: the same inventory authority
            before = sorted(s["id"] for s in sm.get("spool?allow_archived=true"))
            again = {name: _save(sm, name) for name in SAVES}
            scope, save_id = SAVES["reader, tag"][:2]       # the service looks only among this installation's saves
            found = sm.get(f"spool/intent?producer=import&save_id={save_records.key_of(scope, save_id)}")["intent"]
            assert found is not None and found["link_state"] == "linked"
            scope, save_id, _uid, items, history = SAVES["page, no tag"]
            with pytest.raises(save_replay.SaveConflict):      # the same id for other values is still refused
                save_request.save(sm, [{**items[0], "name": "other"}], RULES, None, save=(scope, save_id),
                                  history=dict(history))
            assert sorted(s["id"] for s in sm.get("spool?allow_archived=true")) == before, "a repeat booked a spool"
    finally:
        provider.close()
    for name, answer in again.items():
        assert answer.spool_ids == first[name].spool_ids, name
        assert bool(answer.tag_refused) == bool(first[name].tag_refused), name


@posix_only
def test_a_hub_with_finished_saves_converts_and_answers_a_repeat_as_before(filled):
    hub, live, first, move, tmp_path = filled
    assert sum(len(r.spool_ids) for r in first.values()) == 7
    _start(live, move, tmp_path)
    _after(hub, first)


@posix_only
def test_stopped_in_the_import_and_resumed(filled, monkeypatch):
    hub, live, first, move, tmp_path = filled
    real, stopped = ci._advance, []

    def stop(*args, **kwargs):
        if not stopped:
            stopped.append(True)
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(ci, "_advance", stop)
    with pytest.raises(KeyboardInterrupt):
        _start(live, move, tmp_path)
    assert stopped and dm.read_mode().mode == dm.MIGRATING
    recovery.resume(live, confirm=lambda lines: True, activate=activation.activate,
                    dump=lambda path, *, holder: path.write_bytes(b"d"), **move)
    _after(hub, first)


# ---- the same through the routes of the reader ("station"), a phone and the Hub's page


def _doors(sm, heads=None) -> dict:
    """One client of each kind at a Hub app over `sm`; `heads`: the pairings to reuse."""
    web = TestClient(create_app(sm=sm), base_url="https://127.0.0.1", client=("127.0.0.1", 50000))
    doors = {}
    for kind in ("station", "phone", "page"):
        door = Door.__new__(Door)
        door.kind, door.hub, door.rig = kind, web, None
        door.head = heads[kind] if heads else {"Origin": "https://127.0.0.1"} if kind == "page" else door.paired()
        door.path = {"phone": "/api/intake/add", "page": "/intake/api/add", "station": "/api/station/save"}[kind]
        doors[kind] = door
    return doors


@pytest.fixture
def routes(convertible, monkeypatch):
    hub, live, sm, move, tmp_path = convertible
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_check_parents", lambda items: None)
    pairing.make_cert("fkhost", [], config.paths().etc)
    config.save({**config.load(), "web": {"lan": ["127.0.0.0/8"]},
                 "modules": {n: True for n in modules.MODES["server"]}})
    return hub, live, sm, move, tmp_path


def _told(reply) -> tuple:
    """What the client learns from an answer."""
    data = reply.json()
    return (reply.status_code, "tag_refused" in data,
            {k: data[k] for k in ("error", "code", "save_state", "spool_id", "spool_ids", "tag_text") if k in data})


def _refuse_link(*args, **kwargs):
    raise inventory.TagConflict(None, "the tag is taken")


def _no_tag_link(monkeypatch):
    monkeypatch.setattr(inventory, "link_tag", _refuse_link)
    monkeypatch.setattr(mutations, "link_tag", _refuse_link)


def _fail_spool(monkeypatch, number: int, status: int | None = None):
    """The request for spool `number` of a save gets no answer, or a refusal with `status`."""
    ask = save_replay.Stock._ask

    def failing(self, asked, body):
        if asked >= number:
            self.asked = self.unsure = status is None
            raise InventoryError("no", status=status, body={})
        return ask(self, asked, body)

    monkeypatch.setattr(save_replay.Stock, "_ask", failing)


# case -> the senders that can meet it
CASES = {
    "tag linked": ("station", "phone"), "no tag": ("phone", "page"), "tag refused": ("station", "phone"),
    "two spools": ("phone", "page"), "partly": ("phone", "page"), "given up, nothing made": ("station", "phone", "page"),
    "given up, one of two": ("phone", "page"), "inventory replaced": ("station", "phone", "page"),
    "spool gone": ("station", "phone", "page"), "record removed": ("station", "phone", "page"),
    "record removed, spool gone": ("station", "phone", "page"),
    "damaged record removed by hand": ("station", "phone", "page")}
TWO = ("two spools", "partly", "given up, one of two")  # the cases with two spools in one save
NEW_SAVE_REQUESTS = 23  # what a new reader save asks the inventory service through its route: 22 before F78, 1 for the marks


def _saved_before(hub, door, case: str, number: int, monkeypatch) -> dict:
    """The body of a save that ended as `case` says before the move."""
    uid = f"04C0FFEE{number:04X}"
    body = door.keyed(uid=uid)
    sent = body["save_replay_v1"]
    if door.kind == "phone" and case in ("no tag", *TWO):
        del sent["tag"]
    if case in TWO:
        sent["items"][0].update(count=2, sealed=True)
    before = set(save_records.keys())
    with monkeypatch.context() as broken:
        if case == "tag refused":
            _no_tag_link(broken)
        elif case == "given up, nothing made":
            _fail_spool(broken, 0)
        elif case in ("partly", "given up, one of two"):
            _fail_spool(broken, 1, 422 if case == "partly" else None)
        door.post(body)
    key, = set(save_records.keys()) - before
    if case.startswith("given up"):
        assert save_replay.give_up(key[:save_records.SHOWN])
    record = save_records.load(key)
    assert record["phase"] == save_records.CLOSED, (case, record["why"])
    if "spool gone" in case:
        with sqlite3.connect(hub.inventory / "inventory.db") as db:
            db.execute("DELETE FROM spool WHERE id = ?", (record["rows"][0]["id"],))
        db.close()
    if case.startswith("record removed"):
        save_records._note_finished([key])
        save_records.remove(key)
    elif case == "damaged record removed by hand":      # what the check before the move asks for
        save_records.set_aside(key)
        for aside in save_records.folder().glob(f"{key}.xml.unreadable*"):
            aside.unlink()
    elif case == "inventory replaced":
        save_records.store({**record, "authority": "another"})
    return body


def _on_postgres(hub, run):
    """`run` with a client of the inventory service on PostgreSQL."""
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    provider = PostgresStoreProvider()
    try:
        with TestClient(nis.create_app(hub.inventory / "inventory.db", provider=provider),
                        base_url="http://localhost") as service:
            sm = Local(service)
            sm.base_url = hub.url.rstrip("/")
            run(sm)
    finally:
        provider.close()


def _spools(sm) -> list:
    return sorted(s["id"] for s in sm.get("spool?allow_archived=true"))


@posix_only
def test_every_sender_gets_the_same_answer_after_the_move(routes, monkeypatch):
    hub, live, sm, move, tmp_path = routes
    doors = _doors(sm)
    sent, before = {}, {}
    cases = [(case, kind) for case, kinds in CASES.items() for kind in kinds]
    for number, (case, kind) in enumerate(cases):
        sent[case, kind] = _saved_before(hub, doors[kind], case, number, monkeypatch)
        before[case, kind] = _told(doors[kind].post(sent[case, kind]))
    for case, kind in cases:        # what the cases stand for
        status, refused, told = before[case, kind]
        expected = {"given up, nothing made": "save_given_up", "given up, one of two": "save_given_up",
                    "inventory replaced": "save_replaced", "spool gone": "save_lost", "partly": "save_partly",
                    "record removed, spool gone": "save_lost"}.get(case)
        assert (told.get("code") or told.get("error")) == expected or expected is None and (
            status == 200 or case == "tag refused" and kind == "station"), (case, kind, status, told)
        assert case != "tag refused" or "linked" in str(told) or refused, (kind, told)
    shown, asked = [], []
    _start(live, move, tmp_path, accept=lambda report: shown.extend(report.listed) or True,
           confirm=lambda lines: asked.extend(lines) or True)
    assert not asked, "asked a second time, with the Hub stopped"
    assert not [line for line in shown if line.startswith("I30 ")], shown     # every finished save is carried over

    def repeat(after_sm):
        again = _doors(after_sm, {kind: door.head for kind, door in doors.items()})
        spools = _spools(after_sm)
        wrong = {(case, kind): (before[case, kind], got) for case, kind in cases
                 if (got := _told(again[kind].post(sent[case, kind]))) != before[case, kind]}
        assert not wrong
        assert _spools(after_sm) == spools, "a repeat booked a spool"

    _on_postgres(hub, repeat)


@posix_only
def test_a_new_reader_save_after_the_move_asks_nothing_twice(routes):
    hub, live, sm, move, tmp_path = routes
    heads = {kind: door.head for kind, door in _doors(sm).items()}
    _start(live, move, tmp_path)

    def run(after_sm):
        door = _doors(after_sm, heads)["station"]
        body = door.keyed(uid="04C0FFEE9001")
        requests = []
        after_sm.before = lambda method, path, sent: requests.append(path)
        assert door.post(body).status_code == 200
        assert len(requests) == NEW_SAVE_REQUESTS, requests

    _on_postgres(hub, run)


@posix_only
def test_two_sends_at_once_both_say_that_the_tag_is_not_linked(routes, monkeypatch):
    hub, live, sm, move, tmp_path = routes
    doors = _doors(sm)
    heads = {kind: door.head for kind, door in doors.items()}
    body = doors["station"].keyed(uid="04C0FFEE9002")
    _start(live, move, tmp_path)

    def run(after_sm):
        door = _doors(after_sm, heads)["station"]
        _no_tag_link(monkeypatch)
        spools, other = _spools(after_sm), []

        def between(method, path, sent):    # between the look for the intent and the look for the marks
            if path.startswith("spool/intent") and "producer=import" in path:
                after_sm.after = lambda *a: None
                other.append(_told(door.post(body)))

        after_sm.after = between
        first = _told(door.post(body))
        assert [first] == other and first[2].get("error") == "tag_not_linked", (first, other)
        assert len(_spools(after_sm)) == len(spools) + 1

    _on_postgres(hub, run)


def test_a_save_that_is_left_out_is_asked_about_in_the_first_question():
    left = core.Refused("I30", "finished.txt", "unreadable")
    stopping = core.Refused("I30", "aa.xml", "not finished", stops=True)    # the check of unfinished saves names it
    adapter = core.Adapter(("I30",), 1, ("inventory.save_intent",), lambda source: iter([left, stopping]))
    assert preflight.read_sources(None, [adapter])[1:] == ((), ("I30 finished.txt: unreadable",))


def test_many_saves_left_out_for_one_reason_are_one_line():
    many = [f"I30 {n}.xml.unreadable: set aside" for n in range(5)]
    assert cmd_datastore._left_out(["I05 a: b", *many, "I30 finished.txt: unreadable"]) == [
        "I05 a: b", "I30 5 save records, such as 0.xml.unreadable, 1.xml.unreadable, 2.xml.unreadable: set aside",
        "I30 finished.txt: unreadable"]
    assert cmd_datastore._left_out(many[:2]) == many[:2]
