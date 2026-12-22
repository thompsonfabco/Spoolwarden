"""Apply and web storage boundaries, including a cutover between two accesses."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, web_access
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.web import event_outbox, push

pytestmark = pytest.mark.datastore_record  # Install an isolated authority record for each invocation.
posix = pytest.mark.skipif(os.name == "nt", reason="Windows always reads HOME")  # POSIX-only seals and modes.
FILES = ("push.xml", "vapid.pem", "events-outbox.xml", "events-outbox-rejected.xml", "oauth.xml")  # Migrated files.
NATIVE = ("inventory.db", "inventory-meta.db")  # The two stores passed to either native init action.


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for key in ("ETC", "STATE", "WEB_STATE"):
        monkeypatch.setenv("SPOOLWARDEN_" + key, str(tmp_path / key))
    paths = config.paths()
    assert paths.web.parent == paths.state.parent == tmp_path
    monkeypatch.setattr(audit_spool, "spool_dir", lambda source: tmp_path / source)
    path = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)

    def write(name):
        fields = {}
        if name == dm.ENTERPRISE_PG:
            fields.update(database_name="kit", system_identifier="123", cutover_id="c-1", epoch=7)
        elif name == dm.MIGRATING:
            fields.update(earlier_mode=dm.HOME, generation=2)
        elif name == dm.RECOVERY_REQUIRED:
            fields.update(reason="cutover_row")
        path.write_bytes(dm.render(dm.Record(name, **fields)))
        dm.forget_cache()

    write(dm.HOME)
    yield SimpleNamespace(mode=write, web=paths.web, old=paths.state / "web")
    dm.forget_cache()


@pytest.fixture(params=[dm.HOME, pytest.param(dm.LEGACY_SPLIT, marks=posix)])
def allowed(hub, request):
    hub.mode(request.param)
    return hub


def _seal(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    dm.seal_path(path).write_text("sealed", encoding="utf-8")


@pytest.mark.parametrize("meta", [False, True])
def test_native_initializes_both_under_root(allowed, tmp_path, meta):
    calls = []
    ex = SimpleNamespace(root=tmp_path, dry=False, cmd=calls.append)
    folder = "/var/lib/spoolwarden-inventory"
    executor._native_init(ex, f"{folder}/{NATIVE[meta]}", meta=meta)
    assert calls[-1][0] == "runuser"
    assert calls[-1][-4:] == ["--db", f"{folder}/inventory.db", "--meta", f"{folder}/inventory-meta.db"]
    assert (tmp_path / folder.lstrip("/")).is_dir()


@posix
@pytest.mark.parametrize("meta", [False, True])
@pytest.mark.parametrize("sealed", NATIVE)
def test_native_refuses_before_lock_repair_and_after_chmod(hub, tmp_path, monkeypatch, meta, sealed):
    folder = "/var/lib/spoolwarden-inventory"
    where = tmp_path / folder.lstrip("/") / sealed
    calls = []

    def command(argv):
        calls.append(argv[0])
        if argv[0] == "chmod":
            _seal(where)

    ex = SimpleNamespace(root=tmp_path, dry=False, cmd=command)
    monkeypatch.setattr(executor, "_repair_locks", lambda *_: calls.append("repair"))
    hub.mode(dm.RECOVERY_REQUIRED)
    with pytest.raises(dm.DatastoreRefused):
        executor._native_init(ex, f"{folder}/{NATIVE[meta]}", meta=meta)
    assert not calls and not where.parent.exists()
    hub.mode(dm.HOME)
    with pytest.raises(dm.DatastoreRefused):
        executor._native_init(ex, f"{folder}/{NATIVE[meta]}", meta=meta)
    assert calls[-1] == "chmod"
    calls.clear()
    with pytest.raises(dm.DatastoreRefused):
        executor._native_init(ex, f"{folder}/{NATIVE[meta]}", meta=meta)
    assert not calls


def test_root_spool_allowed(allowed, tmp_path):
    executor._ensure_root_audit_spool()
    assert (tmp_path / "root").is_dir()


@posix
def test_root_spool_is_a_buffer_after_cutover_but_obeys_seals(hub, tmp_path):
    for blocked in (dm.MIGRATING, dm.RECOVERY_REQUIRED):
        hub.mode(blocked)
        with pytest.raises(dm.DatastoreRefused):
            executor._ensure_root_audit_spool()
        assert not (tmp_path / "root").exists()
    hub.mode(dm.ENTERPRISE_PG)
    executor._ensure_root_audit_spool()
    assert (tmp_path / "root").is_dir()
    _seal(tmp_path / "root")
    with pytest.raises(dm.DatastoreRefused):
        executor._ensure_root_audit_spool()


@posix
def test_web_copy_once_and_marked_token_refusal(allowed):
    allowed.old.mkdir(parents=True)
    for name in FILES:
        (allowed.old / name).write_bytes(b"old")
    token = allowed.old / "reader_tokens"
    token.write_bytes(b"token")
    args = (os.getuid(), os.getgid(), lambda *_: None)
    assert sorted(web_access.migrate(*args)) == sorted(FILES)
    assert not (allowed.web / token.name).exists()
    assert all((allowed.web / name).read_bytes() == b"old" for name in FILES)
    token.chmod(0o644)
    _seal(token)
    with pytest.raises(dm.DatastoreRefused):
        web_access.migrate(*args)
    assert token.stat().st_mode & 0o777 == 0o644


@posix
@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("destination", [False, True])
def test_web_migration_checks_both_sides_before_stop(hub, monkeypatch, name, destination):
    import pwd
    monkeypatch.setattr(pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
    _seal((hub.web if destination else hub.old) / name)
    stopped = []
    with pytest.raises(dm.DatastoreRefused):
        executor._web_state(SimpleNamespace(dry=False, ok=stopped.append))
    assert not stopped
    assert not (hub.web / web_access.MARKER).exists()
    assert not (hub.old.parent if destination else hub.web).exists()


@posix
def test_web_migration_rechecks_after_service_stop(hub, monkeypatch):
    import pwd
    monkeypatch.setattr(pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
    ex = SimpleNamespace(dry=False, ok=lambda _: _seal(hub.old / "oauth.xml"))
    with pytest.raises(dm.DatastoreRefused):
        executor._web_state(ex)
    assert not hub.web.exists()


def _add(box):
    box.add("spool.moved", {"id": "1"}, None, {}, "2026-01-01T00:00:00Z")


def test_outbox_persists_and_rejects(allowed):
    box = event_outbox.Outbox()
    _add(box)
    item, = event_outbox.Outbox().pending()
    box.reject(item, "invalid")
    assert box.rejected.is_file() and not event_outbox.Outbox().pending()


@posix
@pytest.mark.parametrize("target", ["path", "rejected"])
def test_outbox_reject_preflights_both_files(hub, target):
    box = event_outbox.Outbox()
    _add(box)
    item, = box.pending()
    before = box.path.read_bytes()
    _seal(getattr(box, target))
    with pytest.raises(dm.DatastoreRefused):
        box.reject(item, "invalid")
    assert box.path.read_bytes() == before and not box.rejected.exists()
    if target == "path":
        with pytest.raises(dm.DatastoreRefused):
            box.pending()
    dm.seal_path(getattr(box, target)).unlink()
    assert box.pending() == [item]


def _phone():
    return {"endpoint": "https://push.apple.com/example", "keys": {"auth": "a", "p256dh": "k"}}


def test_push_and_vapid_persist(allowed):
    store = push.Store(allowed.web / "push.xml")
    store.add(_phone())
    assert _phone()["endpoint"] in store.subs()
    assert push.vapid() == push.vapid()
    assert (allowed.web / "vapid.pem").is_file()


@posix
@pytest.mark.parametrize("kind", ["push", "outbox", "rejected"])
def test_writer_rechecks_after_file_lock(hub, monkeypatch, kind):
    box = event_outbox.Outbox()
    store = push.Store(hub.web / "push.xml")
    if kind == "rejected":
        _add(box)
        item, = box.pending()
    target = {"push": store.path, "outbox": box.path, "rejected": box.rejected}[kind]
    original = push.events._FileLock.__enter__

    def enter(lock):
        result = original(lock)
        _seal(target)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(push.events._FileLock, "__enter__", enter)
        with pytest.raises(dm.DatastoreRefused):
            if kind == "push":
                store.add(_phone())
            elif kind == "outbox":
                _add(box)
            else:
                box.reject(item, "invalid")
    assert not target.exists()
    dm.seal_path(target).unlink()
    assert box.pending() == ([item] if kind == "rejected" else [])
    assert store.subs() == {}


@posix
def test_push_cache_and_existing_vapid_are_not_fallbacks(hub):
    store = push.Store(hub.web / "push.xml")
    store._mem = {"cached": {}}
    _seal(store.path)
    with pytest.raises(dm.DatastoreRefused):
        store.subs()
    push.vapid()
    _seal(hub.web / "vapid.pem")
    with pytest.raises(dm.DatastoreRefused):
        push.vapid()


def test_oauth_converts_and_saves(allowed):
    pytest.importorskip("mcp")
    from spoolwarden.web import auth
    allowed.web.mkdir()
    path = allowed.web / "oauth.json"
    path.write_text(json.dumps({"clients": {"old": {}}}), encoding="utf-8")
    store = auth.Store(path)
    assert "old" in store.d["clients"]
    assert path.with_suffix(".xml").exists()
    store.save()
    assert "old" in auth.Store(path).d["clients"]


@posix
def test_oauth_rechecks_canonical_path_before_pruning(hub):
    pytest.importorskip("mcp")
    from spoolwarden.web import auth
    path = hub.web / "oauth.json"
    store = auth.Store(path)
    codes = store.d["codes"]
    codes["expired"] = {"expires_at": 1}
    _seal(path.with_suffix(".xml"))
    with pytest.raises(dm.DatastoreRefused):
        store.save()
    assert "expired" in codes
    other = auth.Store(path)
    with pytest.raises(dm.DatastoreRefused):
        _ = other.d
    with pytest.raises(dm.DatastoreRefused):
        _ = store.d
    assert not path.with_suffix(".xml").exists()


@posix
def test_oauth_refused_edit_does_not_publish_later(hub):
    pytest.importorskip("mcp")
    from spoolwarden.web import auth
    path = hub.web / "oauth.json"
    store = auth.Store(path)
    with pytest.raises(dm.DatastoreRefused):
        with store.edit():
            store.d["clients"]["new"] = {}
            _seal(path.with_suffix(".xml"))
            store.save()
    dm.seal_path(path.with_suffix(".xml")).unlink()
    store.save()
    assert not auth.Store(path).d["clients"]


@posix
def test_vapid_checks_again_after_key_generation(hub, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import ec
    original = ec.generate_private_key
    path = hub.web / "vapid.pem"

    def generate(curve):
        key = original(curve)
        _seal(path)
        return key

    monkeypatch.setattr(ec, "generate_private_key", generate)
    with pytest.raises(dm.DatastoreRefused):
        push.vapid()
    assert not path.exists() and not (hub.web / "vapid.pem.tmp").exists()


@posix
def test_migration_removes_incomplete_copy_on_late_seal(hub):
    hub.old.mkdir(parents=True)
    source = hub.old / "push.xml"
    source.write_bytes(b"old")

    def seal_on_chown(*_):
        _seal(source)

    with pytest.raises(dm.DatastoreRefused):
        web_access.migrate(os.getuid(), os.getgid(), seal_on_chown)
    assert not (hub.web / source.name).exists() and not (hub.web / web_access.MARKER).exists()
    assert source.read_bytes() == b"old"


@posix
@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED, dm.ENTERPRISE_PG])
def test_blocked_web_stores_never_create_the_directory(hub, mode):
    hub.mode(mode)
    if mode != dm.ENTERPRISE_PG:    # the outbox stays a file in ENTERPRISE_PG (test_w01_t04_5_outbox.py)
        with pytest.raises(dm.DatastoreRefused):
            _add(event_outbox.Outbox())
    with pytest.raises(dm.DatastoreRefused):
        push.Store(hub.web / "push.xml").add(_phone())
    if mode == dm.ENTERPRISE_PG:    # vapid moved to PostgreSQL (D454); absent database.xml fails closed
        from spoolwarden.enterprise.store.errors import Unreachable
        with pytest.raises(Unreachable):
            push.vapid()
    else:
        with pytest.raises(dm.DatastoreRefused):
            push.vapid()
    with pytest.raises(dm.DatastoreRefused):
        web_access.migrate(os.getuid(), os.getgid(), lambda *_: None)
    assert not hub.web.exists()


@posix
@pytest.mark.parametrize("seal_when", ["poll", "receipt"])
def test_push_retry_survives_refusal_after_cursor_advanced(hub, seal_when):
    store = push.Store(hub.web / "push.xml")
    store.add(_phone())
    event = {"id": 7, "kind": "print.failed", "severity": "alert", "alert": True, "title": "Failed",
             "subject": {}, "actor": {}, "data": {}, "at": "2026-11-17T20:00:00Z"}
    calls = []

    def send(info, payload, **kwargs):
        calls.append(info["endpoint"])
        if len(calls) == 1:
            return 503
        if len(calls) == 2 and seal_when == "receipt":
            _seal(store.path)
        return 201

    answers = iter((False, True, False))

    def poll(url):
        if next(answers) and seal_when == "poll":
            _seal(store.path)
        return {"events": [event]}

    feed = push.Feed(SimpleNamespace(get=poll), store, send, "https://example.org/", wait=0)
    feed.last = 6
    feed.tick()
    assert feed.last == 7 and 7 in feed.pending
    with pytest.raises(dm.DatastoreRefused):
        feed.tick()
    assert feed.last == 7 and feed.pending[7][1] == {_phone()["endpoint"]: _phone()["keys"]}
    assert len(calls) == (1 if seal_when == "poll" else 2)
    dm.seal_path(store.path).unlink()
    feed.tick()
    assert not feed.pending
    assert len(calls) == (2 if seal_when == "poll" else 3)


@posix
@pytest.mark.parametrize("name", ["push.xml", "vapid.pem"])
def test_push_topic_retry_rechecks_after_service_answer(hub, monkeypatch, name):
    monkeypatch.setattr(push, "NO_TOPIC", set())
    store = push.Store(hub.web / "push.xml")
    store.add(_phone())
    topics = []

    def send(info, payload, *, topic, ttl):
        topics.append(topic)
        _seal(hub.web / name)
        return 400

    with pytest.raises(dm.DatastoreRefused):
        push.send_all(store, "Title", "Text", "tag", sender=send)
    assert topics == [push.topic_of("tag")]


@posix
@pytest.mark.parametrize("text", ["plain", "line\r\nbreak", "bare\rreturn", "control\x01char"])
def test_reject_retry_preserves_other_rejected_items(hub, monkeypatch, text):
    monkeypatch.setattr(event_outbox, "MAX_REJECTED", 2)
    box = event_outbox.Outbox()
    for _ in range(2):
        box.add("spool.moved", {"name": text}, {"name": text}, {"note": text}, "2026-01-01T00:00:00Z")
    first, second = box.pending()
    box.reject(first, "invalid")
    original = box._write

    def publish(path, items, nxt):
        original(path, items, nxt)
        if path == box.rejected:
            _seal(box.path)

    with monkeypatch.context() as patch:
        patch.setattr(box, "_write", publish)
        with pytest.raises(dm.DatastoreRefused):
            box.reject(second, "invalid")
    dm.seal_path(box.path).unlink()
    assert box.pending() == [second]
    box.reject(second, "invalid")
    assert not box.pending()
    items, _ = box._read(box.rejected)
    assert [item["n"] for item in items] == [first["n"], second["n"]]


@posix
@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED, dm.ENTERPRISE_PG, dm.HOME])
@pytest.mark.parametrize("late", [False, True])
def test_web_health_survives_blocked_oauth_store(hub, mode, late):
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient
    from spoolwarden.web import app as web_app

    def block():
        hub.mode(mode)
        if mode == dm.HOME:
            _seal(hub.web / "oauth.xml")

    hub.web.mkdir()
    legacy = hub.web / "oauth.json"
    legacy.write_bytes(b'{"clients":{}}')
    if not late:
        block()
    origin = "https://mcp.example.test"
    cfg = {"web": {"public_url": origin + "/filament", "lan": ["192.168.1.0/24"]},
           "web_instructions": "Test service"}
    handover = SimpleNamespace(start=lambda: None, stop=lambda: None)
    asked = []                                              # the calls that reached the Hub

    def _no_answer(*args, **_kwargs):
        from spoolwarden.web import slots
        asked.append(args)
        raise slots.SlotError("no answer", code="unreachable")

    kit_api = SimpleNamespace(post=_no_answer) if mode == dm.ENTERPRISE_PG else object()
    app = web_app.build_app(cfg, sm=object(), kit_api=kit_api, handover=handover)
    with TestClient(app, base_url=origin, client=("192.168.1.20", 50000)) as client:
        if late:
            block()
        health = client.get("/health")
        assert health.status_code == 200 and health.text == "ok"
        assert health.headers["X-Spoolwarden-Datastore-Mode"] == mode
        callback = "https://claude.ai/api/mcp/auth_callback" if mode == dm.ENTERPRISE_PG else "https://example.org/callback"
        for response in (
            client.post("/register", json={"redirect_uris": [callback]}),
            client.get("/authorize", params={"client_id": "example", "response_type": "code",
                                              "code_challenge": "x" * 43, "code_challenge_method": "S256"}),
            client.post("/token", data={"client_id": "example", "grant_type": "refresh_token", "refresh_token": "x"}),
            client.post("/revoke", data={"client_id": "example", "token": "x"}),
            client.post("/mcp", headers={"Authorization": "Bearer example"}, json={}),
        ):
            assert response.status_code == 503, response.request.url
            assert "no-store" in response.headers["Cache-Control"]
            fields = response.json()
            if mode == dm.ENTERPRISE_PG:    # the store is the Hub's: a silent Hub is what the web process can see
                assert fields["error"] == "hub_unreachable", response.request.url
            else:
                assert fields["code"] == dm.REFUSAL_CODE and fields["reason"] and fields["action"]
        assert bool(asked) == (mode == dm.ENTERPRISE_PG)
        assert legacy.read_bytes() == b'{"clients":{}}'
        if not late:
            assert not (hub.web / "oauth.xml").exists()


def test_reject_distinct_payload_with_reused_sequence(allowed):
    box = event_outbox.Outbox()
    _add(box)
    item, = box.pending()
    box.reject(item, "invalid")
    replacement = {**item, "data": {"different": "value"}}
    box.reject(replacement, "invalid")
    rows, _ = box._read(box.rejected)
    assert [row["data"] for row in rows] == [item["data"], replacement["data"]]
