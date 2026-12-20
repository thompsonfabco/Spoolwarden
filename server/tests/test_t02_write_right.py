"""AT03/AT04 of the storage provider. A write right revoked while the Hub runs, and a PostgreSQL outage and return."""
import os
import time
from datetime import datetime, timezone

import pytest

from test_datastore_conn import authority, bound  # noqa: F401 - Linux PostgreSQL fixtures
from spoolwarden import config, event_sink, events
from spoolwarden.core import hooks
from spoolwarden.core.plugins import bootstrap_core_providers
from spoolwarden.enterprise import store as hub_store
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store.errors import PermissionDenied, StoreUnavailable
from spoolwarden.enterprise.store.repos import events as repo
from spoolwarden.events import sink as routing

# The bound authority record is Linux-only.
pytestmark = [pytest.mark.datastore_record, pytest.mark.skipif(os.name == "nt", reason="Linux Hub authority")]
MOVE = "spool.moved"  # an ordinary event that the service writes through api.event_append
APPEND = ("api.event_append(timestamptz, text, text, text[], text[], text[],"
          " bigint, text[], text[], uuid)")  # the write right


@pytest.fixture
def kit(bound, monkeypatch):
    monkeypatch.setattr(routing, "_USE_PG_LAST", [])
    assert not routing._is_root()
    hub_store.reset_for_tests()
    yield hub_store.get("service")
    hub_store.reset_for_tests()


def _move(n, to=events):
    return to.write(MOVE, {"type": "spool", "id": str(n)}, "device", {"spool": str(n), "after_location": "Shelf B"})


def _rows(connect, kind=MOVE):
    with connect("sw_owner") as db:
        return db.execute("SELECT id, written_by FROM audit.event WHERE kind = %s ORDER BY id", (kind,)).fetchall()


def _files(root):
    """Every file under the test's folders (state, authority record, configuration) with its size and time."""
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def _nothing_in_place_of_the_event(tmp_path, before):
    assert _files(tmp_path) == before
    assert audit_spool.backlog_count() == 0 and not list((config.paths().state / "events").glob("????-??.xml"))


def test_revoked_write_right_refuses_without_a_file_and_grant_restores_it(
        kit, pg_role_conn, tmp_path, provision_audit_parent):
    provision_audit_parent()  # the audit spool could take an event here, so a fallback would be seen
    st, admin = kit, pg_role_conn("postgres", autocommit=True)
    writer, reader = st._write_connector, st._read_connector
    first = _move(1)
    assert _rows(pg_role_conn) == [(first["id"], "sw_service_w")]
    admin.execute(f"REVOKE EXECUTE ON FUNCTION {APPEND} FROM sw_service_w")
    try:
        granted = admin.execute("SELECT has_function_privilege('sw_service_w', %s, 'EXECUTE')", (APPEND,))
        assert granted.fetchone() == (False,)
        before = _files(tmp_path)
        with pytest.raises(PermissionDenied) as refused:
            _move(2)
        assert refused.value.sqlstate == "42501"
        _nothing_in_place_of_the_event(tmp_path, before)
        assert _rows(pg_role_conn) == [(first["id"], "sw_service_w")]
        # the read rights remain: the same store still reads the first event
        assert [e["id"] for e in events.store()._events_after(0, (MOVE,))] == [first["id"]]
        assert events.get(first["id"])["kind"] == MOVE
    finally:
        admin.execute(f"GRANT EXECUTE ON FUNCTION {APPEND} TO sw_service_w")
    assert hub_store.get("service") is st and st._write_connector is writer and st._read_connector is reader
    second = _move(3)
    assert second["id"] > first["id"] and _rows(pg_role_conn) == [(first["id"], "sw_service_w"),
                                                                  (second["id"], "sw_service_w")]
    # only the throttled high-water note may be new; no journal, no spool
    assert {name.rsplit("/", 1)[-1] for name in _files(tmp_path).keys() - before.keys()} <= {"db-high.xml"}
    assert audit_spool.backlog_count() == 0 and not list((config.paths().state / "events").glob("????-??.xml"))


