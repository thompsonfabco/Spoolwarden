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
    status, body = _json(IntakeApp._handle_api_exception(None, req, e))
    assert status == 503 and body["code"] == dm.REFUSAL_CODE and body["reason"] in ("record_unreadable", "migrating")


def test_the_connector_tools_show_the_reason_and_the_action():
    from spoolwarden.web import mcp_tools
    text = mcp_tools.error_text(dm.DatastoreRefused("migrating", "/x"))
    assert text == f"{dm.REASONS['migrating']} {dm.ACTIONS['migrating']}"
    assert mcp_tools.error_text(_native_503("sealed_source")).startswith(dm.REASONS["sealed_source"])
