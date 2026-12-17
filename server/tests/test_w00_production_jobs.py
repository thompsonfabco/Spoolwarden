"""Exercise production tasks and the trusted meter reader through their registrations."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from spoolwarden import demo
from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management import sample_ingest
from importlib.util import module_from_spec
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import config
from spoolwarden.enterprise.store.repos import production_analytics
from spoolwarden.plugins.print_management import analytics_rollup, energy_meter, plugin, service, webhooks


def _registered(name):
    key = f"print_management.{name}"
    tasks = [task for task in plugin.PLUGIN.maintenance_tasks if task.key == key]
    if name == "meter_acquisition":
        from spoolwarden.hardware_readers import HardwareReader

        assert not tasks, "meter polling must have only one acquisition owner"
        readers = [reader for reader in plugin.PLUGIN.hardware_readers if reader.key == key]
        assert len(readers) == 1, f"expected one registered {key} hardware reader"
        reader = readers[0]
        assert isinstance(reader, HardwareReader)
        assert reader.metric in {spec.key for spec in plugin.PLUGIN.telemetry_metrics}
        return reader.read
    assert len(tasks) == 1, f"expected one registered {key} task"
    assert tasks[0].interval_seconds == {"webhook_delivery": 300, "analytics_rollup": 3600}[name]
    return tasks[0].run


def test_pending_webhook_delivered_after_restart_without_another_event(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(state=tmp_path))
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "webhooks")
    monkeypatch.setattr(production_analytics, "webhook_events", lambda *a, **kw: [], raising=False)
    monkeypatch.setattr(production_analytics, "webhook_authorized", lambda *a, **kw: True, raising=False)
    _task_store(monkeypatch, "production_webhook_delivery")
    # Seed the disk queue from a separate module instance. The running plugin
    # must pick it up without any in-memory notification from the producer.
    seed = module_from_spec(webhooks.__spec__)
    webhooks.__spec__.loader.exec_module(seed)
    seed.set_egress_allowlist(["hooks.example.com"])
    seed.create_subscription(owner_id="owner", url="https://hooks.example.com/job", event_kinds=["job.held"])
    delivery, = seed.enqueue_scoped_event({
        "event_kind": "job.held", "owner_id": "owner", "idempotency_key": "persisted-job",
    })
    send = Mock(return_value=204)
    drain = Mock(wraps=webhooks.deliver_pending)
    monkeypatch.setattr(webhooks, "_default_sender", send)
    monkeypatch.setattr(webhooks, "deliver_pending", drain)
    run = _registered("webhook_delivery")
    run()
    drain.assert_called_once()
    run()
    send.assert_called_once()
    assert send.call_args.args[1]["X-Spoolwarden-Delivery-Id"] == delivery["delivery_id"]
    assert not seed._load_state()["queue"]


@pytest.mark.parametrize("task", ["webhook_delivery", "meter_acquisition", "analytics_rollup"])
def test_disabled_capabilities_do_no_work(monkeypatch, task):
    monkeypatch.setattr(service, "capability_enabled", lambda *a, **kw: False)
    monkeypatch.setattr(service, "capability_configured", lambda *a, **kw: False)
    forbidden = Mock(side_effect=lambda *a, **kw: pytest.fail("disabled task performed work"))
    for module, name in (
        (webhooks, "enqueue_scoped_event"), (webhooks, "deliver_pending"),
        (energy_meter, "poll_meters"), (production_analytics, "commit_energy_intervals"),
        (analytics_rollup, "compute_report_rollup"),
    ):
        monkeypatch.setattr(module, name, forbidden)
    _registered(task)()
    forbidden.assert_not_called()


def _task_store(monkeypatch, expected):
    tx = SimpleNamespace(active=False)

    @contextmanager
    def task(name):
        assert name == expected
        assert not tx.active
        tx.active = True
        try:
            yield tx
        finally:
            tx.active = False

    def get(role):
        assert role == "service"
        return SimpleNamespace(write=SimpleNamespace(task=task))

    monkeypatch.setattr(store, "get", get)
    monkeypatch.setattr(demo, "is_on", lambda: False)
    return tx


def test_registered_webhook_consumer_queues_scoped_event_before_ack_and_drains(monkeypatch):
    tx = _task_store(monkeypatch, "production_webhook_delivery")
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "webhooks")
    event = dict(event_epoch="epoch-1", stream_sequence=42, event_id="event-42", event_kind="job.held",
                 owner_id="owner", project_key="press", pool_id="north", payload={"state": "held"})
    calls = []

    def events(transaction, limit=25):
        assert transaction is tx and tx.active
        return [event.copy()]

    def enqueue(record):
        assert all(record[key] == event[key] for key in ("owner_id", "project_key", "pool_id", "event_kind", "payload"))
        assert "event-42" in record["idempotency_key"]
        calls.append("enqueue")
        return []

    def advance(transaction, event_epoch, stream_sequence):
        assert transaction is tx and tx.active
        assert (event_epoch, stream_sequence) == ("epoch-1", 42)
        calls.append("advance")
        return True

    def deliver(**kwargs):
        assert not tx.active
        calls.append("deliver")
        return {"delivered": 0}

    monkeypatch.setattr(production_analytics, "webhook_events", events, raising=False)
    monkeypatch.setattr(production_analytics, "advance_webhook_cursor", advance, raising=False)
    monkeypatch.setattr(webhooks, "enqueue_scoped_event", enqueue)
    monkeypatch.setattr(webhooks, "deliver_pending", deliver)
    _registered("webhook_delivery")()
    assert calls == ["enqueue", "advance", "deliver"]


def test_hardware_reader_polls_bound_meter_once_and_ingests_both_quantities(monkeypatch):
    tx = _task_store(monkeypatch, "production_telemetry_ingest")
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "metering")
    meter = dict(meter_id="meter", owner_id="owner", project_key="press", pool_id="north",
                 calibration_revision="cal", binding_revision=1)
    reads = []

    def meters(transaction, limit=50):
        assert transaction is tx and tx.active
        return [dict(meter, protocol="fixture_ro", endpoint_ref="approved", enabled=True, read_only_verified=True)]

    def read_meter(ref):
        assert not tx.active
        reads.append(ref)
        return energy_meter.MeterReading(
            **meter, observed_at_utc=datetime.now(timezone.utc), unit="Wh", boot_epoch="first",
            source_sequence=1, acquisition_id="acq", counter_wh=Decimal("50"), power_w=Decimal("75"),
        )

    port = SimpleNamespace(read_meter=read_meter)
    poll = Mock(wraps=energy_meter.poll_meters)
    ingest = Mock(return_value={"outcome": "ok", "inserted": 2})
    monkeypatch.setattr(production_analytics, "acquisition_meters", meters, raising=False)
    monkeypatch.setattr(energy_meter, "configured_meter_port", lambda: (port, {"approved"}), raising=False)
    monkeypatch.setattr(energy_meter, "poll_meters", poll)
    monkeypatch.setattr(sample_ingest, "ingest_batch", ingest)
    _registered("meter_acquisition")()
    poll.assert_called_once()
    assert poll.call_args.args == (port, [("fixture_ro", "approved")])
    assert poll.call_args.kwargs["allowlist"] == {"approved"}
    assert reads == ["approved"]
    ingest.assert_called_once()
    assert {(s.source_id, s.acquisition_id, s.quantity) for s in ingest.call_args.args[0]} == {
        ("meter", "acq", "power_w"), ("meter", "acq", "energy_wh"),
    }


def test_registered_reports_commit_conserved_intervals_and_publish_scoped_rollup(monkeypatch):
    tx = _task_store(monkeypatch, "production_analytics_rollup")
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "analytics")
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    samples = [{"observed_at_utc": start + timedelta(minutes=offset), "counter_wh": wh, "quality": "valid"}
               for offset, wh in ((0, 30), (5, 42))]
    inputs = dict(
        owner_id="owner", project_key="press", scope={"pool_id": "north"}, report_kind="hourly",
        period_start=start, period_end=start + timedelta(hours=1), iana_timezone="UTC",
        attempts=[{"state": "completed", "active_s": 50}], inspections=[{"accepted": 2}],
        usage_inputs=[{"grams": 2, "cost_basis_id": "b"}], cost_snapshots={"b": {"price_per_g": 1, "currency": "USD"}},
        maintenance_events=[{"duration_s": 10}], raw_available=True, energy_intervals=[], energy_allocations=[],
        meters=[dict(meter_id="meter", owner_id="owner", calibration_revision="cal", samples=samples)],
    )

    def rollup_inputs(transaction, limit=10):
        assert transaction is tx and tx.active
        return [inputs.copy()]

    commit = Mock(return_value={"outcome": "ok", "intervals": 1, "allocations": 1})
    publish = Mock(return_value={"outcome": "ok"})
    compute = Mock(wraps=analytics_rollup.compute_report_rollup)
    monkeypatch.setattr(production_analytics, "rollup_inputs", rollup_inputs, raising=False)
    monkeypatch.setattr(production_analytics, "commit_energy_intervals", commit)
    monkeypatch.setattr(production_analytics, "publish_report", publish)
    monkeypatch.setattr(analytics_rollup, "compute_report_rollup", compute)
    _registered("analytics_rollup")()
    commit.assert_called_once()
    transaction, intervals, allocations = commit.call_args.args
    assert transaction is tx
    interval, = intervals
    assert interval["meter_id"] == "meter" and Decimal(interval["source_total_wh"]) == 12
    assert sum(Decimal(row["energy_wh"]) for row in allocations) == 12
    assert all(row["interval_id"] == interval["interval_id"] for row in allocations)
    compute.assert_called_once()
    for key in ("attempts", "inspections", "usage_inputs", "cost_snapshots", "maintenance_events"):
        assert compute.call_args.kwargs[key] == inputs[key]
    publish.assert_called_once()
    assert publish.call_args.args[0] is tx
    report = publish.call_args.kwargs
    assert (report["owner_id"], report["project_key"]) == ("owner", "press")
    assert report["metrics"]["accepted_units"] == 2
    assert Decimal(report["metrics"]["source_total_wh"]) == 12


def test_webhook_oversize_disposition_survives_page_retry(tmp_path, monkeypatch):
    tx = _task_store(monkeypatch, "production_webhook_delivery")
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(state=tmp_path))
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "webhooks")
    webhooks.set_egress_allowlist(["hooks.example.com"])
    webhooks.create_subscription(owner_id="owner", url="https://hooks.example.com/job", event_kinds=["job.held"])
    events = [dict(event_epoch="epoch", stream_sequence=i, event_id=str(i), event_kind="job.held",
                   owner_id="owner", project_key="default", pool_id="default",
                   payload={"note": "oversized-" * 2000 if i == 2 else "safe"}) for i in range(1, 4)]
    monkeypatch.setattr(production_analytics, "webhook_events", lambda *a, **kw: events, raising=False)
    monkeypatch.setattr(production_analytics, "webhook_authorized", lambda *a, **kw: True, raising=False)

    def advance(transaction, epoch, seq):
        if seq == 2:
            assert webhooks.get_dead_letter_queue("owner")["items"][0]["last_error"] == "payload_too_large"
        return True

    monkeypatch.setattr(production_analytics, "advance_webhook_cursor", advance, raising=False)
    sent = []

    def send(url, headers, body):
        assert not tx.active
        sent.append(headers["X-Spoolwarden-Idempotency-Key"])
        return 204

    monkeypatch.setattr(webhooks, "_default_sender", send)
    run = _registered("webhook_delivery")
    run()
    run()
    assert sent == ["epoch:1", "epoch:3"]
    rejection, = webhooks.get_dead_letter_queue("owner")["items"]
    assert rejection["payload_bytes"] > webhooks.MAX_PAYLOAD_BYTES
    assert "oversized-" not in webhooks._store_path().read_text(encoding="utf-8")
    with pytest.raises(webhooks.WebhookValidationError, match="payload_too_large"):
        webhooks.replay_delivery(rejection["subscription_id"], rejection["delivery_id"], "owner")


def test_two_active_bindings_preserve_one_unattributed_source_without_counting_child_twice(monkeypatch):
    _task_store(monkeypatch, "production_analytics_rollup")
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "analytics")
    start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    end = start + timedelta(hours=1)
    shared = dict(meter_id="parent", owner_id="owner", calibration_revision="cal", bindings=[
        dict(binding_id=key, revision=1, effective_from=start, effective_to=end) for key in ("a", "b")
    ], samples=[{"observed_at_utc": start + timedelta(minutes=i), "counter_wh": value}
                for i, value in ((0, 10), (5, 110))])
    child = dict(shared, meter_id="child", parent_meter_id="parent", bindings=[],
                 samples=[{"observed_at_utc": start + timedelta(minutes=i), "counter_wh": value}
                          for i, value in ((0, 10), (5, 60))])
    inputs = dict(
        owner_id="owner", project_key="press", scope={}, report_kind="production_summary",
        period_start=start, period_end=end, iana_timezone="UTC", attempts=[], inspections=[],
        usage_inputs=[], cost_snapshots={}, maintenance_events=[], raw_available=True, meters=[shared, child],
    )
    commit = Mock(return_value={"outcome": "ok"})
    publish = Mock(return_value={"outcome": "ok"})
    monkeypatch.setattr(production_analytics, "rollup_inputs", lambda *a, **kw: [inputs], raising=False)
    monkeypatch.setattr(production_analytics, "commit_energy_intervals", commit)
    monkeypatch.setattr(production_analytics, "publish_report", publish)
    _registered("analytics_rollup")()
    _, intervals, allocations = commit.call_args.args
    source, = [row for row in intervals if row["meter_id"] == "parent"]
    assert source["binding_revision"] is None and source["binding_id"] is None
    shares = [a for a in allocations if a["interval_id"] == source["interval_id"]]
    assert sum(Decimal(a["energy_wh"]) for a in shares) == 100
    assert all(a["attribution_kind"] == "unattributed" for a in shares)
    assert Decimal(publish.call_args.kwargs["metrics"]["source_total_wh"]) == 100


def test_unconfigured_meter_source_reports_unavailable(monkeypatch, caplog):
    monkeypatch.setattr(service, "capability_enabled", lambda name, **kw: name == "metering")
    monkeypatch.setattr(energy_meter, "configured_meter_port", lambda: None, raising=False)
    poll = Mock(wraps=energy_meter.poll_meters)
    monkeypatch.setattr(energy_meter, "poll_meters", poll)
    monkeypatch.setattr(sample_ingest, "ingest_batch", lambda *_: pytest.fail("no adapter supplied any samples"))
    assert _registered("meter_acquisition")() == [("metering", 0.0)]
    poll.assert_called_once()
    assert "no meter adapter" in caplog.text


def _queue_for_owners(tmp_path, monkeypatch, first_count):
    monkeypatch.setattr(config, "paths", lambda: SimpleNamespace(state=tmp_path))
    webhooks.set_egress_allowlist(["hooks.example.com"])
    for owner, count in (("first", first_count), ("second", 1)):
        webhooks.create_subscription(owner_id=owner, url=f"https://hooks.example.com/{owner}",
                                     event_kinds=["job.held"])
        for i in range(count):
            webhooks.enqueue_scoped_event({"owner_id": owner, "event_kind": "job.held",
                                           "idempotency_key": f"{owner}-{i}"})
    return datetime.now(timezone.utc).timestamp() + 1


def test_denied_owner_cannot_starve_the_next_owner(tmp_path, monkeypatch):
    now = _queue_for_owners(tmp_path, monkeypatch, 10)
    sent = []
    for tick in range(2):
        webhooks.deliver_pending(max_items=10, now=now + 300 * tick,
                                 sender=lambda url, *_: sent.append(url) or 204,
                                 authorize=lambda sub: sub["owner_id"] == "second")
    assert sent == ["https://hooks.example.com/second"]
    denied = webhooks.get_dead_letter_queue("first")["items"]
    assert len(denied) == 10 and all(row["last_error"] == "authorization_denied" for row in denied)
    assert not webhooks.get_dead_letter_queue("second")["items"]


def test_later_authorization_error_cannot_replay_an_acknowledged_delivery(tmp_path, monkeypatch):
    now = _queue_for_owners(tmp_path, monkeypatch, 1)
    sent = []

    def send(url, *_):
        sent.append(url)
        return 204

    authorize = Mock(side_effect=[True, RuntimeError("authorization unavailable")])
    with pytest.raises(RuntimeError, match="authorization unavailable"):
        webhooks.deliver_pending(sender=send, authorize=authorize, now=now)
    assert sent == ["https://hooks.example.com/first"]
    webhooks.deliver_pending(sender=send, authorize=lambda sub: True, now=now + webhooks.CLAIM_LEASE_S + 1)
    assert sent == ["https://hooks.example.com/first", "https://hooks.example.com/second"]