def test_refused_events_through_the_sink_leave_no_event_file_but_a_rejection_notice(
        kit, pg_role_conn, tmp_path, provision_audit_parent, caplog):
    """The finding: for a security event the sink spools the rejection notice, never the event itself."""
    provision_audit_parent()
    sink, admin = event_sink.StoreSink(), pg_role_conn("postgres", autocommit=True)
    admin.execute(f"REVOKE EXECUTE ON FUNCTION {APPEND} FROM sw_service_w")
    try:
        before = _files(tmp_path)
        assert _move(1, sink) is None
        assert "not written to Enterprise database" in caplog.text
        _nothing_in_place_of_the_event(tmp_path, before)
        assert sink.write("auth.denied", "hub", "hub", {"method": "GET", "path": "/x"}) is None
        assert audit_spool.backlog_count(source="service") == 1 and audit_spool.backlog_count(source="root") == 0
        assert _rows(pg_role_conn, MOVE) == [] and _rows(pg_role_conn, "auth.denied") == []
    finally:
        admin.execute(f"GRANT EXECUTE ON FUNCTION {APPEND} TO sw_service_w")
    assert audit_spool.drain(source="service") == (1, 0)
    assert audit_spool.backlog_count() == 0
    assert len(_rows(pg_role_conn, "enterprise.audit_rejected")) == 1 and _rows(pg_role_conn, "auth.denied") == []


def test_outage_and_return_through_the_original_provider(
        kit, pg_cluster, pg_role_conn, tmp_path, provision_audit_parent):
    provision_audit_parent()
    st = kit

    def write(n):
        with st.write.task("maintenance") as tx:
            return repo.append_via_api(tx, at=datetime.now(timezone.utc), kind=MOVE, severity="info",
                                       subject=("spool", str(n), ""), actor=("device", "", ""), data={"spool": str(n)})

    def read():
        with st.read.task("status") as tx:
            return [row.id for row in repo.read(tx, kinds=(MOVE,))]

    writer, reader = st._write_connector, st._read_connector
    first = write(1)
    assert read() == [first]
    pg_cluster.stop(mode="fast")
    try:
        assert not pg_cluster.is_running()
        before = _files(tmp_path)
        with pytest.raises(StoreUnavailable):
            read()
        with pytest.raises(StoreUnavailable):
            write(2)
        _nothing_in_place_of_the_event(tmp_path, before)
    finally:
        pg_cluster.start()
    deadline = time.monotonic() + 30
    while True:  # the pool dials again with a short back-off
        try:
            assert read() == [first]
            break
        except StoreUnavailable:
            assert time.monotonic() < deadline, "the original provider did not return"
            time.sleep(0.2)
    second = write(3)
    assert second > first and read() == [first, second]
    assert [row[0] for row in _rows(pg_role_conn)] == [first, second]
    assert hub_store.get("service") is st and not st.closed
    assert st._write_connector is writer and st._read_connector is reader


def test_outage_through_the_selected_event_store_keeps_one_buffered_copy(
        kit, pg_cluster, pg_role_conn, tmp_path, monkeypatch, provision_audit_parent):
    """The registered provider and the event store it selects. The write is refused to its caller. Its copy waits in
    the audit buffer (the one file that ENTERPRISE_PG allows), never in the file journal, and arrives once."""
    provision_audit_parent()
    monkeypatch.setattr(hooks, "core_providers", hooks.CoreProviderRegistry())
    bootstrap_core_providers()
    provider, journal = hooks.get_providers().storage, events.store()
    assert hooks.get_providers().owner_of("storage") == "enterprise" and type(journal) is events.PgEventStore
    assert provider.health_check() == {"backend": "postgresql", "ok": True}
    first = _move(1, journal)["id"]
    pg_cluster.stop(mode="fast")
    try:
        before = _files(tmp_path)
        assert provider.health_check()["ok"] is False and provider.backend_name == "postgresql"
        with pytest.raises(StoreUnavailable):
            journal.get(first)
        assert _files(tmp_path) == before
        with pytest.raises(StoreUnavailable):
            _move(2, journal)
        assert type(events.store()) is events.PgEventStore
        added = {name for name, seen in _files(tmp_path).items() if before.get(name) != seen}
        assert added and all(name.startswith("state/enterprise/audit-spool/") for name in added), added
        assert audit_spool.backlog_count(source="service") == 1
    finally:
        pg_cluster.start()
    deadline = time.monotonic() + 30
    while not provider.health_check()["ok"]:
        assert time.monotonic() < deadline, "the original provider did not return"
        time.sleep(0.2)
    assert journal.get(first)["subject"]["id"] == "1"
    assert audit_spool.drain(source="service") == (1, 0) and audit_spool.drain(source="service") == (0, 0)
    _move(3, journal)
    assert hooks.get_providers().storage is provider and hub_store.get("service") is kit
    assert [e["subject"]["id"] for e in journal._events_after(0, (MOVE,))] == ["1", "2", "3"]
    assert not list((config.paths().state / "events").glob("????-??.xml"))
