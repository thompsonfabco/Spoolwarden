"""F87, after the review: the separate web page's Add in ENTERPRISE_PG, and what a database error leaves of a save.

The Hub, the web page service, the inventory service and PostgreSQL are the product's. Faults are put into the records'
table functions, below `save_records`, so that its own handling of them runs."""
from __future__ import annotations

import itertools
import json
import os
from uuid import uuid4

import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import enterprise_seal
import test_w01_t06_5b as filled_hub
from fakes import readers_fake
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from spoolwarden import (api, config, event_sink, helper as setup_helper, moved_store, pairing, save_identity, status,
                         web_access)
from spoolwarden.enterprise import policy, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store.errors import (CommitUnknown, PermissionDenied, StoreError, TransactionConflict,
                                                 Unreachable)
from spoolwarden.enterprise.store.repos import save_records as table
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look, mutations, save_records, save_replay, save_request
from spoolwarden.web import mcp_tools, slots
from spoolwarden.web.app import as_phone
from spoolwarden.web.intake import IntakeApp
from test_w01_save_records_pg import ITEM, SCOPE, THREE, _add, _rows, _spools, hub  # noqa: F401  (hub is a fixture)
from test_w01_t03_4 import pg  # noqa: F401  (fixture)
from test_w01_t04_8b_3 import SAVE_ID, client  # noqa: F401  (fixture)
from test_w01_t07_3 import _convert, _export, connection  # noqa: F401  (fixture)

PUBLIC = "https://filament.example.test"  # the separate page's own address
ONE_SPOOL = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
             "density": 1.27, "count": 1, "sealed": False}  # what the page adds
PASSWORD = "correct-horse-battery-1"  # every test user's password


def _unit_api(url, token_file):
    """The web unit's own way to the Hub."""
    return slots.KitApi(url, token_file=token_file, device=slots.DEVICE_NAME, role=web_access.WEB_ROLE)


class Page:
    """The separate web page service in front of a served Hub."""

    def __init__(self, sm, url, root):
        kit = _unit_api(url, root / "kit_token")
        tools = mcp_tools.Tools(sm, kit_api=kit, kit_writes=True, hub_saves=True)
        routes = IntakeApp(tools, public_url=PUBLIC, lan_cidrs=["127.0.0.0/8"], kit_api=kit).routes()
        for route in routes:
            if route.path.startswith("/intake/api/") and "POST" in route.methods:       # as web.app.build_app mounts them
                route.app = type(route)(route.path, as_phone(route.endpoint), methods=["POST"]).app
        self.kit = kit  # the unit's own way to the Hub
        self.app = Starlette(routes=routes)

    def visitor(self, token: str | None = None) -> TestClient:
        found = TestClient(self.app, base_url=PUBLIC, client=("127.0.0.1", 50000))
        if token:
            found.cookies.set(sessions.SESSION_COOKIE, token)
        return found


def _post(visitor, body):
    return visitor.post("/intake/api/add", headers={"Origin": PUBLIC}, json=body)


def _prepared(visitor, save_id=None) -> dict:
    """What the page sends for a real Add, as its preview tells it to."""
    seen = _post(visitor, {"items": [ONE_SPOOL], "dry_run": True})
    assert seen.status_code == 200 and seen.json().get("save_replay_v1") is True, seen.text
    return {"save_replay_v1": {"items": [ONE_SPOOL], "dry_run": False, "save_id": save_id or str(uuid4()),
                               "save_sender": seen.json()["save_sender"]}}


@pytest.fixture
def served(hub, tmp_path, monkeypatch):  # noqa: F811
    """(the page service, the Hub's address) over PostgreSQL."""
    for name in ("etc", "opt", "web"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_check_parents", lambda items: None)
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "web": {"lan": ["127.0.0.0/8"], "public_url": PUBLIC},
                 "modules": {"enterprise": True, "web": True, "intake": True}})
    with readers_fake.Served(api.create_app(sm=hub)) as url:
        yield Page(hub, url, tmp_path), url
    helper_client.set_transport(None)


def _multiuser() -> None:
    found = policy.load_policy()
    found["toggles"].update({"multiuser_login": True, "local_accounts": True})
    policy.save_policy(found)


def _signed_in(name: str) -> str:
    user = users.create_user(name, "operator", password=PASSWORD)
    return enterprise_seal.mint_test_session(user, kind="browser", auth_method="local")[0]


# ---------------------------------------------------------------- 1: the separate web page

