"""AT-032 streams one existing collector through two authenticated Hub subscribers."""
import asyncio
from dataclasses import replace
import time

import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.bridge.family import Printers
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.repos import production_runs, production_gateway_status
from spoolwarden.core import hooks
from spoolwarden.enterprise.store.repos.production_gateway_status import Binding
from spoolwarden.plugins.print_management.external_runs import ExternalRuns
from spoolwarden.plugins.print_management.fleet import Observation
from spoolwarden.plugins.print_management.gateway_status import StatusBroker
from test_print_management_fleet import Reports, bind
from test_print_management_ownership import _login


async def _stream(app, url, token, received):
    first = True
    done = asyncio.Event()
    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200, message["status"]
            assert dict(message["headers"]).get(b"content-type", b"").startswith(b"text/event-stream"), message["headers"]
        elif message.get("body"):
            if await received(message["body"]):
                done.set()

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": "GET", "scheme": "http", "path": url, "raw_path": url.encode(), "query_string": b"",
             "headers": [(b"authorization", ("Bearer "+token).encode())], "client": ("127.0.0.1", 2345),
             "server": ("testserver", 80), "root_path": ""}
    await asyncio.wait_for(app(scope, receive, send), timeout=12)


def test_two_http_watchers_disconnect_and_revocation(pg_store, pg_role_conn, tmp_path, monkeypatch):
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, token = _login(cur, "gateway-status", "administrator")
        foreign_id, foreign = _login(cur, "gateway-foreign", "administrator")
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    config.save({"modules": {"server": True, "enterprise": True, "printers": True, "print_management": True}})
    device = "private-backend"
    bind(monkeypatch, "bambu", device)
    provider = Reports()
    provider.report.update({"gcode_state": "RUNNING", "session": "a"*32, "percent": 37,
                            "job": "private-file", "url": "http://secret-backend", "access_code": "sensitive-code"})
    printers = Printers(bambu=provider)
    producer = ExternalRuns(printers.production_fleet)
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,"
                  "config_digest) VALUES(%s,%s,1,1,%s)", (device, uid, "a"*64))
    app = create_app(sm=object(), printers=printers)
    route = "/api/production/v1/gateway/endpoints"
    headers = {"Authorization": "Bearer "+token}
    with TestClient(app) as client:
        digest = client.post(route, headers=headers, json={"review": True, "printer_id": device}).json()["binding_digest"]
        res = client.post(route, headers=headers, json={"slug": "printer-status", "display_name": "Printer",
                          "printer_id": device, "binding_digest": digest})
        assert res.status_code == 201, res.text
        endpoint = route + "/" + res.json()["id"]
        provider.report["updated"] = time.time()
        with pg_store["service"].write.task("production_ingest") as tx:
            assert [r[0] for r in production_runs.targets(tx, "")] == [device]
            assert device in production_gateway_status.enrollments(tx, [device])
        producer.tick()
        before = provider.reads
        assert before == 1
        result = client.get(endpoint+"/status", headers=headers)
        assert result.status_code == 200, result.text
        initial = result.json()
        assert initial["progress_percent"] == 37 and initial["printer_state"] == "printing"
        assert initial["eta_seconds"] is None and initial["null_reasons"]["eta_seconds"] == "not_reported"
        assert initial["alerts"] is None and initial["null_reasons"]["alerts"] == "unsupported"
        assert initial["speed_percent"] is None and initial["slot_presence"] == [True]
        assert not any(private in result.text for private in (device, "private-file", "secret-backend", "sensitive-code"))
        assert client.get(endpoint+"/status", headers={"Authorization": "Bearer "+foreign}).status_code == 404
        events = []
        async def accept(chunk):
            if chunk.startswith(b":"):
                return False
            events.append(chunk)
            if len(events) == 2:
                assert provider.reads == before
                provider.connected = "offline"
                await asyncio.to_thread(producer.tick)
            return b"event: reset" in chunk
        async def watch_both():
            await asyncio.gather(*(_stream(app, endpoint+"/events", token, accept) for _ in range(2)))
        asyncio.run(watch_both())
        assert sum(b"event: snapshot" in chunk for chunk in events) == 2, [c.split(b"data:", 1)[0][-90:] for c in events]
        assert sum(b"event: reset" in chunk for chunk in events) == 2
        assert provider.reads == before+1
        gone = client.get(endpoint+"/status", headers=headers).json()
        assert (gone["connection_state"], gone["printer_state"], gone["progress_percent"]) == ("offline", "unknown", None)
        assert client.get(endpoint+"/events", headers=headers, params={"cursor": initial["cursor"]}).status_code == 409
        changed = client.patch(endpoint, headers=headers, json={"revision": 1, "display_name": "Revised"})
        assert changed.status_code == 200, changed.text
        assert client.head(endpoint+"/events", headers=headers, params={"cursor": gone["cursor"]}).status_code == 409
        assert client.head(endpoint+"/events", headers={"Authorization": "Bearer "+foreign},
                           params={"cursor": gone["cursor"]}).status_code == 404
        # The ordinary custom authorization-provider decision must also hold on an established stream.
        class Access:
            allowed = True  # Changed between deliveries.
            def check_api_access(self, caller, context):
                return self.allowed and caller.get("type") == "user", "forbidden"
            def check_helper_access(self, caller, op, req):
                return False, "forbidden"
        decision = Access()
        with monkeypatch.context() as scoped:
            providers = hooks.CoreProviderRegistry()
            providers.register_authorization(decision, plugin_id="test-status-access", trusted=True)
            providers.seal()
            scoped.setattr(hooks, "core_providers", providers)
            from spoolwarden.plugins.print_management import gateway_status_api
            scoped.setattr(gateway_status_api.sessions, "_is_root", lambda: False)
            permitted = []
            last_seen = []
            async def deny(chunk):
                permitted.append(chunk)
                last_seen.append(owner.execute("SELECT last_seen_at FROM auth.session WHERE user_id=%s", (uid,)).fetchone()[0])
                decision.allowed = False
                return False
            asyncio.run(_stream(app, endpoint+"/events", token, deny))
            assert len(permitted) == 1
            assert owner.execute("SELECT last_seen_at FROM auth.session WHERE user_id=%s", (uid,)).fetchone()[0] == last_seen[0]
            assert client.get(endpoint+"/status", headers=headers).status_code == 403
        delivered = []
        async def revoke(chunk):
            delivered.append(chunk)
            if len(delivered) == 1:
                owner.execute("DELETE FROM auth.session WHERE user_id=%s", (uid,))
            return False
        asyncio.run(_stream(app, endpoint+"/events", token, revoke))
        assert len(delivered) == 1 and b"event: snapshot" in delivered[0]
        # Reusing the same hardware ID and registry generation must not transfer private readings.
        provider.connected = "connected"
        provider.report.update({"updated": time.time(), "percent": 78, "temps": {"bed": {"current": 83}}})
        producer.tick()
        old_id = endpoint.rsplit("/", 1)[1]
        with owner.transaction():
            owner.execute("DELETE FROM production.gateway_endpoint WHERE endpoint_id=%s", (old_id,))
            owner.execute("DELETE FROM production.endpoint_binding WHERE endpoint_id=%s", (old_id,))
            owner.execute("UPDATE production.printer_profile SET owner_id=%s WHERE printer_id=%s", (foreign_id, device))
        other_headers = {"Authorization": "Bearer "+foreign}
        digest = client.post(route, headers=other_headers, json={"review": True, "printer_id": device}).json()["binding_digest"]
        replacement = client.post(route, headers=other_headers, json={"slug": "new-owner", "display_name": "New owner",
                                  "printer_id": device, "binding_digest": digest})
        assert replacement.status_code == 201, replacement.text
        new_status = route+"/"+replacement.json()["id"]+"/status"
        for _ in range(2):
            hidden = client.get(new_status, headers=other_headers).json()
            assert hidden["printer_state"] == "unknown" and hidden["progress_percent"] is None
            assert hidden["observed_at_utc"] is None and hidden["temperatures_c"]["bed"] is None
            producer.tick()  # The same cached provider report still predates this enrollment.
        provider.report.update({"updated": time.time(), "percent": 6, "temps": {"bed": {"current": 51}}})
        producer.tick()
        fresh = client.get(new_status, headers=other_headers).json()
        assert fresh["progress_percent"] == 6 and fresh["temperatures_c"]["bed"] == 51



