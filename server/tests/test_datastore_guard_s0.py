"""DB-01-T02 T02-5 S0: the store guard (datastore_mode.guard_store) and the shared refusal paths that keep its
reason: API translation, the setup console's inventory wrapper, the root helper, the setup page guard, the event sink
(append and webhook enqueue), the mapping recovery at Hub start and the web unit (intake API and connector tools)."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm

pytestmark = pytest.mark.datastore_record   # these tests write their own record (plan 4.9 opt-out)
posix_only = pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")  # mark


@pytest.fixture
def rec(tmp_path, monkeypatch):
    """Point the reader at a record in tmp_path; returns a writer: rec(mode, **fields)."""
    d = tmp_path / "authority"
    d.mkdir()
    path = d / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()

    def write(mode: str, **fields) -> Path:
        path.write_bytes(dm.render(dm.Record(mode=mode, **fields)))
        dm.forget_cache()
        return path
    yield write
    dm.forget_cache()


def _refused(**kw) -> dm.DatastoreRefused:
    with pytest.raises(dm.DatastoreRefused) as e:
        dm.guard_store("T01", **kw)
    return e.value


# ---------------------------------------------------------------- the guard

@posix_only
def test_home_allows_files_and_refuses_postgresql(rec, tmp_path):
    rec(dm.HOME)
    assert dm.guard_store("T01", tmp_path / "store.db", backend="sqlite").mode == dm.HOME
    assert dm.guard_store("T01", tmp_path / "x.xml").mode == dm.HOME
    e = _refused(backend="postgresql")
    assert e.reason == "recovery_required" and e.mode == dm.HOME and "T01" in e.detail


@posix_only
def test_legacy_split_allows_both(rec, tmp_path):
    rec(dm.LEGACY_SPLIT)
    for backend in dm.GUARD_BACKENDS:
        assert dm.guard_store("T01", tmp_path / "s", backend=backend).mode == dm.LEGACY_SPLIT


@posix_only
def test_enterprise_pg_allows_postgresql_only(rec, tmp_path):
    rec(dm.ENTERPRISE_PG, cutover_id="c1", system_identifier="1", database_name="d")
    assert dm.guard_store("T01", backend="postgresql").mode == dm.ENTERPRISE_PG
    for backend in ("file", "sqlite"):
        e = _refused(path=tmp_path / "s", backend=backend)
        assert e.reason == "sealed_source" and e.mode == dm.ENTERPRISE_PG and e.action == dm.ACTIONS["sealed_source"]


@posix_only
def test_migrating_refuses_everyone_but_the_lock_holder(rec, tmp_path):
    rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT, generation=2)
    e = _refused(path=tmp_path / "s")
    assert e.reason == "migrating" and e.mode == dm.MIGRATING
    lock = dm._take_lock_at(tmp_path / "authority" / dm.RECORD_NAME)
    try:
        assert dm.guard_store("T01", tmp_path / "s", holder=lock).mode == dm.MIGRATING
    finally:
        lock.release()
    assert _refused(path=tmp_path / "s", holder=lock).reason == "migrating"   # a released lock is no holder


@posix_only
@pytest.mark.parametrize("case", ["missing", "unreadable", "record_reason"])
def test_recovery_required_refuses_with_the_states_reason_and_action(rec, tmp_path, case):
    if case == "unreadable":
        rec(dm.HOME).write_bytes(b"<not-a-record/>")
        dm.forget_cache()
    elif case == "record_reason":
        rec(dm.RECOVERY_REQUIRED, reason="cutover_row", generation=2)
    e = _refused(path=tmp_path / "s", backend="sqlite")
    want = {"missing": "record_missing", "unreadable": "record_unreadable", "record_reason": "cutover_row"}[case]
    assert e.reason == want and e.mode == dm.RECOVERY_REQUIRED
    if case == "record_reason":
        assert e.action == dm.RECORD_ACTIONS["cutover_row"]
    else:
        assert e.action == dm.ACTIONS[want]


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_a_sealed_file_or_folder_store_is_refused_in_file_modes(rec, tmp_path, mode):
    rec(mode)
    store = tmp_path / "events"
    store.mkdir()
    assert dm.guard_store("O01", store).mode == mode
    dm.seal_path(store).write_text("cut-1", encoding="utf-8")
    e = _refused(path=store)
    assert e.reason == "sealed_source" and "cut-1" in e.detail and e.mode == mode
    if mode == dm.LEGACY_SPLIT:     # a seal binds the file store only, not the PostgreSQL side
        assert dm.guard_store("O01", store, backend="postgresql").mode == mode


@posix_only
def test_a_changed_record_is_seen_at_the_next_call(rec, tmp_path):
    rec(dm.HOME)
    assert dm.guard_store("T01", tmp_path / "s").mode == dm.HOME
    p = rec(dm.MIGRATING, earlier_mode=dm.HOME, generation=2)
    os.utime(p, ns=(1, 1))      # also a different mtime: the reader's cache key changes on any stat change
    assert _refused(path=tmp_path / "s").reason == "migrating"


def test_windows_reads_home_and_checks_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(dm, "windows", lambda: True)
    dm.seal_path(tmp_path / "s").write_text("x", encoding="utf-8")
    assert dm.guard_store("T01", tmp_path / "s").mode == dm.HOME


def test_an_unknown_backend_is_a_programming_error():
    with pytest.raises(ValueError, match="backend"):
        dm.guard_store("T01", backend="redis")


# ---------------------------------------------------------------- the refusal on the wire

def _native_503(reason="migrating"):
    from spoolwarden.inventory_client import InventoryError
    body = dm.refusal_fields(dm.DatastoreRefused(reason, "/var/lib/x", mode=dm.MIGRATING))
    return InventoryError("spoolman GET /spool -> 503", status=503, body=body)


def test_refusal_fields_never_carry_the_detail():
    f = dm.refusal_fields(dm.DatastoreRefused("sealed_source", "/var/lib/secret/path", mode=dm.HOME))
    assert f == {"code": dm.REFUSAL_CODE, "reason": "sealed_source", "mode": dm.HOME,
                 "action": dm.ACTIONS["sealed_source"], "message": dm.REASONS["sealed_source"]}
    assert "/var/lib" not in json.dumps(f)


def test_refusal_from_reads_a_native_503_and_nothing_else():
    from spoolwarden.inventory_client import InventoryError
    r = dm.refusal_from(_native_503())
    assert r is not None and r.reason == "migrating" and r.action == dm.ACTIONS["migrating"]
    assert dm.refusal_from(InventoryError("x", status=503, body={"message": "not ready"})) is None
    assert dm.refusal_from(InventoryError("x", status=502, body=dm.refusal_fields(r))) is None
    assert dm.refusal_from(InventoryError("x", status=503, body={"code": dm.REFUSAL_CODE, "reason": "bogus"})) is None
    assert dm.refusal_from(ValueError("x")) is None


# ---------------------------------------------------------------- the shared refusal paths

def _json(resp):
    return resp.status_code, json.loads(resp.body)


@pytest.mark.parametrize("exc", ["raised", "native"])
def test_the_api_answers_503_with_the_reason(exc):
    from spoolwarden.api import middleware
    e = dm.DatastoreRefused("sealed_source", "/x", mode=dm.HOME) if exc == "raised" else _native_503()
    status, body = _json(middleware._to_response(e))
    assert status == 503 and body["error"] == dm.REFUSAL_CODE
    assert body["reason"] == ("sealed_source" if exc == "raised" else "migrating") and body["action"]
    assert "/x" not in json.dumps(body)


def test_the_api_still_answers_502_for_another_inventory_503():
    from spoolwarden.api import middleware
    from spoolwarden.inventory_client import InventoryError
    status, body = _json(middleware._to_response(InventoryError("x", status=503, body={"message": "not ready"})))
    assert status == 502 and body["error"] == "spoolman_error"


def test_the_setup_console_passes_the_native_refusal_through_as_503():
    from spoolwarden.inventory_client import InventoryError
    from spoolwarden.setup_console import spools_tab
    r = spools_tab.inventory_refusal(_native_503())
    assert r.status == 503 and r.extra["reason"] == "migrating" and r.extra["code"] == dm.REFUSAL_CODE
    assert spools_tab.inventory_refusal(InventoryError("x", status=500)) is None


def test_the_root_helper_answers_503_with_the_reason():
    from spoolwarden.helper import server
    r = server._translate_store_error(dm.DatastoreRefused("record_missing", "/etc/x"))
    assert r.status == 503 and r.extra["reason"] == "record_missing" and r.extra["action"] == dm.ACTIONS["record_missing"]
    assert "/etc/x" not in r.message


def test_the_setup_page_guard_answers_503_with_the_reason():
    from spoolwarden.setup_page import auth_gate
    status, body = _json(auth_gate._store_error_json(dm.DatastoreRefused("migrating", "", mode=dm.MIGRATING)))
    assert status == 503 and body["reason"] == "migrating" and body["code"] == dm.REFUSAL_CODE


def test_the_event_sink_keeps_a_refusal_on_append_and_on_enqueue(monkeypatch, caplog):
    from spoolwarden import event_sink, webhooks
    monkeypatch.setattr(event_sink, "_should_audit", lambda kind: True)
    refusing = SimpleNamespace(write=lambda *a, **kw: (_ for _ in ()).throw(dm.DatastoreRefused("migrating")))
    with pytest.raises(dm.DatastoreRefused):
        event_sink._write("kit.test", None, None, {}, {}, to=refusing)
    ev = SimpleNamespace(kind="kit.test")
    writing = SimpleNamespace(write=lambda *a, **kw: ev)
    monkeypatch.setattr(webhooks, "enqueue", lambda e: (_ for _ in ()).throw(dm.DatastoreRefused("sealed_source")))
    with pytest.raises(dm.DatastoreRefused):
        event_sink._write("kit.test", None, None, {}, {}, to=writing)
    monkeypatch.setattr(webhooks, "enqueue", lambda e: (_ for _ in ()).throw(OSError("disk")))
    with caplog.at_level(logging.WARNING):
        assert event_sink._write("kit.test", None, None, {}, {}, to=writing) is ev   # other failures: a warning
    assert "disk" in caplog.text


def test_the_mapping_recovery_at_start_keeps_the_reason_and_the_hub_starts(caplog):
    from spoolwarden import __main__ as hub
    mapper = SimpleNamespace(recover_pending=lambda: (_ for _ in ()).throw(dm.DatastoreRefused("migrating")))
    with caplog.at_level(logging.WARNING):
        hub.recover_mapping(mapper)
    assert dm.REASONS["migrating"] in caplog.text and dm.ACTIONS["migrating"] in caplog.text


@pytest.mark.parametrize("exc", ["raised", "native"])
def test_the_web_intake_api_answers_503_with_the_reason(exc):
    from spoolwarden.web.intake.app import IntakeApp
    e = dm.DatastoreRefused("record_unreadable", "/etc/x") if exc == "raised" else _native_503()
    req = SimpleNamespace(url=SimpleNamespace(path="/api/reads"))
    status, body = _json(IntakeApp._handle_api_exception(IntakeApp.__new__(IntakeApp), req, e))
    assert status == 503 and body["code"] == dm.REFUSAL_CODE and body["reason"] in ("record_unreadable", "migrating")


def test_the_connector_tools_show_the_reason_and_the_action():
    from spoolwarden.web import mcp_tools
    text = mcp_tools.error_text(dm.DatastoreRefused("migrating", "/x"))
    assert text == f"{dm.REASONS['migrating']} {dm.ACTIONS['migrating']}"
    assert mcp_tools.error_text(_native_503("sealed_source")).startswith(dm.REASONS["sealed_source"])


# ---------------------------------------------------------------- S0 widening (review 242 item 1 and 2)

_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},                         # valid record fields per mode (tests below)
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
           dm.MIGRATING: {"earlier_mode": dm.HOME, "generation": 2},
           dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2}}


def _add_failed(cause):
    from spoolwarden.inventory.spoolman_client import AddFailed, AddResult
    try:
        try:
            raise cause
        except Exception as c:
            raise AddFailed(f"spoolman failed part-way: {c}", AddResult(spool_ids=[7, 8])) from c
    except AddFailed as e:
        return e


def test_a_file_store_needs_its_path_and_file_is_the_sqlite_class(rec, tmp_path):
    with pytest.raises(ValueError, match="needs its path"):
        dm.guard_store("T01")
    with pytest.raises(ValueError, match="needs its path"):
        dm.guard_store("T01", backend="sqlite")
    if os.name != "nt":
        rec(dm.HOME)
    assert dm.guard_store("T01", tmp_path / "store.xml", backend="file").mode == dm.HOME


@posix_only
def test_a_seal_that_appears_between_two_opens_refuses_the_second(rec, tmp_path):
    rec(dm.HOME)
    store = tmp_path / "store.db"
    assert dm.guard_store("O01", store).mode == dm.HOME
    dm.seal_path(store).write_text("sealed", encoding="utf-8")
    assert _refused(path=store).reason == "sealed_source"


def test_refusal_from_unwraps_an_add_that_stopped_part_way():
    from spoolwarden.inventory_client import InventoryError
    assert dm.refusal_from(_add_failed(_native_503())).reason == "migrating"
    assert dm.refusal_from(_add_failed(dm.DatastoreRefused("sealed_source"))).reason == "sealed_source"
    assert dm.refusal_from(_add_failed(InventoryError("x", status=500))) is None


@pytest.mark.parametrize("case", ["direct", "wrapped", "ordinary"])
def test_the_api_keeps_the_reason_and_the_partial_spools_before_its_502(case):
    from spoolwarden.api import middleware
    from spoolwarden.inventory_client import InventoryError
    e = {"direct": _native_503(), "wrapped": _add_failed(_native_503()),
         "ordinary": _add_failed(InventoryError("x", status=500))}[case]
    status, body = _json(middleware._to_response(e))
    if case == "ordinary":
        assert status == 502 and body.get("error") != dm.REFUSAL_CODE
    else:
        assert status == 503 and body["error"] == dm.REFUSAL_CODE and body["reason"] == "migrating"
        assert body.get("partial_spool_ids") == ([7, 8] if case == "wrapped" else None)


@pytest.mark.parametrize("case", ["direct", "wrapped", "ordinary"])
def test_the_setup_console_maps_a_wrapped_refusal_too(case):
    from spoolwarden.inventory.spoolman_client import AddFailed
    from spoolwarden.inventory_client import InventoryError
    from spoolwarden.setup_console import spools_tab
    e = {"direct": dm.DatastoreRefused("migrating"), "wrapped": _add_failed(_native_503()),
         "ordinary": _add_failed(InventoryError("x", status=500))}[case]
    r = spools_tab.inventory_refusal(e)
    if case == "ordinary":
        assert r is None and isinstance(e, AddFailed)
    else:
        assert r.status == 503 and r.extra["reason"] == "migrating"
        assert r.extra.get("partial_spool_ids") == ([7, 8] if case == "wrapped" else None)


def test_the_setup_page_keeps_the_partial_spools():
    from spoolwarden.setup_page import auth_gate
    status, body = _json(auth_gate._store_error_json(_add_failed(dm.DatastoreRefused("migrating"))))
    assert status == 503 and body["reason"] == "migrating" and body["partial_spool_ids"] == [7, 8]


def test_the_web_units_store_paths_answer_503_with_the_reason():
    from spoolwarden.web.intake.app import IntakeApp
    app = IntakeApp.__new__(IntakeApp)
    e = dm.DatastoreRefused("record_missing", "/etc/x")
    assert IntakeApp._is_store_unavailable(e)
    status, body = _json(app._db_unavailable_json(e))
    assert status == 503 and body["reason"] == "record_missing" and body["action"] == dm.ACTIONS["record_missing"]
    status, body = _json(app._db_unavailable_json(_add_failed(e)))
    assert status == 503 and body["partial_spool_ids"] == [7, 8]
    status, body = _json(app._db_unavailable_json())
    assert status == 503 and body["code"] == "ent_db_unavailable"          # the outage answer is unchanged


def test_the_web_units_page_names_the_reason():
    from spoolwarden.web import pages
    html = pages.db_unavailable({}, "", dm.refusal_fields(dm.DatastoreRefused("record_missing")))
    assert dm.REASONS["record_missing"] in html.replace("&#x27;", "'")


@posix_only
@pytest.mark.parametrize("mode", [dm.RECOVERY_REQUIRED, dm.MIGRATING])
def test_the_event_selector_refuses_and_forgets_its_last_answer(rec, mode, monkeypatch):
    from spoolwarden.events import sink
    monkeypatch.setattr(sink.demo, "is_on", lambda: False)
    rec(mode, **(_FIELDS[mode]))
    sink._USE_PG_LAST[:] = [False]
    with pytest.raises(dm.DatastoreRefused):
        sink._use_pg()
    assert sink._USE_PG_LAST == []


@posix_only
def test_the_event_selector_uses_postgresql_in_enterprise_pg_without_reading_settings(rec, monkeypatch):
    from spoolwarden.events import sink
    monkeypatch.setattr(sink.demo, "is_on", lambda: False)
    monkeypatch.setattr(sink.config, "load", lambda: (_ for _ in ()).throw(OSError("unreadable")))
    rec(dm.ENTERPRISE_PG, **_FIELDS[dm.ENTERPRISE_PG])
    assert sink._use_pg() is True


def test_an_event_store_refusal_is_not_spooled(monkeypatch):
    from spoolwarden.enterprise.store import audit_spool
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.events import sink
    spooled = []
    monkeypatch.setattr(audit_spool, "spool_event", lambda **kw: spooled.append(kw))
    err = StoreUnavailable("identity")
    err.reason = "identity_mismatch"
    st = sink.PgEventStore.__new__(sink.PgEventStore)
    monkeypatch.setattr(sink.PgEventStore, "_store", lambda self: (_ for _ in ()).throw(err))
    ev = sink.EventStore._prepare(sink.EventStore(), "spool.added", {"type": "spool", "id": "7", "name": "x"},
                                  {"type": "hub", "id": "", "name": ""}, {}, None, None, None, None)
    with pytest.raises(StoreUnavailable):
        st._pg_commit(ev)
    assert spooled == []


def test_the_checks_row_names_the_mode_refusal(monkeypatch):
    from spoolwarden import modules, status
    from spoolwarden.enterprise.store import health
    monkeypatch.setattr(modules, "enabled", lambda cfg: {"enterprise"})
    monkeypatch.setattr(health, "status_row", lambda: (_ for _ in ()).throw(dm.DatastoreRefused("migrating")))
    rows = list(status.enterprise_db_rows({}))
    assert len(rows) == 1 and rows[0].state == status.FAIL and rows[0].text == dm.REASONS["migrating"]
    assert rows[0].fix == dm.ACTIONS["migrating"] and rows[0].key == "hub.enterprise-db"


# ---------------------------------------------------------------- E10 audit spool policy

@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG])
def test_an_outage_may_buffer_in_every_running_mode(rec, tmp_path, mode):
    rec(mode, **_FIELDS[mode])
    assert dm.guard_audit_spool("E10", tmp_path / "spool").mode == mode


@posix_only
@pytest.mark.parametrize("mode", [dm.RECOVERY_REQUIRED, dm.MIGRATING])
def test_the_spool_does_not_buffer_while_refused(rec, tmp_path, mode):
    rec(mode, **(_FIELDS[mode]))
    with pytest.raises(dm.DatastoreRefused):
        dm.guard_audit_spool("E10", tmp_path / "spool")


@posix_only
def test_the_spool_drains_only_into_the_verified_bound_database(rec, tmp_path):
    rec(dm.ENTERPRISE_PG, cutover_id="c1", system_identifier="7300", database_name="sw", epoch=4)
    ok = dm.VerifiedTarget("7300", "sw", 4)
    assert dm.guard_audit_spool("E10", tmp_path / "spool", drain_to=ok).mode == dm.ENTERPRISE_PG
    for bad, reason in ((dm.VerifiedTarget("9999", "sw", 4), "identity_mismatch"),
                        (dm.VerifiedTarget("7300", "other", 4), "identity_mismatch"),
                        (dm.VerifiedTarget("7300", "sw", 3), "stale_dataset"),
                        (SimpleNamespace(system_identifier="7300", database_name="sw", epoch=4), "identity_mismatch")):
        with pytest.raises(dm.DatastoreRefused) as e:
            dm.guard_audit_spool("E10", tmp_path / "spool", drain_to=bad)
        assert e.value.reason == reason
