"""Push subscriptions (O16, C34) in ENTERPRISE_PG: kept by the Hub in delivery.push_subscription with the endpoint
and keys sealed under O16, changed only through the Hub's web-unit routes (api/routes_push.py); the web unit keeps
nothing. HOME and LEGACY_SPLIT keep push.xml as before."""
from __future__ import annotations

import json

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import datastore_mode as dm, moved_store, pairing
from spoolwarden.api import middleware, routes_push
from spoolwarden.enterprise import rbac
from spoolwarden.web import push
from spoolwarden.web.slots import SlotError

KEYS = {"p256dh": "phone-public-key-one", "auth": "a1"}  # a phone's subscription keys
WEB = "web-1"  # the web unit's paired device id in these tests


def sub(n: str = "a", keys: dict | None = None) -> dict:
    """A subscription as the browser makes it."""
    return {"endpoint": f"https://fcm.googleapis.com/fcm/send/{n}", "keys": dict(keys or KEYS)}


def alert(i: int) -> dict:
    """An alert event as the Hub's feed gives it."""
    return {"id": i, "at": "2026-11-17T20:00:00Z", "kind": "print.failed", "severity": "alert", "subject": {},
            "actor": {}, "data": {}, "condition": None, "alert": True, "title": f"title {i}", "text": f"text {i}"}


def _hub(actor: str = f"device:{WEB}", person: str | None = None):
    from spoolwarden import push_subscriptions
    return push_subscriptions.HubSubscriptions(actor, person)


class HubKit:
    """The web unit's channel to the Hub, answered by the Hub's route functions over a JSON round trip."""

    def __init__(self):
        self.calls: list[str] = []  # the paths asked
        self.down = False  # True: the Hub does not answer

    def post(self, path, body):
        self.calls.append(path)
        if self.down:
            raise SlotError("the Hub server (https://127.0.0.1:1) is not reachable: refused", code="unreachable")
        op = path.rsplit("/", 1)[1]
        try:                                              # a Hub without sign-in: no person is named
            out = getattr(routes_push, f"_{op}")(_hub(), json.loads(json.dumps(body)))
        except ValueError as e:
            raise SlotError(str(e), code="invalid", http=400) from None
        return json.loads(json.dumps(out))


def _rows() -> list[dict]:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT * FROM delivery.push_subscription ORDER BY seq")
        names = [d[0] for d in tx.cur.description]
        return [dict(zip(names, r)) for r in tx.cur.fetchall()]


# ---- HOME and LEGACY_SPLIT: today's file, never the Hub or the database

@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_file_modes_keep_push_xml_and_never_ask_the_hub(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))

    def _no_db(*_a, **_k):
        raise AssertionError("a file mode opened the database")

    monkeypatch.setattr(moved_store, "write", _no_db)
    monkeypatch.setattr(moved_store, "read", _no_db)
    kit = HubKit()
    path = tmp_path / "web" / "push.xml"
    subs = push.Subscriptions(push.Store(path), kit)
    plain = push.Store(tmp_path / "plain" / "push.xml")
    for store in (subs, plain):
        store.add({**sub("a"), "lang": "de"})
        store.preferences(sub("a"), {"schedule": {}})
        store.add(sub("b"))
        store.remove(sub("b")["endpoint"])
    assert kit.calls == []
    assert list(subs.subs()) == list(plain.subs()) == [sub("a")["endpoint"]]
    same = lambda d: {ep: {k: v for k, v in s.items() if k != "created"} for ep, s in d.items()}  # noqa: E731
    assert same(push.Store(path).subs()) == same(push.Store(plain.path).subs())
    assert path.read_bytes().startswith(b"<?xml") and b'<push version="2">' in path.read_bytes()


# ---- ENTERPRISE_PG, the web unit's side: everything goes to the Hub, nothing is kept here

