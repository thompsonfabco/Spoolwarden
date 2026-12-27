"""Boot a separate local journal through the trusted storage extension."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
import json
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from spoolwarden import api, config, datastore_mode as dm, events, pairing, status
from spoolwarden.core import hooks, maintenance
from spoolwarden.plugins import web as web_plugin
from spoolwarden.plugins.enterprise import plugin
from spoolwarden.web.event_outbox import Outbox, Sender
from spoolwarden.web.slots import SlotError
from test_alerts_api import _one, env, phone, sm, web
from test_datastore_guard_g1 import rec


class Provider:
    backend_name = "sqlite"  # the backend the provider names
    calls = 0  # how many times the health check ran
    answer = {"backend": "sqlite", "ok": True}  # what the health check returns (or raises, if an exception)

    def __init__(self, journal):
        self.journal = journal

    def open_event_store(self):
        return self.journal

    def health_check(self):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def kit(env, sm, monkeypatch):
    pairing.make_cert("fkhost", [], env / "etc")
    config.save({"modules": {"server": True, "web": True}})
    provider = Provider(events.EventStore(env / "independent-events"))
    monkeypatch.setattr(hooks, "core_providers", hooks.CoreProviderRegistry())
    monkeypatch.setattr(plugin, "EnterpriseStorageProvider", lambda: provider)
    monkeypatch.setattr(status, "rows", lambda *a, **kw: [])
    monkeypatch.setattr(status, "hub_web_rows", lambda cfg: [])
    return provider, lambda: TestClient(api.create_app(sm=sm))


def test_storage_ownership():
    registry = hooks.CoreProviderRegistry()
    provider = Provider(None)
    with pytest.raises(PermissionError):
        registry.register_storage(provider, plugin_id="outside")
    with pytest.raises(TypeError):
        registry.register_storage(object(), plugin_id="bad", trusted=True)
    registry.register_storage(provider, plugin_id="first", trusted=True)
    for name in ("first", "second"):
        with pytest.raises(RuntimeError):
            registry.register_storage(Provider(None), plugin_id=name, trusted=True)
        assert registry.owner_of("storage") == "first" and registry.storage is provider


@pytest.mark.parametrize("enabled", [True, False])
def test_hub_selects_and_reads_history(kit, enabled):
    provider, start = kit
    local, custom = events.EventStore(), provider.journal
    now = datetime.now(timezone.utc)
    for journal, key in ((local, "ordinary"), (custom, "independent")):
        for hours, kind in [(2, "check.failed"), (1, "check.ok")]:
            journal.write(kind, {"type": "hub", "id": key, "name": key}, "hub",
                          {"text": key}, key=key, now=now - timedelta(hours=hours))
    if not enabled:
        provider.journal = None
    selected, other = (custom, local) if enabled else (local, custom)
    before = other.read(), other.chain_head()
    client = start()
    registry = hooks.get_providers()
    assert registry.is_sealed and registry.owner_of("storage") == "enterprise"
    assert registry.storage is provider and events.store().root == selected.root
    with pytest.raises(RuntimeError):
        registry.register_storage(Provider(None), plugin_id="other", trusted=True)
    reader, writer = phone(), web()
    item = _one(1, at=(now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    response = client.post("/api/events/web", headers=writer, json={"events": [item]})
    assert response.status_code == 200 and response.json()["ids"] == [3]
    reopened = start()
    assert hooks.get_providers().storage is provider
    assert events.EventStore(selected.root).get(3)["data"] == item["data"]
    feed = reopened.get("/api/events?since=2", headers=reader)
    assert feed.status_code == 200 and [row["id"] for row in feed.json()["events"]] == [3]
    view = reopened.get("/api/health", headers=reader)
    assert view.status_code == 200
    checks = {row["key"]: row for row in view.json()["checks"]}
    key, absent = ("independent", "ordinary") if enabled else ("ordinary", "independent")
    assert absent not in checks and checks[key]["now"] == "ok"
    assert [span["state"] for span in checks[key]["spans"]] == ["look"]
    assert provider.calls == 0
    assert (other.read(), other.chain_head()) == before


def test_extension_consumes_provider_health(kit, monkeypatch):
    provider, start = kit

    def probe():
        result = hooks.get_providers().storage.health_check()
        return isinstance(result, dict) and result.get("backend") == "sqlite" and result.get("ok") is True

    spec = maintenance.HealthCheck("web.provider", "Event provider", "Hub", probe)
    monkeypatch.setattr(web_plugin, "PLUGIN", replace(web_plugin.PLUGIN, health_checks=(spec,)))
    client, reader = start(), phone()

    def current():
        reply = client.get("/api/health", headers=reader)
        assert reply.status_code == 200 and "private detail" not in reply.text
        return [r["now"] for r in reply.json()["checks"] if r["key"] == "extension.web.provider"]

    good = provider.answer
    for i, answer in enumerate([good, dict(good, ok=False), dict(good, ok=1), None,
                                dict(good, backend="other"), ValueError("private detail"), good], 1):
        provider.answer = answer
        assert current() == ["ok" if answer is good else "look"]
        assert provider.calls == i
    config.save({"modules": {"server": True, "web": False}})
    assert current() == [] and provider.calls == 7


def test_invocation_authority_and_limits(kit):
    provider, start = kit
    client = start()
    reader, writer = phone(), web()
    before = provider.journal.last_id()

    def submit(headers, items):
        return client.post("/api/events/web", headers=headers, json={"events": items}).status_code

    status_code = submit(reader, [_one(1)])
    assert status_code == 403
    for items in ([_one(1, at="bad")], [_one(1, kind="spool.unknown")],
                  [_one(1, data={"nope": 1})]):
        status_code = submit(writer, items)
        assert status_code == 400
    status_code = submit(writer, [_one(1)] * 501)
    assert status_code == 413
    compact = {"kind": "spool.moved", "subject": {"type": "spool", "id": "7"}, "data": {"spool": "7"}}
    refused = client.post("/api/events/web", headers=writer, json={"events": [compact] * 501})
    assert refused.status_code == 400 and "at most 500" in refused.json()["message"]
    assert provider.journal.last_id() == before
    status_code = submit(writer, [_one(1)])
    assert status_code == 200
    device = provider.journal.get(before + 1)["actor"]["id"]
    assert pairing.revoke(device)
    status_code = submit(writer, [_one(2)])
    assert status_code == 401
    assert [e["data"]["after_location"] for e in provider.journal.read()["events"]
            if e["kind"] == "spool.moved"] == ["B1"]


def test_bad_selection_refuses_without_default_write(kit):
    provider, start = kit
    client, writer = start(), web()
    journal = provider.journal
    for backend, target in [("sqlite", object()), ("postgresql", journal), ("unknown", journal)]:
        provider.backend_name, provider.journal = backend, target
        reply = client.post("/api/events/web", headers=writer, json={"events": [_one(1)]})
        assert reply.status_code == 503 and reply.json()["reason"] == "recovery_required"
        assert events.EventStore().last_id() == journal.last_id() == 0
    provider.backend_name, provider.journal = "sqlite", journal
    assert client.post("/api/events/web", headers=writer, json={"events": [_one(1)]}).json()["ids"] == [1]


@pytest.mark.skipif(os.name == "nt", reason="Windows has fixed HOME authority")
@pytest.mark.datastore_record
@pytest.mark.parametrize("enabled", [True, False])
def test_warm_selection_seal_and_restore(rec, env, sm, monkeypatch, enabled):
    rec(dm.HOME)
    provider = Provider(events.EventStore(env / "other") if enabled else None)
    monkeypatch.setattr(hooks, "core_providers", hooks.CoreProviderRegistry())
    monkeypatch.setattr(plugin, "EnterpriseStorageProvider", lambda: provider)
    api.create_app(sm=sm)
    selected = events.store()
    assert events.write("hub.started", "hub", "hub")["id"] == 1
    seal = dm.seal_path(selected.root)
    seal.write_text("c1", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused, match=".+") as caught:
        events.write("hub.started", "hub", "hub")
    assert caught.value.reason == "sealed_source"
    seal.unlink()
    for mode, reason in [(dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "cutover_row")]:
        rec(mode)
        with pytest.raises(dm.DatastoreRefused) as caught:
            events.write("hub.started", "hub", "hub")
        assert caught.value.reason == reason
    rec(dm.HOME)
    assert events.EventStore(selected.root).last_id() == 1
    assert events.EventStore(None if enabled else env / "other").last_id() == 0
    assert events.write("hub.started", "hub", "hub")["id"] == 2


@pytest.mark.parametrize("reply", [None, [], {}, {"ok": False, "ids": [1]}, {"ok": 1, "ids": [1]},
                                    {"ok": True, "ids": []}, {"ok": True, "ids": [1, 2]},
                                    {"ok": True, "ids": [True]}, {"ok": True, "ids": [0]}])
def test_invalid_receipt_keeps_pending(env, reply):
    path = env / "outbox.xml"
    box = Outbox(path)
    box.add(**_one(1, actor=None, at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
    pending = Outbox(path).pending()
    assert len(pending) == 1

    class Reply:
        def post(self, path, body):
            return reply

    assert not Sender(box, Reply()).flush()
    assert Outbox(path).pending() == pending
    reply = {"ok": True, "ids": [7]}
    assert Sender(Outbox(path), Reply()).flush()
    assert not Outbox(path).pending()


def test_singleton_fallback_requires_acknowledgement(env):
    path = env / "pending.xml"
    box = Outbox(path)
    for i in (1, 2, 1):
        box.add(**_one(i, actor=None))
    pending = Outbox(path).pending()
    sent = []

    class Receiver:
        def post(self, path, body):
            sent.append(body["events"])
            if len(sent) == 1:
                raise SlotError("bad batch", http=400)
            if len(sent) == 2:
                return {"ok": True, "ids": [False]}
            return {"ok": True, "ids": [7, 2, 7]}

    assert not Sender(box, Receiver()).flush()
    assert len(sent) == 2 and sent[1] == sent[0][:1]
    assert Outbox(path).pending() == pending
    assert Sender(Outbox(path), Receiver()).flush()
    assert sent[2] == sent[0] and not Outbox(path).pending()


def _restart():
    from spoolwarden.inventory_client import InventoryClient
    inputs = json.load(sys.stdin)
    journal = events.EventStore(inputs["path"])
    provider = Provider(journal if inputs["enabled"] else None)
    plugin.EnterpriseStorageProvider = lambda: provider
    client = TestClient(api.create_app(sm=InventoryClient(inputs["url"])))
    assert hooks.get_providers().storage is provider
    selected = events.store()
    before = selected.last_id()
    result = client.post("/api/events/web", headers=inputs["writer"], json={"events": inputs["items"]})
    assert result.status_code == 200
    print(json.dumps([before, result.json()["ids"], selected.last_id(), journal.last_id(),
                      events.EventStore().last_id()]))


@pytest.mark.parametrize("enabled", [False, True])
def test_lost_response_after_restart(kit, spoolman_url, enabled):
    provider, start = kit
    path = provider.journal.root
    if not enabled:
        provider.journal = None
    client, writer = start(), web()
    items = [_one(1)]
    first = client.post("/api/events/web", headers=writer, json={"events": items})
    assert first.status_code == 200 and first.json()["ids"] == [1]
    # Only the original request crosses the process boundary, never the first reply.
    data = dict(path=str(path), enabled=enabled, url=spoolman_url, writer=writer, items=items)
    run = subprocess.run([sys.executable, str(Path(__file__).resolve())], text=True,
                         input=json.dumps(data), capture_output=True, timeout=40)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout.splitlines()[-1]) == [1, [1], 1, int(enabled), int(not enabled)]


class RefusingProvider(Provider):
    failure = None  # the error that the provider raises when set

    @property
    def backend_name(self):
        if self.failure == "backend":
            raise self.refused
        return "sqlite"

    def open_event_store(self):
        if self.failure == "open":
            raise self.refused
        if self.failure == "backend":
            return self.journal
        return None


def _register(monkeypatch, env):
    registry = hooks.CoreProviderRegistry()
    provider = RefusingProvider(events.EventStore(env / "different"))
    provider.refused = dm.DatastoreRefused("sealed_source", "provider", action="check this store")
    registry.register_storage(provider, plugin_id="first", trusted=True)
    registry.seal()
    monkeypatch.setattr(hooks, "core_providers", registry)
    return provider


@pytest.mark.datastore_legacy_split
@pytest.mark.parametrize("failure", ["open", "backend"])
@pytest.mark.parametrize("enterprise", [False, True])
def test_provider_refusal_forgets_warm_choice(env, monkeypatch, failure, enterprise):
    from unittest.mock import patch
    from spoolwarden import event_sink
    from spoolwarden.events import sink

    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    provider = _register(monkeypatch, env)
    monkeypatch.setattr(sink, "_USE_PG_LAST", [])
    config.save({"modules": {"server": True, "enterprise": enterprise}})
    db = config.paths().etc / "enterprise" / "database.xml"
    db.parent.mkdir(exist_ok=True)
    db.touch()
    expected = events.PgEventStore if enterprise else events.EventStore
    assert type(events.store()) is expected and sink._USE_PG_LAST == [enterprise]
    with patch.object(config, "load", side_effect=OSError("settings offline")):
        assert type(events.store()) is expected
    provider.failure = failure
    with patch.object(events, "spool_unplaced") as spool, pytest.raises(dm.DatastoreRefused) as caught:
        event_sink.StoreSink().write("hub.started", "hub", "hub")
    assert caught.value is provider.refused
    spool.assert_not_called()
    remembered = list(sink._USE_PG_LAST)
    provider.failure = None
    with patch.object(config, "load", side_effect=OSError("settings offline")):
        try:
            stale = type(events.store()).__name__
        except events.EventError:
            stale = None
    assert type(events.store()) is expected
    assert hooks.get_providers().storage is provider
    assert events.EventStore().last_id() == provider.journal.last_id() == 0
    assert (remembered, stale) == ([], None)


@pytest.mark.parametrize("late", [False, True], ids=["early", "flush"])
def test_registered_move_refusal(tmp_path, monkeypatch, spoolman_url, late):
    from unittest.mock import patch
    from spoolwarden import event_sink, webhooks
    from spoolwarden.events import sink
    from test_t02_sink_recovery import _move, _prepare

    assert dm.read_mode().mode == dm.HOME
    _, client, sid, _, _ = _prepare(False, None, tmp_path, monkeypatch, spoolman_url)
    provider = _register(monkeypatch, tmp_path)
    observed = []

    def select():
        location = client.get(f"spool/{sid}")["location"]
        observed.append(location)
        if not late or location == "Shelf B":
            raise provider.refused
        return None

    monkeypatch.setattr(provider, "open_event_store", select)
    with patch.object(events, "spool_unplaced") as spool, patch.object(webhooks, "enqueue") as send, \
            event_sink.capture() as captured, pytest.raises(dm.DatastoreRefused) as caught:
        _move(client, sid, False)
    assert caught.value is provider.refused
    current = client.get(f"spool/{sid}")["location"]
    print("registered refusal", observed, current, list(sink._USE_PG_LAST))
    assert not captured
    spool.assert_not_called()
    send.assert_not_called()
    assert events.EventStore().last_id() == provider.journal.last_id() == 0
    assert current == ("Shelf B" if late else "Rack 1")
    assert observed == (["Rack 1", "Shelf B"] if late else ["Rack 1"])
    assert not sink._USE_PG_LAST


def test_revoked_web_unit_keeps_its_outbox(kit, tmp_path):
    """P2b. The real sender and the real receive route: a revoked pairing gets 401, the item stays and nothing is
    written; pairing again delivers it once and the outbox is empty."""
    provider, start = kit
    client, journal = start(), provider.journal
    unit = {"headers": web()}
    posts = []

    class Hub:    # the web unit's channel, as `web.slots` reports the Hub's answers
        def post(self, path, body):
            reply = client.post(path, headers=unit["headers"], json=body)
            posts.append(reply.status_code)
            if reply.status_code != 200:
                raise SlotError("the Hub refused", code="unpaired", http=reply.status_code)
            return reply.json()

    def moves():
        return [e for e in journal.read()["events"] if e["kind"] == "spool.moved"]

    path = tmp_path / "web" / "events-outbox.xml"
    item = _one(1)
    Outbox(path).add(item["kind"], item["subject"], None, item["data"], item["at"])
    waiting = path.read_bytes()
    device, = (d["id"] for d in pairing.devices() if d["name"] == "web (MCP)")
    assert pairing.revoke(device)
    sender = Sender(Outbox(path), Hub())
    assert sender.flush() is False and posts == [401]
    assert path.read_bytes() == waiting and len(Outbox(path).pending()) == 1
    assert moves() == []
    unit["headers"] = web()
    assert sender.flush() is True and posts == [401, 200]
    accepted, = moves()
    assert accepted["data"]["after_location"] == "B1" and accepted["actor"]["id"] != device
    assert Outbox(path).pending() == [] and sender.flush() is True and posts == [401, 200]
    assert len(moves()) == 1


if __name__ == "__main__":
    _restart()
