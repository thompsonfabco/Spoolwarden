"""T06-1: the import adapters of the delivery stores. Sources are written by the file-side code; no database."""
from __future__ import annotations

import hashlib
import json
from contextlib import closing
from pathlib import Path

import pytest

from spoolwarden import share_queue, webhooks
from spoolwarden.import_adapters import core, delivery
from spoolwarden.plugins.print_management import webhooks as pm
from spoolwarden.web import push

PUSH, HOOKS, SHARE, PM = delivery.ADAPTERS  # one adapter per source, in the exported order
ENDPOINT = "https://fcm.googleapis.com/send/one"  # an address on the push allow-list
RECORD = "0123456789ab"  # an intake record id


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")


def _tree(source: core.Source) -> dict:
    """Every file under the source with its content digest and time."""
    root = source.etc.parent
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def _run(adapter: core.Adapter, source: core.Source) -> core.Result:
    """Two runs, which must agree and leave the source as it was."""
    before = _tree(source)
    first, second = core.run(adapter, source), core.run(adapter, source)
    assert first.digest == second.digest and first.refused == second.refused
    assert _tree(source) == before
    return first


def _rows(result: core.Result, table: str) -> list[dict]:
    return [row.values for row in result.rows if row.table == table]


def _subscribe(source: core.Source) -> None:
    push.Store(source.web / "push.xml").add({"endpoint": ENDPOINT, "keys": {"p256dh": "key-p", "auth": "key-a"},
                                             "lang": "de"})


def test_every_adapter_yields_nothing_without_a_source(source):
    for adapter in delivery.ADAPTERS:
        result = _run(adapter, source)
        assert result.rows == [] and result.refused == []


def test_every_code_is_covered():
    codes = [code for adapter in delivery.ADAPTERS for code in adapter.codes]
    assert codes == ["O16", "C34", "O20", "O21", "O22", "O42"]  # O18 and O19 stay files


def test_push_subscriptions(source):
    _subscribe(source)
    result = _run(PUSH, source)
    key = hashlib.sha256(ENDPOINT.encode()).hexdigest()
    row, = _rows(result, "delivery.push_subscription")
    assert (row["endpoint_sha256"], row["lang"], row["delivery"]) == (key, "de", None)
    assert row["created_at"].tzinfo is not None
    sealed, = _rows(result, "ops.sealed_secret")
    assert (sealed["store"], sealed["key"]) == ("O16", key)
    assert json.loads(sealed["secret"]) == {"endpoint": ENDPOINT, "keys": {"p256dh": "key-p", "auth": "key-a"}}
    assert result.refused == []

    path = source.web / "push.xml"
    path.write_bytes(path.read_bytes().replace(b'lang="de"', b'lang="fr"'))
    assert _run(PUSH, source).digest != result.digest


def test_push_refusals_and_the_old_file(source):
    (source.web / "push.json").write_text(json.dumps({"subs": {
        "a": {"info": {"endpoint": ENDPOINT, "keys": {"p256dh": "p", "auth": "a"}}, "created": 5},
        "b": {"info": {"endpoint": "https://example.org/x", "keys": {"p256dh": "p", "auth": "a"}}}}}), "utf-8")
    result = _run(PUSH, source)
    assert len(_rows(result, "delivery.push_subscription")) == 1
    assert [r.place for r in result.refused] == ["push.json sub 2"]

    (source.web / "push.xml").write_text("<push", "utf-8")  # once there, the old file is not read
    damaged = _run(PUSH, source)
    assert damaged.rows == [] and [r.place for r in damaged.refused] == ["push.xml"]


