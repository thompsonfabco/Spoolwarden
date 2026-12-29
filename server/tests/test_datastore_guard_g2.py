"""Audit buffering, verified drains and last-drill guards."""
from __future__ import annotations

import os
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import audit_spool as spool, drill, health
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.repos import events

pytestmark = pytest.mark.datastore_record  # Each test controls the mode record and its transitions.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME")  # Mode transition cases.


@pytest.fixture
def mode(tmp_path, monkeypatch):
    path = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    monkeypatch.setattr(spool, "spool_dir", lambda source: tmp_path / source)
    monkeypatch.setattr(spool, "_mark_service_drain_due", lambda: None)
    monkeypatch.setattr(drill, "_last_drill_path", lambda: tmp_path / "last-drill.xml")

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
    yield write
    dm.forget_cache()


def _buffer(source):
    return spool.spool_event(kind="audit.restored" if source == "root" else "hub.started",
                             severity="info", subject={"type": "hub"}, actor={"type": "hub"}, source=source)


def _snapshot(directory):
    return {p.name: p.read_bytes() for p in directory.iterdir()}


@pytest.mark.parametrize("source", ["service", "root"])
def test_buffer_without_database_and_refuse_missing_drain_target(mode, source, monkeypatch):
    monkeypatch.setattr(store, "get", lambda *_: pytest.fail("buffer attempted a database connection"))
    directory = spool.spool_dir(source)
    sid = _buffer(source)
    before = _snapshot(directory)
    assert any(str(sid) in name for name in before)
    assert spool.HEAD_FILENAME in before
    with pytest.raises(dm.DatastoreRefused):
        spool.guard_spool_drain("E10", directory, None)
    assert _snapshot(directory) == before


@posix_only
@pytest.mark.parametrize("blocked", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_transition_refuses_before_creation_or_queue_change(mode, blocked):
    mode(blocked)
    with pytest.raises(dm.DatastoreRefused):
        _buffer("root")
    assert not spool.spool_dir("root").exists()
    mode(dm.LEGACY_SPLIT)
    _buffer("service")
    directory = spool.spool_dir("service")
    before = _snapshot(directory)
    mode(blocked)
    with pytest.raises(dm.DatastoreRefused):
        _buffer("service")
    with pytest.raises(dm.DatastoreRefused):
        spool.drain(source="service")
    assert _snapshot(directory) == before


class _Cursor:
    """Exercise real target verification SQL and track owner inserts without starting a database."""

    def __init__(self, recorded, failure):
        self.recorded = recorded  # Spool IDs accepted by this test connection.
        self.failure = failure  # Simulated destination mismatch or outage.
        self.rows = []  # Pending result for the verification or owner query.
        self.verified = False  # Check that append uses the cursor which read the binding.

    def execute(self, statement, args=()):
        if "current_database()" in statement:
            if self.failure == "offline":
                raise StoreUnavailable()
            self.rows = [("wrong" if self.failure == "identity_mismatch" else "kit", True)]
        elif "FROM pg_catalog.pg_control_system()" in statement:
            self.rows = [("123",)]
        elif "FROM sw_meta.datastore_singleton" in statement:
            self.rows = [(1, "c-1", 1, 6 if self.failure == "stale_dataset" else 7)]
            self.verified = True
        elif "SELECT EXISTS" in statement:
            assert self.verified
            self.rows = [(args[0] in self.recorded,)]
        elif "FROM audit.chain_head" in statement:
            self.rows = [(0, bytes(32), datetime.now(timezone.utc))]
        elif "SELECT sha256" in statement:
            self.rows = [(bytes(32),)]
        elif "INSERT INTO audit.spool_seen" in statement:
            self.recorded.append(args[0])
        else:
            assert statement.startswith(("UPDATE audit.chain_head", "INSERT INTO audit.event")), statement
        return self

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


def _connect(monkeypatch, failure):
    recorded = []

    def append(tx, **fields):
        assert tx.cur.verified
        recorded.append(fields["spool_id"])
        return len(recorded)

    def owner():
        return SimpleNamespace(transaction=nullcontext, cursor=lambda: nullcontext(_Cursor(recorded, failure)),
                               close=lambda: None)

    def transaction(*_):
        return nullcontext(SimpleNamespace(cur=_Cursor(recorded, failure)))

    monkeypatch.setattr(store, "get", lambda *_: object())
    monkeypatch.setattr(spool, "_open_drain_tx", transaction)
    monkeypatch.setattr(events, "append_via_api", append)
    monkeypatch.setattr(health, "_open_owner_conn", owner)
    return recorded


@posix_only
@pytest.mark.parametrize("source", ["service", "root"])
@pytest.mark.parametrize("failure", ["identity_mismatch", "stale_dataset", "offline"])
def test_failed_target_preserves_queue_and_anchor_until_verified(mode, monkeypatch, source, failure):
    mode(dm.ENTERPRISE_PG)
    recorded = _connect(monkeypatch, failure)
    sid = _buffer(source)
    directory = spool.spool_dir(source)
    before = _snapshot(directory)
    with pytest.raises(StoreUnavailable if failure == "offline" else dm.DatastoreRefused) as exc:
        spool.drain(source=source)
    if failure != "offline":
        assert exc.value.reason == failure
    assert _snapshot(directory) == before
    assert not recorded

    accepted = _connect(monkeypatch, None)
    assert spool.drain(source=source) == (1, 0)
    assert spool.drain(source=source) == (0, 0)
    assert accepted == [sid]
    assert not spool._list_spool_files(directory)
    drained, spooled = spool._read_chain_head(directory)
    assert drained == spooled != spool.ZERO_HASH


@posix_only
def test_corrupt_event_not_removed_when_target_is_stale(mode, monkeypatch):
    mode(dm.ENTERPRISE_PG)
    _buffer("service")
    directory = spool.spool_dir("service")
    (directory / spool._list_spool_files(directory)[0]).write_bytes(b"<bad")
    before = _snapshot(directory)
    _connect(monkeypatch, "stale_dataset")
    with pytest.raises(dm.DatastoreRefused):
        spool.drain()
    assert _snapshot(directory) == before


@posix_only
def test_last_drill_seal_blocks_read_and_overwrite(mode):
    path = drill._last_drill_path()
    result = drill.DrillResult(ok=True, at=datetime.now(timezone.utc), duration_s=1.0,
                               failures_in_a_row=0, removed_by_never_wider={}, reason="")
    drill._save_last_result(result)
    assert drill.last_result().ok
    before = path.read_bytes()
    dm.seal_path(path).write_text("c-1", encoding="utf-8")
    for attempt in (drill.last_result, lambda: drill._save_last_result(result)):
        with pytest.raises(dm.DatastoreRefused) as exc:
            attempt()
        assert "E13a" in exc.value.detail
    assert path.read_bytes() == before


@posix_only
def test_seal_prevents_append_and_drain(mode):
    mode(dm.LEGACY_SPLIT)
    _buffer("service")
    directory = spool.spool_dir("service")
    before = _snapshot(directory)
    dm.seal_path(directory).write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused):
        _buffer("service")
    with pytest.raises(dm.DatastoreRefused):
        spool.drain()
    assert _snapshot(directory) == before


