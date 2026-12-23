"""F87: in ENTERPRISE_PG the phone page's and the app's Add with an id is finished exactly once, as in file mode. The
records of saves are rows of `intake.save_record`; the inventory is the real service over PostgreSQL."""
from __future__ import annotations

import itertools
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from starlette.testclient import TestClient

from fakes.local_inventory import Local
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import event_sink, intake_history, moved_store, native_inventory_service as nis, save_identity, tags
from spoolwarden.inventory import ItemsInvalid, TagConflict, TagReserved, save_records, save_replay, save_request
from spoolwarden.inventory_client import InventoryError
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t04_8b_3 import ITEM, RULES, SAVE_ID, client  # noqa: F401  (fixture)

REAL_RECORD_SAVE = intake_history.record_save  # the history writer, which the `client` fixture replaces
SCOPE = "device:p1"  # a paired phone
UID = "4:aa:bb:cc:dd"  # the tag of the tagged Add
PLAIN = {k: v for k, v in ITEM.items() if k != "gross"}  # the product, without a weighing
THREE = [{**PLAIN, "count": 2}, {**PLAIN, "name": "PETG Red", "material": "PETG", "count": 1}]  # an Add of three spools
ONE = [dict(ITEM)]  # an Add of one opened spool, which can take a tag
HISTORY = {"source": "phone", "device": "a phone"}  # who the history names


class Killed(BaseException):
    """The Hub ends here: no handler of `Exception` sees it."""


@pytest.fixture
def hub(client, monkeypatch):  # noqa: F811
    """The client, with the intake history written as the Hub writes it and nothing kept in memory."""
    monkeypatch.setattr(intake_history, "record_save", REAL_RECORD_SAVE)
    monkeypatch.setattr(save_replay, "_record_lines", lambda items: None)
    save_records._kept.clear()
    yield client
    save_records._kept.clear()


def _add(sm, items=None, *, save_id=SAVE_ID, scope=SCOPE, uid=None):
    return save_request.save(sm, [dict(it) for it in items or THREE], RULES, uid, save=(scope, save_id), history=HISTORY)


def _spools(sm) -> int:
    return len(sm.get("spool"))


def _rows(where: str = "TRUE") -> int:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT count(*) FROM intake.save_record WHERE " + where)
        return tx.cur.fetchone()[0]


def _histories() -> int:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT count(*) FROM intake.history_record")
        return tx.cur.fetchone()[0]


def _lose(sm, hook: str, method: str, path: str, *, skip: int = 0, error=None):
    """Lose the (skip+1)th such request (`before`) or its reply (`after`)."""
    left = itertools.count(skip, -1)

    def cut(sent, to, body):
        if sent == method and to.startswith(path) and next(left) == 0:
            setattr(sm, hook, lambda *a: None)
            raise error or InventoryError("lost", unsure=True)
    setattr(sm, hook, cut)


@pytest.mark.parametrize("scope", ["device:p1", "page", "user:u1"])
def test_phone_app_and_page_are_offered_an_id_and_a_repeat_adds_nothing(hub, scope):
    assert save_request.offer(hub, scope) == {"save_replay_v1": True, "save_sender": save_identity.sender_mark(scope)}
    first, again = _add(hub, scope=scope), _add(hub, scope=scope)      # the answer of the first one was lost
    assert first.spool_ids == again.spool_ids and not again.finishing
    assert _spools(hub) == 3 and _histories() == 1 and _rows() == 1


@pytest.mark.parametrize("items,uid", [(THREE, UID), (ONE, UID)], ids=["three with a tag", "one with its tag"])
def test_a_hub_killed_at_any_step_makes_the_spools_once(hub, monkeypatch, items, uid):
    count = sum(it["count"] for it in items)
    steps, cut = [], [0]

    def tick(name):
        steps.append(name)
        if len(steps) == cut[0]:
            raise Killed(name)

    def around(module, attribute, label):
        real = getattr(module, attribute)

        def wrapped(*args, **kw):
            name = label(*args, **kw)
            if name is None:
                return real(*args, **kw)
            tick("before " + name)
            result = real(*args, **kw)
            tick("after " + name)
            return result
        monkeypatch.setattr(module, attribute, wrapped)

    around(save_records, "_in_db", lambda name, *a, write=False: f"record {name}" if write else None)
    around(intake_history, "record_save", lambda *a, **k: "history")
    around(event_sink, "emit_once", lambda *a, **k: "event")
    hub.before = lambda method, path, body: method != "GET" and tick(f"{method} {path}")
    hub.after = lambda method, path, body: method != "GET" and tick(f"answered {method} {path}")
    hooks = hub.before, hub.after

    for n in itertools.count(1):
        save_id = f"00000000-0000-4000-8000-{n:012d}"
        tag = f"4:aa:bb:{n:02x}"
        before, histories = _spools(hub), _histories()
        steps.clear()
        cut[0], (hub.before, hub.after) = n, hooks
        try:
            _add(hub, items, save_id=save_id, uid=tag)
            break                                       # this Add has fewer steps
        except Killed:
            name = steps[-1]
        cut[0] = 0
        save_records._kept.clear()                      # the memory died with the process
        assert save_replay.recover(hub) is False, name  # the Hub starts again; nobody asks
        assert _spools(hub) - before in (0, count), name
        done = _add(hub, items, save_id=save_id, uid=tag)
        assert _add(hub, items, save_id=save_id, uid=tag).spool_ids == done.spool_ids, name
        assert _spools(hub) - before == count and _histories() - histories == 1, name
        assert save_records.holder(hub, tags.normalize_uid(tag)) is None, name
    assert n > 8, steps                                 # the sweep stopped at records, requests, history and events