def test_webhook_rules_and_deliveries(source, monkeypatch):
    monkeypatch.setattr(webhooks.webhook_transport, "approve", lambda *a, **k: None)  # no DNS in a test
    made = webhooks.configure({"kinds": ["backup.failed"], "url": "https://hooks.example.com/in"})
    webhooks.enqueue({"id": 7, "at": "2026-01-02T03:04:05+00:00", "kind": "backup.failed", "data": {},
                      "subject": {"type": "hub"}, "actor": {}})
    result = _run(HOOKS, source)
    rule, = _rows(result, "delivery.webhook_rule")
    assert (rule["id"], rule["version"], rule["enabled"], rule["kinds"]) == (made["id"], 1, True, ["backup.failed"])
    assert rule["position"] == 0                                    # no event log: later events are all new
    sealed, = _rows(result, "ops.sealed_secret")
    assert (sealed["key"], sealed["secret"]) == (made["id"], made["signing_key"])
    sent, = _rows(result, "delivery.webhook_delivery")
    assert (sent["rule"], sent["event_id"], sent["state"], sent["attempts"]) == (made["id"], 7, "ready", 0)
    assert result.refused == []

    with closing(webhooks._db()) as db, db:
        db.execute("UPDATE deliveries SET attempts=1")
    assert _run(HOOKS, source).digest != result.digest

    with closing(webhooks._db()) as db, db:
        db.execute("UPDATE rules SET signing_key=''")
    refused = _run(HOOKS, source)
    assert refused.rows == [] and [r.code for r in refused.refused] == ["O20", "O21"]


def test_share_state(source):
    (source.state / delivery.HISTORY / RECORD).mkdir(parents=True)
    share_queue._write(RECORD, {"entries": {"a": "entry-1", "b": None},
                                "failed": {"reason": "no reader", "at": "2026-01-02T03:04:05+01:00"}})
    result = _run(SHARE, source)
    row, = _rows(result, "delivery.share_state")
    assert row == {"record_id": RECORD, "entries": {"a": "entry-1", "b": None}, "failed_reason": "no reader",
                   "failed_at": "2026-01-02T03:04:05+01:00"}
    assert result.refused == []

    share_queue._write(RECORD, {"entries": {"a": "entry-2"}, "failed": None})
    assert _run(SHARE, source).digest != result.digest

    folder = source.state / delivery.HISTORY / "ba9876543210"
    folder.mkdir()
    (folder / "share.xml").write_text("<share", "utf-8")
    assert [r.place for r in _run(SHARE, source).refused] == [f"{delivery.HISTORY} record ba9876543210"]


def test_print_management_webhooks(source, monkeypatch):
    monkeypatch.setattr(pm, "validate_destination_url", lambda url, allowlist=None: url)  # no DNS in a test
    pm.set_egress_allowlist(["hooks.example.com"])
    made = pm.create_subscription(owner_id="owner-1", url="https://hooks.example.com/in", event_kinds=["job.held"])
    queued, = pm.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "owner-1", "idempotency_key": "k1"})
    result = _run(PM, source)
    sub, = _rows(result, "delivery.pm_webhook_subscription")
    assert (sub["id"], sub["owner_id"], sub["revoked_at"]) == (made["id"], "owner-1", None)
    sealed, = _rows(result, "ops.sealed_secret")
    assert (sealed["store"], sealed["key"], sealed["secret"]) == ("O42", made["id"], made["signing_secret"])
    sent, = _rows(result, "delivery.pm_webhook_delivery")
    assert (sent["delivery_id"], sent["status"]) == (queued["delivery_id"], "queued")
    seen, = _rows(result, "delivery.pm_webhook_seen")
    assert seen["idempotency_key"] == f"{made['id']}:k1" and seen["seen_at"].tzinfo is not None
    assert _rows(result, "delivery.pm_webhook_egress") == [{"address": "hooks.example.com"}]
    assert result.refused == []

    pm.set_egress_allowlist(["other.example.com"])
    assert _run(PM, source).digest != result.digest

    Path(pm._key_path()).unlink()
    refused = _run(PM, source)
    assert _rows(refused, "delivery.pm_webhook_subscription") == []
    assert [r.reason for r in refused.refused] == [
        "webhooks.key is missing or unusable, so the secret cannot be opened", "its subscription is not imported"]