@posix_only
def test_changed_record_after_append_keeps_queue_and_anchor(mode, monkeypatch):
    mode(dm.ENTERPRISE_PG)
    _buffer("service")
    directory = spool.spool_dir("service")
    before = _snapshot(directory)
    _connect(monkeypatch, None)

    def change(tx, **fields):
        assert tx.cur.verified
        mode(dm.MIGRATING)
        return 1

    monkeypatch.setattr(events, "append_via_api", change)
    with pytest.raises(dm.DatastoreRefused):
        spool.drain()
    assert _snapshot(directory) == before


@posix_only
@pytest.mark.parametrize("blocked", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_transition_refuses_drill_before_workspace_creation(mode, monkeypatch, blocked):
    mode(blocked)
    monkeypatch.setattr(drill, "_drill_base_dir", lambda: pytest.fail("workspace reached"))
    with pytest.raises(dm.DatastoreRefused) as exc:
        drill._drill(None)
    assert exc.value.reason == ("migrating" if blocked == dm.MIGRATING else "cutover_row")


@posix_only
def test_enterprise_drill_reports_outcome_without_touching_local_cache(mode, tmp_path, monkeypatch):
    mode(dm.ENTERPRISE_PG)
    path = drill._last_drill_path()
    old = (b'<enterprise-drill version="1" ok="true" at="2026-01-01T00:00:00Z" duration_s="1.000"'
           b' failures_in_a_row="0" reason=""/>')           # a result the file reader would accept
    path.write_bytes(old)
    assert drill.last_result() is None
    workspace = tmp_path / "work"
    reported = []

    def unavailable(role):
        raise StoreUnavailable("fixture outage")

    monkeypatch.setattr(drill, "_drill_base_dir", lambda: workspace)
    monkeypatch.setattr(drill, "_stop_throwaway_cluster", lambda *a, **kw: None)
    monkeypatch.setattr(drill.restore, "default_live_conninfo", unavailable)
    monkeypatch.setattr(drill.restore, "record_drill_event", lambda **kw: reported.append(kw))
    result, restored = drill._drill(None)
    assert restored is None and not result.ok
    assert result.reason == "fixture outage" and reported[0]["reason"] == result.reason
    assert not list(workspace.iterdir())
    drill._save_last_result(result)
    assert path.read_bytes() == old



@posix_only
@pytest.mark.parametrize("source", ["service", "root"])
def test_missing_database_diagnostic_can_buffer_during_store_open(mode, monkeypatch, source):
    from contextlib import contextmanager

    mode(dm.ENTERPRISE_PG)
    directory = spool.spool_dir(source)
    original = _buffer(source)
    queued = [original]
    locked = set()

    @contextmanager
    def non_reentrant(path):
        # A real second flock from this thread would hang the test process.
        assert path not in locked, "store open recursively locked the audit spool"
        locked.add(path)
        try:
            yield
        finally:
            locked.remove(path)

    def missing_database(*_):
        queued.append(_buffer(source))
        raise StoreUnavailable("missing database.xml")

    with monkeypatch.context() as patch:
        patch.setattr(spool, "_dir_lock", non_reentrant)
        patch.setattr(store, "get", missing_database)
        with pytest.raises(StoreUnavailable, match="missing database.xml"):
            spool.drain(source=source)
    assert len(queued) == 2 and not locked
    assert len(spool._list_spool_files(directory)) == 2
    recorded = _connect(monkeypatch, None)
    assert spool.drain(source=source) == (2, 0)
    assert recorded == queued


@posix_only
@pytest.mark.parametrize("operation", ["buffer", "drain"])
def test_interrupted_anchor_update_does_not_fork_or_report_missing_events(mode, monkeypatch, operation):
    mode(dm.ENTERPRISE_PG)
    recorded = _connect(monkeypatch, None)
    directory = spool.spool_dir("service")
    first = _buffer("service")
    publish = spool._write_chain_head

    def interrupt(path, **kw):
        # The event is already published or removed, but its final anchor has not been published.
        if len(spool._list_spool_files(path)) == (2 if operation == "buffer" else 0):
            mode(dm.MIGRATING)
        return publish(path, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(spool, "_write_chain_head", interrupt)
        with pytest.raises(dm.DatastoreRefused) as exc:
            if operation == "buffer":
                _buffer("service")
            else:
                spool.drain()
        assert exc.value.reason == "migrating"

    mode(dm.ENTERPRISE_PG)
    expected = [first]
    if operation == "buffer":
        files = spool._list_spool_files(directory)
        assert len(files) == 2
        second, = (spool._parse_spool_xml((directory / name).read_bytes())["spool_id"]
                   for name in files if str(first) not in name)
        expected.append(second)
        assert not recorded
    else:
        assert recorded == [first]
        assert not spool._list_spool_files(directory)
        assert spool.drain() == (0, 0)
    expected.append(_buffer("service"))
    assert spool.drain() == (3 if operation == "buffer" else 1, 0)
    assert recorded == expected
    drained, spooled = spool._read_chain_head(directory)
    assert drained == spooled != spool.ZERO_HASH
    assert spool.drain() == (0, 0)



@posix_only
def test_archive_status_reports_no_drill_in_postgres_when_none_is_stored(mode, tmp_path, monkeypatch):
    from spoolwarden import backup_io

    mode(dm.ENTERPRISE_PG)
    sidecar = tmp_path / "manifest.xml"
    monkeypatch.setattr(drill.restore, "read_dump_manifest", lambda _: SimpleNamespace(sha256="expected", cutover_id=""))
    monkeypatch.setattr(drill, "last_result", lambda: None)
    assert backup_io.enterprise_archive_status(sidecar, "expected") == {
        "integrity": "verified", "restore": "unverified", "last_drill": None,
    }
    with pytest.raises(ValueError, match="manifest disagree"):
        backup_io.enterprise_archive_status(sidecar, "different")


@posix_only
@pytest.mark.parametrize(("blocked", "reason"), [(dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "cutover_row")])
def test_archive_status_propagates_drill_refusal_during_transition(mode, tmp_path, monkeypatch, blocked, reason):
    from spoolwarden import backup_io

    mode(blocked)
    monkeypatch.setattr(drill.restore, "read_dump_manifest", lambda _: SimpleNamespace(sha256="expected", cutover_id=""))
    with pytest.raises(dm.DatastoreRefused) as exc:
        backup_io.enterprise_archive_status(tmp_path / "manifest.xml", "expected")
    assert exc.value.reason == reason and exc.value.action


@pytest.fixture
def health_probes(monkeypatch):
    from spoolwarden.enterprise.store.health import probes

    monkeypatch.setattr(probes, "_read_database_xml", lambda: {"mode": "remote", "server": {}})
    monkeypatch.setattr(probes, "_restore_pending_file_step", lambda: None)
    monkeypatch.setattr(probes.break_glass, "is_active", lambda: False)
    monkeypatch.setattr(spool, "backlog_count", lambda **kw: 0)
    monkeypatch.setattr(spool, "refused_count", lambda **kw: 0)
    monkeypatch.setattr(probes, "_default_process", lambda: "service")
    monkeypatch.setattr(probes, "_clear_unreachable", lambda: None)
    return probes


@posix_only
@pytest.mark.parametrize("failure_at", ["get", "health"])
@pytest.mark.parametrize(("blocked", "reason"), [(dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "cutover_row")])
def test_store_refusal_has_precedence_over_drill_warning(mode, monkeypatch, health_probes, failure_at, blocked, reason):
    mode(blocked)

    def refuse():
        dm.guard_store(dm.GUARD_GENERIC, backend="postgresql")
        pytest.fail("PostgreSQL probe was allowed during a transition")

    def get_store(_):
        return refuse() if failure_at == "get" else SimpleNamespace(health=refuse)

    monkeypatch.setattr(store, "get", get_store)
    monkeypatch.setattr(health_probes, "_note_unreachable", lambda: pytest.fail("refusal counted as outage"))
    with pytest.raises(dm.DatastoreRefused) as refused:
        refuse()
    snap = health_probes._collect_health_snapshot()
    assert not snap["connected"] and snap["unreachable_since"] is None
    assert snap["store_refusal"] == dm.refusal_fields(refused.value)
    assert snap["drill_refusal"]["reason"] == reason
    row = health._row_from_snapshot(snap)
    assert row["state"] == "fail" and reason in row["text"]
    assert row["fix"] == refused.value.action
    assert health.db_panel_summary()["store_refusal"] == snap["store_refusal"]


@posix_only
@pytest.mark.parametrize(("blocked", "reason"), [(dm.MIGRATING, "migrating"), (dm.RECOVERY_REQUIRED, "cutover_row"),
                                                (dm.ENTERPRISE_PG, "sealed_source")])
def test_health_snapshot_reports_drill_refusal_separately_from_outage(mode, monkeypatch, health_probes, blocked, reason):
    probes = health_probes

    mode(blocked)
    # A stale schema would fail Checks before the optional drill warning can be shown.
    required, _ = probes._schema_requirement_safe()
    info = {"connected": True, "disk_percent": 5, "bloat_percent": 2, "pg_major": 16, "schema_version": required}
    def _unavailable(*_args, **_kwargs):
        raise StoreUnavailable("fixture outage")

    reader = SimpleNamespace(plain=_unavailable, task=_unavailable)
    monkeypatch.setattr(store, "get", lambda _: SimpleNamespace(health=lambda: info, read=reader))

    if blocked == dm.ENTERPRISE_PG:
        assert drill.last_result() is None
        snap = probes._collect_health_snapshot()
        assert snap["connected"] and snap["last_drill"] is None
        assert snap.get("drill_refusal") is None
        row = health._row_from_snapshot(snap)
        assert row["state"] == "ok"
    else:
        with pytest.raises(dm.DatastoreRefused) as refused:
            drill.last_result()
        snap = probes._collect_health_snapshot()
        assert snap["connected"] and snap["last_drill"] is None
        assert snap["drill_refusal"] == dm.refusal_fields(refused.value)
        assert snap["drill_refusal"]["reason"] == reason and snap["drill_refusal"]["action"]
        assert str(drill._last_drill_path()) not in str(snap["drill_refusal"])
        row = health._row_from_snapshot(snap)
        assert row["state"] == "warn" and reason in row["text"]
        assert row["fix"] == refused.value.action
        assert health.db_panel_summary()["drill_refusal"] == snap["drill_refusal"]

    mode(dm.LEGACY_SPLIT)
    recovered = probes._collect_health_snapshot()
    assert recovered.get("drill_refusal") is None and recovered["last_drill"] is None
    assert health._row_from_snapshot(recovered)["state"] == "ok"



@posix_only
@pytest.mark.parametrize("head", ["absent", "stale"])
def test_multiple_entries_recover_the_tail_in_chain_order(mode, monkeypatch, head):
    mode(dm.ENTERPRISE_PG)
    directory = spool.spool_dir("service")
    anchor = directory / spool.HEAD_FILENAME
    ids = []
    for hour in (3, 2, 1):  # Filename order is the reverse of the chain.
        ids.append(spool.spool_event(kind="hub.started", severity="info", subject={"type": "hub"},
                                     actor={"type": "hub"}, at=datetime(2026, 1, 1, hour, tzinfo=timezone.utc)))
        if len(ids) == 1:
            first_head = anchor.read_bytes()
    _, tail = spool._read_chain_head(directory)
    if head == "absent":
        anchor.unlink()
    else:
        anchor.write_bytes(first_head)

    recorded = _connect(monkeypatch, None)
    monkeypatch.setattr(spool, "_emit_spool_broken", lambda *a, **kw: pytest.fail(kw["reason"]))
    assert spool.drain() == (3, 0)
    assert recorded == ids
    assert spool._read_chain_head(directory) == (tail, tail)
    assert spool.drain() == (0, 0)
    ids.append(_buffer("service"))
    assert spool.drain() == (1, 0)
    assert recorded == ids


@posix_only
@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_mode_change_after_broken_event_preserves_file_and_anchor(mode, monkeypatch, damage):
    mode(dm.ENTERPRISE_PG)
    _buffer("service")
    directory = spool.spool_dir("service")
    path = directory / spool._list_spool_files(directory)[0]
    if damage == "corrupt":
        path.write_bytes(b"<bad")
    else:
        path.unlink()
    before = _snapshot(directory)
    _connect(monkeypatch, None)
    emitted = []
    emit = spool._emit_spool_broken

    def append(tx, **fields):
        assert tx.cur.verified and fields["kind"] == "audit.spool_broken"
        emitted.append(fields["data"]["reason"])
        return 1

    def transition(*args, **kw):
        target = emit(*args, **kw)
        mode(dm.MIGRATING)
        return target

    monkeypatch.setattr(events, "append_via_api", append)
    monkeypatch.setattr(spool, "_emit_spool_broken", transition)
    with pytest.raises(dm.DatastoreRefused) as exc:
        spool.drain()
    assert exc.value.reason == "migrating"
    assert len(emitted) == 1 and emitted[0].startswith("corrupt_xml:" if damage == "corrupt" else "tail_missing")
    assert _snapshot(directory) == before


@posix_only
def test_archive_status_refuses_a_sealed_last_drill_cache(mode, monkeypatch, tmp_path):
    from spoolwarden import backup_io

    mode(dm.LEGACY_SPLIT)
    dm.seal_path(drill._last_drill_path()).write_text("cutover", encoding="utf-8")
    monkeypatch.setattr(drill.restore, "read_dump_manifest", lambda _: SimpleNamespace(sha256="expected", cutover_id=""))
    with pytest.raises(dm.DatastoreRefused) as exc:
        backup_io.enterprise_archive_status(tmp_path / "manifest.xml", "expected")
    assert exc.value.reason == "sealed_source" and "E13a" in exc.value.detail


@posix_only
@pytest.mark.parametrize("metric", ["disk", "bloat"])
def test_ops_note_refusal_after_connected_probe_is_not_a_missing_metric(mode, monkeypatch, health_probes, metric):
    from spoolwarden.enterprise.store.repos import ops

    mode(dm.LEGACY_SPLIT)
    seen = []

    def connected():
        assert dm.read_mode().mode == dm.LEGACY_SPLIT
        info = {"connected": True, "disk_percent": 5, "bloat_percent": 2}
        del info[metric + "_percent"]
        return info

    def read_note(tx, name):
        seen.append(name)
        mode(dm.MIGRATING)
        dm.guard_store(dm.GUARD_GENERIC, backend="postgresql")
        pytest.fail("note read permitted during migration")

    reader = SimpleNamespace(task=lambda task: nullcontext())
    monkeypatch.setattr(store, "get", lambda _: SimpleNamespace(health=connected, read=reader))
    monkeypatch.setattr(ops, "note_get", read_note)
    monkeypatch.setattr(health_probes, "_note_unreachable", lambda: pytest.fail("refusal counted as outage"))
    snap = health_probes._collect_health_snapshot()
    assert seen == [f"db_{metric}_percent"]
    assert not snap["connected"] and snap["unreachable_since"] is None
    assert snap["store_refusal"]["reason"] == "migrating"
    row = health._row_from_snapshot(snap)
    assert row["state"] == "fail" and row["fix"] == dm.ACTIONS["migrating"]
