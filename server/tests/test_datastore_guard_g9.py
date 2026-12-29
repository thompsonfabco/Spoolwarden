"""Reader state, settings repair and local credential boundaries."""
from contextlib import contextmanager
from functools import partial
import os

import pytest

from spoolwarden import config, local_reader, pairing, reader_config as rc, reader_tokens as rt
from spoolwarden import datastore_mode as dm
from spoolwarden.cli import context

pytestmark = pytest.mark.datastore_record  # Each case controls the authority record.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME")  # Record and seal cases.


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for name in ("etc", "state"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setenv("SPOOLWARDEN_" + name.upper(), str(folder))
    record = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    record.write_bytes(dm.render(dm.Record(dm.HOME)))
    dm.forget_cache()
    yield record
    dm.forget_cache()


def _seal(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    dm.seal_path(path).write_text("test-cutover", encoding="utf-8")


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_reader_round_trip(hub, mode):
    if mode == dm.LEGACY_SPLIT and dm.windows():
        pytest.skip("Windows uses HOME")
    hub.write_bytes(dm.render(dm.Record(mode)))
    dm.forget_cache()
    store = rt.TokenStore()
    tid, token = store.issue("desk")
    assert store.identify(token) == tid
    buffer = rt.SeenBuffer()
    buffer.note(tid, 23)
    assert rt.flush(buffer)
    assert rt.SeenStore().read()[tid]["build"] == 23
    rc.update(tid, {"hub_ip": "192.0.2.1"})
    assert rc.effective(tid)["hub_ip"] == "192.0.2.1"
    rc.queue_command(tid, "ota")
    assert rc.pending(tid)["ota_now"]
    rc.ack_command(tid, "ota")
    assert not rc.pending(tid)["ota_now"]
    rc.reset(tid)
    assert rc.effective(tid)["hub_ip"] == ""
    assert store.revoke(tid) and not store.check(token)
    assert context.write_key("fixture-value").is_file()
    assert context.remove_key()
    local_reader.write_token("fixture-value")
    assert local_reader._token() == "fixture-value"
    assert local_reader.remove_token()


@posix_only
@pytest.mark.parametrize("missing", [False, True])
def test_no_access_to_refused_stores_even_when_absent(hub, missing, caplog):
    store, seen = rt.TokenStore(), rt.SeenStore()
    cfg = rc._default_path()
    key = config.paths().etc / context.KEY_FILE
    token = config.paths().etc / local_reader.TOKEN_FILE
    if missing:
        hub.unlink()
        dm.forget_cache()
    else:
        for path in (store.path, seen.path, cfg, key, token):
            _seal(path)
    before = set(hub.parent.rglob("*"))
    for code, calls in (
        ("C17", [store.issue, lambda: store.revoke("r1"), lambda: store._write([], 1), store.list]),
        ("C18", [seen.read, lambda: seen.merge({})]),
        ("C19", [lambda: rc._write_all(cfg, {}), lambda: rc._load(cfg),
                 lambda: rc.update("r1", {"hub_ip": "192.0.2.1"}), lambda: rc.reset("r1"),
                 lambda: rc.queue_command("r1", "ota"), lambda: rc.ack_command("r1", "ota")]),
        ("S08", [context.check_key, context.remove_key, lambda: context.write_key("fixture-value")]),
        ("S09", [local_reader._token, local_reader.remove_token, lambda: local_reader.write_token("fixture-value")]),
    ):
        for call in calls:
            with pytest.raises(dm.DatastoreRefused) as caught:
                call()
            exc = caught.value
            assert code in exc.detail
            assert exc.reason == ("record_missing" if missing else "sealed_source")
            assert exc.action == dm.ACTIONS[exc.reason]
            assert "fixture-value" not in str(exc) + caplog.text
    assert set(hub.parent.rglob("*")) == before


@posix_only
def test_warm_token_and_buffered_seen_recheck(hub):
    store = rt.TokenStore()
    tid, token = store.issue()
    assert store.check(token)
    _seal(store.path)
    with pytest.raises(dm.DatastoreRefused):
        store.identify(token)
    dm.seal_path(store.path).unlink()
    buffer = rt.SeenBuffer()
    buffer.note(tid, 42)
    _seal(rt.seen_file())
    assert not rt.flush(buffer)
    assert buffer.due()[0]["build"] == 42
    dm.seal_path(rt.seen_file()).unlink()
    assert rt.flush(buffer)
    assert rt.SeenStore().read()[tid]["build"] == 42 and not buffer.due()


@posix_only
@pytest.mark.parametrize("store", ["token", "seen", "config"])
@pytest.mark.parametrize("canonical", [False, True])
def test_override_honours_both_seals(hub, store, canonical):
    path = hub.parent / "custom"
    default, read = {
        "token": (rt.token_file(), rt.TokenStore(path).list),
        "seen": (rt.seen_file(), rt.SeenStore(path).read),
        "config": (rc._default_path(), lambda: rc.effective("r1", path)),
    }[store]
    _seal(default if canonical else path)
    with pytest.raises(dm.DatastoreRefused):
        read()


@posix_only
@pytest.mark.parametrize("kind", ["token", "seen"])
def test_seal_during_lock_wait_prevents_write(hub, monkeypatch, kind):
    @contextmanager
    def delayed():
        _seal(store.path)
        yield

    if kind == "token":
        store = rt.TokenStore()
        monkeypatch.setattr(store, "_flock", delayed())
        publish = store.issue
    else:
        store = rt.SeenStore()
        monkeypatch.setattr(rt, "_seen_lock", lambda path: delayed())
        publish = partial(store.merge, {})
    with pytest.raises(dm.DatastoreRefused):
        publish()
    assert not store.path.exists()


@posix_only
@pytest.mark.parametrize("kind", ["key", "token", "repair"])
def test_late_seal_preserves_old_value_and_removes_temporary_file(hub, monkeypatch, kind):
    if kind == "repair":
        path = rc._default_path()
        path.write_text('<reader-config version="1"><reader id="r1"><setting id="hub_ip" value="999.1.2.3"/>'
                        '</reader></reader-config>', encoding="utf-8")
        monkeypatch.setattr(pairing, "give_to_state_owner", lambda tmp: _seal(path))
        publish = partial(rc.effective, "r1")
    else:
        write = context.write_key if kind == "key" else local_reader.write_token
        path = write("old-fixture")
        monkeypatch.setattr(config, "grant_web_read", lambda tmp: _seal(path))
        publish = partial(write, "new-fixture")
    before = path.read_bytes()
    with pytest.raises(dm.DatastoreRefused):
        publish()
    assert path.read_bytes() == before
    assert not list(path.parent.glob("*.tmp"))


@posix_only
@pytest.mark.parametrize("mode, reason", [(dm.MIGRATING, "migrating"), (dm.ENTERPRISE_PG, "sealed_source")])
def test_reader_interfaces_refuse_after_transition(hub, mode, reason, monkeypatch):
    store = rt.TokenStore()
    tid, token = store.issue()
    assert store.check(token)
    rc.update(tid, {"hub_ip": "192.0.2.1"})
    batch = [{"id": tid, "build": 42, "seen_at": "2025-01-01T00:00:00Z"}]
    record = (dm.Record(mode, generation=2, earlier_mode=dm.HOME) if mode == dm.MIGRATING
              else dm.Record(mode, generation=3, cutover_id="c-1", system_identifier="7311",
                             database_name="spoolwarden", epoch=1))
    hub.write_bytes(dm.render(record))
    dm.forget_cache()
    monkeypatch.setattr(local_reader, "_reachable", lambda url: pytest.fail("contacted reader"))
    before = {p: p.read_bytes() for p in hub.parent.rglob("*") if p.is_file()}
    reader_calls = (partial(store.check, token), partial(store.identify, token), partial(rt.readers, store),
                    partial(rt.record_seen, batch, store), partial(rc.effective, tid), partial(rc.listing, tid),
                    partial(rc.pending, tid))
    # in ENTERPRISE_PG the reader stores (C17, C18, C19) and keys (S08, S09; D465/D471/D473, migration 0070) are in PostgreSQL
    if mode == dm.ENTERPRISE_PG:
        from spoolwarden.enterprise.store.errors import Unreachable
        ok, text = context.check_key()
        assert ok is False and "database does not answer" in text
        with pytest.raises(Unreachable):
            local_reader._token()
        # The reader answers that it wants a token (stubbed at the network call); the token is in the database.
        monkeypatch.setattr(local_reader, "_request", lambda *a, **kw: {
            "status": "ok", "api_version": local_reader.API_SENT, "auth_required": True})
        for probe in (local_reader.health, local_reader.test):
            result = probe({"local_intake": {"url": "http://127.0.0.1:9090"}})
            assert result["ok"] is False
            assert result["error"] == "the reader's token cannot be read: the database does not answer"
    else:
        for call in (*reader_calls, context.check_key, local_reader._token):
            with pytest.raises(dm.DatastoreRefused) as refusal:
                call()
            assert refusal.value.reason == reason
        for probe in (local_reader.health, local_reader.test):
            result = probe({"local_intake": {"url": "http://127.0.0.1:9090"}})
            assert result["ok"] is False and result["code"] == dm.REFUSAL_CODE
            assert result["reason"] == reason and result["action"] == dm.ACTIONS[reason]
    assert before == {p: p.read_bytes() for p in hub.parent.rglob("*") if p.is_file()}


@posix_only
def test_config_sealed_during_lock_wait(hub, monkeypatch):
    path = rc._default_path()
    rc.update("r1", {"hub_ip": "192.0.2.1"})
    before = path.read_bytes()

    @contextmanager
    def delayed():
        _seal(path)
        yield

    monkeypatch.setattr(rc, "_lock", delayed())
    with pytest.raises(dm.DatastoreRefused) as refusal:
        rc.queue_command("r1", "ota")
    assert refusal.value.reason == "sealed_source" and "C19" in refusal.value.detail
    assert path.read_bytes() == before


@posix_only
@pytest.mark.parametrize("auth", [False, True])
@pytest.mark.parametrize("probe", [local_reader.health, local_reader.test])
def test_health_refusal_before_contact_and_after_health_reply(hub, monkeypatch, auth, probe):
    cfg = {"local_intake": {"url": "https://reader.invalid"}}
    path = local_reader.write_token("fixture-value")
    _seal(path)
    monkeypatch.setattr(local_reader, "_reachable", lambda url: pytest.fail("contacted reader"))
    monkeypatch.setattr(local_reader.station_client, "peer_fingerprint",
                        lambda *args: pytest.fail("attempted TLS handshake"))
    first = probe(cfg)
    dm.seal_path(path).unlink()
    cfg["local_intake"]["url"] = "http://127.0.0.1:9090"

    def reply(url, **kwargs):
        _seal(path)
        return {"api_version": "1.4", "auth_required": auth, "status": "ok"}

    monkeypatch.setattr(local_reader, "_request", reply)
    second = probe(cfg)
    for result in (first, second):
        assert result["ok"] is False and result["degraded"] is False
        assert result["code"] == dm.REFUSAL_CODE and result["reason"] == "sealed_source"
        assert result["action"] == dm.ACTIONS["sealed_source"]
        assert result["action"] in result["error"]
        assert str(path) not in repr(result) and "fixture-value" not in repr(result)


@posix_only
@pytest.mark.parametrize("point", ["pin_get", "pin_set", "after_fingerprint", "auth_token"])
def test_reader_probe_returns_refusals_during_tls_and_auth(hub, monkeypatch, point):
    cfg = {"local_intake": {"url": "https://reader.invalid"}}
    pins = local_reader.station_client._pins_path()
    token = local_reader.write_token("fixture-value")
    monkeypatch.setattr(local_reader, "_request", lambda *a, **kw: pytest.fail("unexpected health request"))

    def fingerprint(*args):
        assert point in ("pin_set", "after_fingerprint")
        _seal(pins if point == "pin_set" else token)
        return "ab" * 32

    monkeypatch.setattr(local_reader.station_client, "peer_fingerprint", fingerprint)
    if point == "auth_token":
        read_token = local_reader._token

        def late_token():
            _seal(token)
            return read_token()

        monkeypatch.setattr(local_reader, "_token", late_token)
        monkeypatch.setattr(local_reader, "_request", lambda *a, **kw: {
            "api_version": "1.4", "auth_required": True, "status": "ok"})
        result = local_reader.health(cfg)
    else:
        if point == "pin_get":
            _seal(pins)
        result = local_reader.test(cfg)
        assert result["https"] and result["pin"] is None
        assert not pins.exists()
    assert result["ok"] is False and result["code"] == dm.REFUSAL_CODE
    assert result["reason"] == "sealed_source" and result["action"] == dm.ACTIONS["sealed_source"]
    assert result["action"] in result["error"]
    assert str(hub.parent) not in repr(result) and "fixture-value" not in repr(result)


@pytest.mark.parametrize("auth", [False, True])
@pytest.mark.parametrize("seal_on_wait", [False, True])
def test_reader_busy_retry_rechecks_token(hub, monkeypatch, caplog, auth, seal_on_wait):
    from io import BytesIO
    from types import SimpleNamespace
    from urllib.error import HTTPError

    if seal_on_wait and dm.windows():
        pytest.skip("Windows always uses HOME")
    path = local_reader.write_token("fixture-value")
    calls = []
    url = "http://127.0.0.1:9090/v1/read"

    def send(request, timeout):
        calls.append(request.get_header("Authorization"))
        if len(calls) == 1:
            raise HTTPError(url, 503, "busy", {"Retry-After": "1"}, BytesIO(b'{"error":"busy"}'))
        return BytesIO(b'{"status":"ok"}')

    def wait(seconds):
        assert seconds == 1
        if seal_on_wait:
            _seal(path)

    monkeypatch.setattr(local_reader, "_reachable", lambda url: None)
    monkeypatch.setattr(local_reader, "_opener_for", lambda url: (SimpleNamespace(open=send), None))
    monkeypatch.setattr(local_reader, "time", SimpleNamespace(monotonic=lambda: 100, sleep=wait))
    call = partial(local_reader._request, url, body={}, auth=auth, timeout=10)
    if seal_on_wait:
        with pytest.raises(dm.DatastoreRefused) as refusal:
            call()
        assert refusal.value.reason == "sealed_source" and "S09" in refusal.value.detail
    else:
        assert call() == {"status": "ok"}
    assert calls == ["Bearer fixture-value" if auth else None] * (1 if seal_on_wait else 2)
    assert "fixture-value" not in caplog.text


@posix_only
def test_reader_listing_and_seen_route_respect_seen_seal(hub):
    store = rt.TokenStore()
    tid, _ = store.issue()
    batch = [{"id": tid, "build": 42, "seen_at": "2025-01-01T00:00:00Z"}]
    assert rt.record_seen(batch, store) == {"ok": True}
    path = rt.seen_file()
    before = path.read_bytes()
    _seal(path)
    for call in (partial(rt.readers, store), partial(rt.record_seen, batch, store)):
        with pytest.raises(dm.DatastoreRefused) as refusal:
            call()
        assert "C18" in refusal.value.detail and refusal.value.reason == "sealed_source"
    assert path.read_bytes() == before