def test_enterprise_web_unit_keeps_nothing_and_says_when_the_hub_is_away(tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG))
    from spoolwarden import demo
    monkeypatch.setattr(demo, "is_on", lambda: False)
    kit = HubKit()
    kit.down = True
    subs = push.Subscriptions(push.Store(tmp_path / "web" / "push.xml"), kit)
    with pytest.raises(SlotError) as away:
        subs.add(sub("a"))
    from spoolwarden.station.page import say
    assert str(away.value) == say("common_hub_no_answer")
    assert away.value.code == "hub_unreachable" and away.value.http == 503
    assert kit.calls == [push.HUB_PATHS["add"]]
    assert not (tmp_path / "web").exists()                # no file, no folder


def test_a_hub_not_yet_updated_is_asked_by_address_after_the_auth_is_checked_here(monkeypatch):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG))
    held = {sub("a")["endpoint"]: {"info": sub("a")}}  # what the old Hub keeps
    removed: list = []  # the address lists it was asked to remove

    class OldKit:
        def post(self, path, body):
            if path == push.HUB_PATHS["subs"]:
                return {"subs": held}
            if "endpoints" not in body:
                raise SlotError("endpoints must be a list", code="invalid", http=400)
            removed.append(body["endpoints"])
            return {"ok": True}

    store = push.HubStore(OldKit())
    monkeypatch.setattr(store, "_guard", lambda: None)
    store.unsubscribe(sub("a", {"p256dh": "other", "auth": "not-a1"}))
    store.unsubscribe(sub("b"))
    assert removed == []
    store.unsubscribe(sub("a"))
    assert removed == [[sub("a")["endpoint"]]]


def test_routes_are_the_web_units_alone():
    paths = {p for _, p in middleware.PUSH_WEB_ROUTES}
    assert paths == {s.path for s in routes_push.ROUTES} == set(push.HUB_PATHS.values())
    assert paths <= set(middleware.WEB_ONLY_PATHS)
    assert set(middleware.PUSH_WEB_ROUTES) <= set(middleware.WEB_ROUTES)
    assert all(rbac.route_permission("POST", p) == ("devices.alerts", rbac.RW) for p in paths)


def _app(monkeypatch, device: str = WEB) -> TestClient:
    """The route handlers behind a stand-in for `_authed` that sets the paired device."""
    monkeypatch.setattr(routes_push, "_device_kind", lambda d, scope: "web" if d == WEB else "device")
    monkeypatch.setattr(pairing, "web_unit_in", lambda tx, d: d == WEB)    # the check inside the write (T05-3)

    def with_device(handler):
        async def inner(request):
            request.state.device = device
            return await handler(request)
        return inner

    return TestClient(Starlette(routes=[Route(s.path, with_device(s.handler), methods=["POST"])
                                        for s in routes_push.ROUTES]))


def test_another_device_is_refused(monkeypatch):
    c = _app(monkeypatch, device="station-1")
    for spec in routes_push.ROUTES:
        assert c.post(spec.path, json={}).status_code == 403


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_file_modes_answer_not_here(monkeypatch, mode):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))
    r = _app(monkeypatch).post(push.HUB_PATHS["subs"], json={})
    assert r.status_code == 404 and r.json()["error"] == "not_here"


# ---- ENTERPRISE_PG, the Hub's side

def test_hub_keeps_subscriptions_sealed_and_survives_a_restart(moved_pg):
    hub = _hub()
    hub.add({**sub("a"), "lang": "de"})
    hub.add(sub("b"))
    hub.preferences(sub("a"), {"schedule": {}})
    rows = _rows()
    assert [r["lang"] for r in rows] == ["de", None]
    assert all("fcm.googleapis.com" not in json.dumps(r, default=str) for r in rows)   # only the digest is plain
    with moved_store.read() as tx:
        tx.cur.execute("SELECT key, value_enc FROM ops.sealed_secret WHERE store = 'O16' ORDER BY key")
        sealed = tx.cur.fetchall()
    assert len(sealed) == 2 and all(v.startswith("enc:v1:") and KEYS["p256dh"] not in v for _, v in sealed)
    again = _hub().subs()                                  # a new request: nothing held in memory
    assert list(again) == [sub("a")["endpoint"], sub("b")["endpoint"]]
    assert again[sub("a")["endpoint"]]["info"] == sub("a") and again[sub("a")["endpoint"]]["lang"] == "de"
    _hub().remove(sub("b")["endpoint"])
    assert len(_rows()) == 1