def test_two_sends_at_once_make_the_spools_once(hub):
    start = threading.Barrier(2)

    def send(_):
        start.wait(10)
        return _add(hub).spool_ids

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(send, range(2))
    assert first == second and _spools(hub) == 3


def test_other_content_under_the_same_id_is_refused(hub):
    _add(hub)
    with pytest.raises(save_replay.SaveConflict) as refused:
        _add(hub, ONE)
    assert save_request.state_after(refused.value) == save_request.OVER and _spools(hub) == 3


def test_the_id_of_another_sender(hub):
    _add(hub)
    body = {"save_id": SAVE_ID, "save_sender": save_identity.sender_mark(SCOPE)}
    with pytest.raises(save_request.SaveOtherSender):
        save_request.asked(body, "device:p2")
    assert _spools(hub) == 3
    assert len(_add(hub, scope="device:p2").spool_ids) == 3 and _spools(hub) == 6   # its own id, as with the files


def test_a_refused_add_corrected_and_sent_again(hub):
    with pytest.raises(ItemsInvalid) as refused:
        _add(hub, [{**ITEM, "material": ""}])
    assert save_request.state_after(refused.value) == save_request.NONE and _spools(hub) == 0 and _rows() == 0
    assert len(_add(hub).spool_ids) == 3 and _spools(hub) == 3


def test_a_tag_taken_before_the_add_and_while_it_waits(hub):
    other = _add(hub, ONE, save_id="11111111-1111-4111-8111-111111111111", uid=UID).spool_ids[0]
    with pytest.raises(TagConflict):
        _add(hub, ONE, uid=UID)
    assert _spools(hub) == 1 and _rows() == 1

    free = "4:01:02:03:04"
    _lose(hub, "before", "PATCH", "spool/")
    with pytest.raises(save_replay.SavePending) as waiting:
        _add(hub, ONE, uid=free)
    with pytest.raises(TagReserved):                    # the Add's record reserves the tag, against a station too
        _add(hub, ONE, scope="station:one", save_id="22222222-2222-4222-8222-222222222222", uid=free)
    hub.patch(f"spool/{other}", {"extra": {"nfc_id": '"4:01:02:03:04"'}})   # taken past the Hub
    done = _add(hub, ONE, uid=free)
    assert done.spool_ids == waiting.value.spool_ids and done.tag_refused and _spools(hub) == 2
    assert _rows("reserved") == 0


def test_a_database_away_in_the_middle_and_back(hub, monkeypatch):
    def gone(*a, **k):
        raise moved_store.Unreachable("the database does not answer")

    with monkeypatch.context() as away:
        away.setattr(save_records, "_in_db", gone)
        with pytest.raises(save_replay.SaveUnavailable) as refused:
            _add(hub)
        assert save_request.state_after(refused.value) == save_request.OPEN
        with pytest.raises(InventoryError) as tag:
            save_records.holder(hub, UID)
        assert tag.value.status == 503
        assert save_replay.recover(hub) is True
    assert _spools(hub) == 0

    with monkeypatch.context() as away:                 # it goes after the first spool
        def cut(method, path, body):
            if method == "POST" and path.startswith("spool/save"):
                away.setattr(save_records, "_in_db", gone)
                hub.before = lambda *a: (_ for _ in ()).throw(InventoryError("the database does not answer", status=503))
        hub.after = cut
        with pytest.raises(save_replay.SavePending):
            _add(hub)
    hub.before = hub.after = lambda *a: None
    assert _spools(hub) == 1
    done = _add(hub)
    assert len(done.spool_ids) == 3 and _spools(hub) == 3 and _histories() == 1


def test_a_restarted_inventory_service(hub, pg, tmp_path):  # noqa: F811
    _lose(hub, "before", "POST", "spool/save", skip=1, error=InventoryError("connection refused"))
    with pytest.raises(save_replay.SavePending):
        _add(hub)
    assert _spools(hub) == 1
    with TestClient(nis.create_app(tmp_path / "inventory.db", provider=pg), base_url="http://localhost") as service:
        again = Local(service)
        assert len(_add(again).spool_ids) == 3 and _spools(again) == 3


def test_the_keeper_finishes_the_add_of_a_removed_user(hub):
    _lose(hub, "before", "POST", "spool/save", skip=1, error=InventoryError("connection refused"))
    with pytest.raises(save_replay.SavePending):
        _add(hub, scope="user:gone")
    assert save_replay.recover(hub) is False            # no request of that user ever comes again
    assert _spools(hub) == 3 and _histories() == 1


def test_an_app_without_an_id_adds_on_every_send(hub):
    for _ in range(2):
        save_request.save(hub, [dict(ITEM)], RULES, None, save=None, history=HISTORY)
    assert _spools(hub) == 2 and _rows("reserved") == 0


def test_old_records_go_and_their_ids_are_still_known(hub, pg_cluster, pg_db):
    ids = _add(hub).spool_ids
    save_records.tidy(time.time() + save_records.KEEP_S + 60)
    assert _rows("finished AND record IS NULL") == 1 and save_records.keys() == []
    assert _add(hub).spool_ids == ids and _spools(hub) == 3
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres"), autocommit=True) as database:
        database.execute("DELETE FROM inventory.spool")     # as a copy of the database from before the save has it
    with pytest.raises(save_replay.SaveLost):
        _add(hub)
    assert _spools(hub) == 0


def test_a_damaged_record_is_set_aside_and_the_marks_answer(hub):
    ids = _add(hub).spool_ids
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE intake.save_record SET record = 'broken'::bytea")
    assert _add(hub).spool_ids == ids and _spools(hub) == 3
    assert _rows("aside IS NOT NULL AND record IS NULL") == 1
    assert len(save_records.problems()[0]) == 1