def test_the_separate_page_without_a_sign_in_gets_an_id_and_a_repeat_adds_nothing(served, hub):  # noqa: F811
    page, _url = served
    visitor = page.visitor()
    body = _prepared(visitor)
    first, again = _post(visitor, body), _post(visitor, body)
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert first.json()["spool_ids"] == again.json()["spool_ids"] and _spools(hub) == 1 and _rows() == 1


def test_two_signed_in_people_keep_their_own_saves(served, hub):  # noqa: F811
    page, _url = served
    _multiuser()
    alice, bob = page.visitor(_signed_in("alice")), page.visitor(_signed_in("bob"))
    hers, his = _prepared(alice, SAVE_ID), _prepared(bob, SAVE_ID)      # one id, two people
    assert hers["save_replay_v1"]["save_sender"] != his["save_replay_v1"]["save_sender"]
    first, other = _post(alice, hers), _post(bob, his)
    assert first.status_code == other.status_code == 200, (first.text, other.text)
    assert first.json()["spool_ids"] != other.json()["spool_ids"]
    assert _post(alice, hers).json()["spool_ids"] == first.json()["spool_ids"]
    assert _post(bob, his).json()["spool_ids"] == other.json()["spool_ids"] and _spools(hub) == 2 and _rows() == 2
    refused = _post(bob, hers)                                          # her save under his sign-in
    assert refused.status_code == 409 and refused.json()["code"] == "save_other_sender", refused.text
    with moved_store.read() as tx:
        tx.cur.execute("SELECT record FROM intake.save_record")
        actors = [bytes(row[0]) for row in tx.cur.fetchall()]
    assert any(b"alice" in raw for raw in actors) and any(b"bob" in raw for raw in actors)


def test_a_session_reaches_the_web_units_add_only_through_the_web_unit(served):
    page, url = served
    _multiuser()
    token = _signed_in("alice")
    own = _unit_api(url, page.kit._token_file())
    body = {"items": [ONE_SPOOL], "dry_run": True, "by": "page"}
    with pytest.raises(slots.SlotError) as refused:                     # no token of the web unit beside the session
        own.post("/api/web/add", body, bearer=token)
    assert refused.value.http == 403
    vouched = {"X-Forwarded-For": "127.0.0.1", "X-Spoolwarden-Web-Unit": own._token()}
    assert own.post("/api/web/add", body, bearer=token, headers=vouched)["save_replay_v1"] is True
    with pytest.raises(slots.SlotError):
        own.post("/api/web/open", {"spool": 1, "by": "page"}, bearer=token, headers=vouched)


def test_an_ended_session_is_told_as_one(served):
    page, _url = served
    with pytest.raises(mcp_tools.HubRefusal) as ended:
        page_tools = mcp_tools.Tools(None, kit_api=page.kit, kit_writes=True, hub_saves=True)
        _multiuser()
        page_tools.add_by_hub({"items": [ONE_SPOOL], "dry_run": True}, person=("fks_no-such-session", "127.0.0.1"))
    assert ended.value.status == 401


# ---------------------------------------------------------------- 2: a lost answer at the first write

def test_a_lost_first_write_with_the_database_away_wakes_the_keeper(hub, monkeypatch):  # noqa: F811
    real_put, real_delete, woken, away = table.put, table.delete, [], [False]

    def put(tx, key, record, reserved):
        real_put(tx, key, record, reserved)
        tx.cur.connection.commit()                  # stored, and the Hub does not hear it
        away[0] = True
        raise CommitUnknown()

    def delete(tx, key):
        if away[0]:
            raise Unreachable("away", reason="test")
        real_delete(tx, key)
    monkeypatch.setattr(table, "put", put)
    monkeypatch.setattr(table, "delete", delete)
    monkeypatch.setattr(save_replay, "look_again", lambda: woken.append(1))
    with pytest.raises(save_replay.SaveUnavailable) as refused:
        _add(hub)
    assert save_request.state_after(refused.value) == save_request.OPEN and woken == [1] and _rows() == 1
    monkeypatch.setattr(table, "put", real_put)
    away[0] = False
    assert save_replay.recover(hub) is False and _rows() == 0 and _spools(hub) == 0    # nothing made: the keeper drops it
    assert len(_add(hub).spool_ids) == 3 and _spools(hub) == 3


# ---------------------------------------------------------------- 3: other database errors