def test_bounded_subscriptions_stale_gap_and_scope():
    now = [100.0]
    broker = StatusBroker(now=lambda: now[0])
    proof = (b"test", "owner")
    binding = Binding("ep", 1, "source", 1, "store", ("operator", 1), 1, None)
    obs = Observation("bambu", 1, 1, 100, 100, "online", "printing", 30, (), "a"*32)
    broker.publish("source", "store", "collector", 1, obs)
    frame = broker.snapshot(binding)
    cursor = broker.cursor(proof, binding, frame["collector_epoch"], frame["sequence"])
    now[0] = 116.0
    stale = broker.snapshot(binding)
    assert stale["stale"] and stale["printer_state"] == "unknown" and stale["progress_percent"] is None
    assert stale["sequence"] == frame["sequence"]+1 and stale["observed_at_utc"] == frame["observed_at_utc"]
    for new_proof, other in ((proof, replace(binding, revision=2)), ((b"other", "other"), binding),
                             (proof, replace(binding, scope=("new", 1))), (proof, replace(binding, endpoint="other"))):
        with pytest.raises(ValueError):
            broker.position(cursor, new_proof, other, frame)
    broker.publish("source", "store", "collector", 1, replace(obs, reported_at=116, revision=2))
    with pytest.raises(ValueError):
        broker.position(cursor, proof, binding, broker.snapshot(binding))
    for i in range(5):
        for _ in range(20):
            assert broker.reserve(str(i))
        assert not broker.reserve(str(i))
    assert not broker.reserve("extra")
    broker.release("0")
    assert broker.reserve("extra")
    broker.reset()
    assert broker.snapshot(binding)["printer_state"] == "unknown"


