"""DB-01-T02 G9 reader state, settings repair and local credential boundaries."""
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
        monkeypatch.setenv("FK_" + name.upper(), str(folder))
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