ERRORS = [StoreError("broken"), PermissionDenied(), TransactionConflict("lost the race")]  # none of them "unavailable"


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
def test_an_error_at_the_first_write_is_an_open_save(hub, monkeypatch, error):  # noqa: F811
    def put(*a):
        raise error
    monkeypatch.setattr(table, "put", put)
    with pytest.raises(save_replay.SaveUnavailable) as refused:
        _add(hub)
    assert save_request.state_after(refused.value) == save_request.OPEN and _spools(hub) == 0
    assert "the database refused the request" in str(refused.value)


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("good", [1, 2], ids=["at the second write", "at the third write"])
def test_an_error_at_a_later_write_answers_with_the_spools_and_wakes_the_keeper(hub, monkeypatch, error, good):  # noqa: F811
    real_put, left, woken = table.put, itertools.count(good, -1), []

    def put(*a):
        if next(left) <= 0:
            raise error
        real_put(*a)
    monkeypatch.setattr(table, "put", put)
    monkeypatch.setattr(save_replay, "look_again", lambda: woken.append(1))
    done = _add(hub)
    assert len(done.spool_ids) == 3 and done.finishing and woken and _spools(hub) == 3
    monkeypatch.setattr(table, "put", real_put)
    assert save_replay.recover(hub) is False
    assert _add(hub).spool_ids == done.spool_ids and _spools(hub) == 3 and _rows("reserved") == 0


def test_a_fault_of_the_program_is_not_taken_for_the_database(hub, monkeypatch):  # noqa: F811
    def put(*a):
        raise TypeError("a fault")
    monkeypatch.setattr(table, "put", put)
    with pytest.raises(TypeError):
        _add(hub)


def test_checks_reports_records_the_database_refuses(hub, monkeypatch):  # noqa: F811
    def keys(tx):
        raise StoreError("broken")
    monkeypatch.setattr(table, "keys", keys)
    rows = list(status.save_rows())
    assert [r.key for r in rows] == ["hub.saves"] and rows[0].state == status.FAIL


# ---------------------------------------------------------------- 6: the words

def test_checks_speaks_of_rows_and_the_reason_is_in_words(hub, monkeypatch):  # noqa: F811
    monkeypatch.setattr(save_records, "problems", lambda: (["a"], [], 1, []))
    said = " ".join(r.fix for r in status.save_rows())
    assert "intake.save_record" in said and "the database answers" in said and "files" not in said
    assert save_replay._reason(Unreachable("x")) == "the database did not answer"


@pytest.mark.parametrize("state,words", [("open", "Send it again"), ("none", "check before you")])
def test_a_lost_answer_does_not_contradict_the_save_state(state, words):
    from spoolwarden.api.commit_unknown import _unconfirmed

    reply = _unconfirmed(json.dumps({"save_state": state}).encode(), ())
    assert words in json.loads(reply.body)["message"]


# ---------------------------------------------------------------- 5: the export back

def _record(total: int) -> dict:
    key = save_records.key_of(SCOPE, SAVE_ID)
    return {"version": save_records.VERSION, "key": key, "save": save_records.digest(["mark", "a", key]), "authority": "a",
            "digest": "d", "at": "2026-12-23T10:00:00+00:00", "stamp": 1, "phase": save_records.PLANNED, "outcome": "",
            "refusal": "", "why": "", "uid": None, "keep_sealed": False, "tag": "none", "placed": [], "exact": {},
            "filaments": {}, "total": total, "rows": [], "events": [], "result": None, "lined": False, "history": None,
            "recorded": "done", "actor": {}, "batch": "b", "audited": False, "looks": 0}


@pytest.mark.skipif(os.name != "posix", reason="owners and modes are those of the Linux Hub")
def test_the_export_names_an_unfinished_add(split_enterprise, connection, tmp_path):  # noqa: F811
    filled_hub._every_compared_store(split_enterprise)
    paths = config.paths()
    live = core.Source(paths.etc, paths.state, paths.web, split_enterprise.inventory, paths.backups)
    _convert(connection, import_look._copy(live, tmp_path / "snapshot"))
    rec = _record(3)
    connection.execute("INSERT INTO intake.save_record (key, record, reserved) VALUES (%s, %s, false)",
                       (rec["key"], save_records.render(rec)))
    connection.execute("UPDATE inventory.spool SET payload = jsonb_set(payload::jsonb, '{_sw_save}', %s::jsonb)"
                       " WHERE id = (SELECT min(id) FROM inventory.spool)",
                       (json.dumps({"save": rec["save"], "number": 0, "digest": "d"}),))
    notes = _export(connection, live, tmp_path / "out")["notes"]
    assert ("The Add of 2026-12-23T10:00:00+00:00 is not finished: 1 of 3 spools are in the inventory. Check the list "
            "before you add the rest.") in notes