def test_a_phone_reaches_only_its_own_subscription(moved_pg, monkeypatch):
    monkeypatch.setattr(middleware, "_auth_on", lambda: False)     # a Hub without sign-in: no owners
    c = _app(monkeypatch)
    page = {"session": None}  # what the page's calls carry without sign-in
    assert c.post(push.HUB_PATHS["add"], json={"subscription": sub("a"), **page}).status_code == 200
    assert c.post(push.HUB_PATHS["add"], json={"subscription": sub("b", {"p256dh": "k2", "auth": "a2"}),
                                               **page}).status_code == 200
    wrong = c.post(push.HUB_PATHS["preferences"], json={"subscription": sub("b"), "updates": {}, **page})  # a's keys
    assert wrong.status_code == 400 and wrong.json()["error"] == "unknown_subscription"
    mine = c.post(push.HUB_PATHS["preferences"], json={"subscription": sub("a"), "updates": {}, **page})
    assert mine.status_code == 200 and set(mine.json()) == {"schedule", "conditions"}
    assert c.post(push.HUB_PATHS["remove"], json={"endpoints": [sub("a")["endpoint"]], **page}).status_code == 200
    assert list(_hub().subs()) == [sub("b")["endpoint"]]
    assert [r["owner_user_id"] for r in _rows()] == [None]


def test_cap_and_key_rotation_as_in_the_file(moved_pg):
    hub = _hub()
    for n in range(push.MAX_SUBS):
        hub.add(sub(str(n)))
    with pytest.raises(ValueError):
        hub.add(sub("eleven"))
    hub.add(sub("0"))                                     # the same phone again is not a new one
    hub.preferences(sub("0"), {"schedule": {}})
    with pytest.raises(ValueError, match="unavailable"):
        hub.add(sub("0", {"p256dh": "new", "auth": "new"}))    # another auth: not that browser
    assert _hub().subs()[sub("0")["endpoint"]]["info"] == sub("0")
    hub.add(sub("0", {"p256dh": "new", "auth": KEYS["auth"]}))    # a rotated key: fresh preferences
    got = _hub().subs()[sub("0")["endpoint"]]
    assert got["info"]["keys"] == {"p256dh": "new", "auth": KEYS["auth"]} and "delivery" not in got
    assert len(_rows()) == push.MAX_SUBS


@pytest.mark.parametrize("token", [None, "tok-ann"])
def test_only_the_phone_itself_removes_its_subscription(signed_in, monkeypatch, token):
    """Without sign-in, and for a person's own row: the endpoint alone or another `auth` removes nothing."""
    monkeypatch.setattr(middleware, "_auth_on", lambda: token is not None)
    c, a = signed_in, sub("a")
    assert _as(c, "add", token, subscription=a).status_code == 200
    other = sub("a", {"p256dh": KEYS["p256dh"], "auth": "a9"})
    assert _as(c, "add", token, subscription=other).status_code == 400
    assert _as(c, "remove", token, subscription=other).json() == {"ok": True}
    assert _hub().subs()[a["endpoint"]]["info"] == a
    assert _as(c, "remove", token, subscription=a).status_code == 200
    assert _rows() == []