def test_session_heater_targets_change_once_without_refreshing_job(monkeypatch):
    from types import SimpleNamespace
    from spoolwarden import elapsed
    from spoolwarden.plugins.print_management import fleet, service

    now = [100.0]
    monkeypatch.setattr(fleet, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(elapsed, "seconds", lambda: now[0])
    monkeypatch.setattr(service, "require_capability", lambda *a, **kw: {"modules": {"klipper": True}})
    bind(monkeypatch, "klipper")
    reports = Reports()
    reports.report.update(updated=100.0, session="a" * 32)
    reader = Printers(klipper=reports).production_fleet
    broker = StatusBroker(now=lambda: now[0])
    binding = Binding("ep", 1, "fixture", 1, "store", ("operator", 1), 1, None)
    proof = (b"test", "owner")

    def publish():
        obs = reader.observe("fixture", generation=1)
        broker.publish("fixture", "store", "collector", 1, obs)
        return broker.snapshot(binding)

    def check(frame, nozzle, bed, reason="not_reported"):
        for key, value in (("nozzle_target", nozzle), ("bed_target", bed)):
            assert frame["temperatures_c"][key] == value
            name = "temperatures_c." + key
            if value is None:
                assert frame["null_reasons"][name] == reason
            else:
                assert name not in frame["null_reasons"]

    reports.report["temps"] = {"nozzle": [{"current": 0, "target": 230}], "bed": {"target": 65}}
    start = publish()
    check(start, 230, 65)
    assert start["temperatures_c"]["nozzle"] == 0
    assert start["temperatures_c"]["bed"] is None
    cursor = broker.cursor(proof, binding, start["collector_epoch"], start["sequence"])
    now[0] = 114.0
    reports.report["temps"]["nozzle"][0]["target"] = 0
    second = publish()
    check(second, 0, 65)
    assert broker.position(cursor, proof, binding, second) == 1
    assert second["sequence"] == 2 and second["age_ms"] == 14000
    assert publish() == second
    reports.report["temps"]["bed"]["target"] = None
    third = publish()
    check(third, 0, None)
    assert third["sequence"] == 3
    del reports.report["temps"]["bed"]["target"]
    assert publish() == third
    now[0] = 116.0
    stale = broker.snapshot(binding)
    check(stale, None, None, "stale")
    assert stale["sequence"] == 4 and stale["observed_at_utc"] == start["observed_at_utc"]
    assert broker.snapshot(binding) == stale

    reports.report.update(updated=116.0, session="b" * 32, temps={"bed": {"target": 50}})
    restored = publish()
    check(restored, None, 50)
    assert restored["collector_epoch"] != start["collector_epoch"]
    reports.connected = "offline"
    check(publish(), None, None, "offline")
    reports.connected = "connected"
    reports.report.update(session="c" * 32, temps={"bed": {"current": 48}})
    check(publish(), None, None)
    reports.report.update(session=None, temps={"bed": {"target": 80}})
    check(publish(), None, None)