def test_delivery_retry_keeps_its_event_id(moved_pg, monkeypatch, tmp_path):
    from spoolwarden import demo
    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(push, "_guard_vapid", lambda path: None)   # vapid.pem (O17) is not moved by this change
    kit = HubKit()
    store = push.Subscriptions(push.Store(tmp_path / "web" / "push.xml"), kit)
    store.add(sub("a"))
    tags, answers = [], [500, 201]                       # the first try fails, the retry is taken

    def sender(info, payload, topic=None, ttl=None):
        tags.append(json.loads(payload)["tag"])
        return answers.pop(0)

    feed = push.Feed(kit, store, sender, "https://x.example/", wait=0)
    feed.send(alert(41))
    assert 41 in feed.pending                            # kept for the retry, under its event id
    feed.send(feed.pending[41][0])
    assert tags == [f"{push.TAG_EVENT}41", f"{push.TAG_EVENT}41"] and 41 not in feed.pending
    entries = _hub().subs()[sub("a")["endpoint"]]["delivery"]["entries"]
    assert entries["e:41"]["id"] == 41                    # the receipt the Hub keeps names the same event
    assert not (tmp_path / "web").exists()


def test_database_away_is_an_error_never_an_empty_list(moved_unreachable):
    with pytest.raises(moved_store.Unreachable):
        _hub().subs()
    with pytest.raises(moved_store.Unreachable):
        _hub().add(sub("a"))


# ---- owners: with sign-in on, each person reaches only their own subscriptions

PEOPLE = {"tok-ann": "u-ann", "tok-bob": "u-bob"}  # session tokens the stand-in Hub accepts, and whose they are


@pytest.fixture
def signed_in(moved_pg, monkeypatch):
    """Sign-in on; the Hub verifies a session token itself (here: PEOPLE)."""
    from spoolwarden.enterprise import sessions
    monkeypatch.setattr(middleware, "_auth_on", lambda: True)
    monkeypatch.setattr(sessions, "validate_session",
                        lambda token, **kw: {"user_id": PEOPLE[token]} if token in PEOPLE else None)
    return _app(monkeypatch)


def _as(c, op: str, token, **body):
    return c.post(push.HUB_PATHS[op], json={**body, "session": token})


def test_one_person_never_reaches_anothers_subscription(signed_in):
    c, a, b = signed_in, sub("a"), sub("b", {"p256dh": "k2", "auth": "a2"})
    assert _as(c, "add", "tok-ann", subscription=a).status_code == 200
    assert _as(c, "add", "tok-bob", subscription=b).status_code == 200
    assert [r["owner_user_id"] for r in _rows()] == ["u-ann", "u-bob"]
    assert list(_as(c, "subs", "tok-bob").json()["subs"]) == [b["endpoint"]]      # bob's list: his phone only
    # bob holding ann's endpoint and keys cannot change or remove her subscription; without her keys, not subscribe it
    assert _as(c, "preferences", "tok-bob", subscription=a, updates={"schedule": {}}).status_code == 400
    assert _as(c, "remove", "tok-bob", endpoints=[a["endpoint"]]).status_code == 200
    other = sub("a", {"p256dh": "k9", "auth": "a9"})    # the endpoint with other keys
    assert _as(c, "add", "tok-bob", subscription=other).status_code == 400
    assert [r["owner_user_id"] for r in _rows()] == ["u-ann", "u-bob"]
    assert _hub(person="u-ann").subs()[a["endpoint"]]["info"] == a
    assert "delivery" not in _hub(person="u-ann").subs()[a["endpoint"]]
    # the web unit's own sender (no session) serves every phone
    assert list(c.post(push.HUB_PATHS["subs"], json={}).json()["subs"]) == [a["endpoint"], b["endpoint"]]
    assert _as(c, "remove", "tok-ann", endpoints=[a["endpoint"]]).status_code == 200
    assert [r["owner_user_id"] for r in _rows()] == ["u-bob"]


def test_a_person_call_needs_a_session_the_hub_verifies(signed_in):
    c = signed_in
    for token in (None, "", "tok-forged"):
        r = _as(c, "add", token, subscription=sub("a"))
        assert r.status_code == 403 and r.json()["error"] == "session_expired"
    r = c.post(push.HUB_PATHS["add"], json={"subscription": sub("a"), "user_id": "u-ann"})   # an id is not trusted
    assert r.status_code == 400
    assert _rows() == []


def test_the_cap_counts_everyones_phones(signed_in):
    c = signed_in
    for n in range(push.MAX_SUBS):
        assert _as(c, "add", "tok-ann", subscription=sub(str(n))).status_code == 200
    assert _as(c, "add", "tok-bob", subscription=sub("bob")).status_code == 400


def test_the_page_sends_the_persons_own_session(tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG))
    from spoolwarden import demo
    monkeypatch.setattr(demo, "is_on", lambda: False)
    sent = []  # (path, body) the unit sent

    class Kit:
        def post(self, path, body):
            sent.append((path, body))
            return {"ok": True, "subs": {}}

    subs = push.Subscriptions(push.Store(tmp_path / "web" / "push.xml"), Kit())
    subs.add(sub("a"), person="tok-ann")
    subs.remove(sub("a")["endpoint"], person="tok-ann")
    subs.subs(person="tok-ann")
    subs.subs()
    assert [b.get("session", "-") for _, b in sent] == ["tok-ann", "tok-ann", "tok-ann", "-"]


def test_a_row_without_an_owner_is_taken_by_the_person_who_changes_it(signed_in):
    c, a = signed_in, sub("a")
    assert c.post(push.HUB_PATHS["subs"], json={}).status_code == 200
    _hub().add({**a, "lang": "en"})    # made without sign-in: no owner
    assert [r["owner_user_id"] for r in _rows()] == [None]
    assert _as(c, "add", "tok-bob", subscription=a).status_code == 200
    assert [r["owner_user_id"] for r in _rows()] == ["u-bob"]
    other = sub("a", {"p256dh": "k9", "auth": "a9"})
    assert _as(c, "add", "tok-ann", subscription=other).status_code == 400    # owned now


def test_one_unreadable_row_does_not_block_the_others(moved_pg):
    from spoolwarden import push_subscriptions as ps
    _hub().add(sub("a"))
    _hub().add(sub("b"))
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE ops.sealed_secret SET value_enc = 'enc:v1:AAAA' WHERE key = %s",
                       [ps.digest(sub("a")["endpoint"])])
    assert list(_hub().subs()) == [sub("b")["endpoint"]]


def test_a_single_unreadable_row_can_be_subscribed_again(moved_pg):
    _hub().add(sub("a"))
    with moved_store.write() as tx:
        tx.cur.execute("UPDATE ops.sealed_secret SET value_enc = 'enc:v1:AAAA' WHERE store = 'O16'")
    assert _hub().subs() == {}
    _hub().add(sub("a"))
    assert list(_hub().subs()) == [sub("a")["endpoint"]]


def test_subscribing_with_the_same_keys_moves_a_phone_to_the_new_person(signed_in, pg_cluster, pg_db):
    c, a = signed_in, sub("a")
    assert _as(c, "add", "tok-ann", subscription=a).status_code == 200
    assert _as(c, "preferences", "tok-ann", subscription=a, updates={"schedule": {}}).status_code == 200
    for n in range(push.MAX_SUBS - 1):    # the cap is full: a move adds no phone
        assert _as(c, "add", "tok-ann", subscription=sub(str(n))).status_code == 200
    assert _as(c, "add", "tok-bob", subscription=a).status_code == 200
    rows = _rows()
    assert len(rows) == push.MAX_SUBS and rows[0]["owner_user_id"] == "u-bob" and not rows[0]["delivery"]
    assert list(_as(c, "subs", "tok-bob").json()["subs"]) == [a["endpoint"]]
    assert a["endpoint"] not in _as(c, "subs", "tok-ann").json()["subs"]
    import psycopg

    # one event for the move, none for the other changes; the service role may not read the events
    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db, user="postgres")) as connection:
        assert connection.execute("SELECT count(*) FROM audit.event WHERE kind = 'settings.changed'").fetchone()[0] == 1
