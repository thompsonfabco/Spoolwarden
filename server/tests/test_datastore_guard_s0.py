"""The store guard (datastore_mode.guard_store) and the shared refusal paths that keep its
reason: API translation, the setup console's inventory wrapper, the root helper, the setup page guard, the event sink
(append and webhook enqueue), the mapping recovery at Hub start and the web unit (intake API and connector tools)."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden import datastore_mode as dm
from spoolwarden.inventory import AddFailed, AddResult

pytestmark = pytest.mark.datastore_record   # these tests write their own record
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


# ---------------------------------------------------------------- shared refusal paths

_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},                         # valid record fields per mode (tests below)
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"},
           dm.MIGRATING: {"earlier_mode": dm.HOME, "generation": 2},
           dm.RECOVERY_REQUIRED: {"reason": "cutover_row", "generation": 2}}


def _add_failed(cause):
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
    if os.name != "nt":
        rec(dm.HOME)
    assert dm.guard_store(dm.GUARD_GENERIC).mode == dm.HOME           # the generic guard: the mode alone decides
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


@posix_only
def test_a_relative_path_finds_the_seal_beside_the_real_store(rec, tmp_path, monkeypatch):
    rec(dm.HOME)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "store.db.moved-to-postgresql").write_text("sealed", encoding="utf-8")
    assert _refused(path="store.db").reason == "sealed_source"


@posix_only
def test_a_postgresql_store_under_home_names_a_command_that_works(rec):
    rec(dm.HOME)
    e = _refused(backend="postgresql")
    assert e.reason == "recovery_required" and e.action == dm.HOME_PG_ACTION and "revalidate" not in e.action


def test_the_connector_text_keeps_the_partial_spools():
    from spoolwarden.web import mcp_tools
    text = mcp_tools.error_text(_add_failed(_native_503()))
    assert text.startswith(dm.REASONS["migrating"]) and "spools already added: [7, 8]" in text


def test_the_longest_native_refusal_body_keeps_its_reason(monkeypatch, inventory_api):
    import io
    import urllib.error
    import urllib.request
    from spoolwarden.inventory_client import InventoryClient, InventoryError
    longest = max(dm.ACTIONS, key=lambda r: len(dm.ACTIONS[r]))
    fields = dm.refusal_fields(dm.DatastoreRefused(longest, mode=dm.RECOVERY_REQUIRED))
    raw = json.dumps({"error": fields["message"], **fields, "pad": "x" * 600}).encode()
    assert len(raw) > 500

    def refuse(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(raw))
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(InventoryError) as e:
        InventoryClient("http://127.0.0.1:9")._request("GET", inventory_api + "spool")
    assert dm.refusal_from(e.value).reason == longest


@posix_only
def test_a_held_block_is_refused_before_its_change(rec, monkeypatch):
    from spoolwarden import event_sink
    from spoolwarden.events import sink
    monkeypatch.setattr(sink.demo, "is_on", lambda: False)
    rec(dm.RECOVERY_REQUIRED, **_FIELDS[dm.RECOVERY_REQUIRED])
    ran = []
    with pytest.raises(dm.DatastoreRefused):
        with event_sink.held():
            ran.append(1)
    assert ran == []


@posix_only
def test_home_with_enterprise_still_selects_postgresql(rec, monkeypatch):
    """HOME keeps the module-flag rule; a PostgreSQL store opened under HOME is refused by the event store guard."""
    from spoolwarden import modules
    from spoolwarden.events import sink
    monkeypatch.setattr(sink.demo, "is_on", lambda: False)
    monkeypatch.setattr(sink.config, "load", lambda: {})
    monkeypatch.setattr(modules, "enabled", lambda cfg: {"enterprise"})
    rec(dm.HOME)
    assert sink._use_pg() is True


@posix_only
@pytest.mark.parametrize("configured", [False, True])
def test_a_home_event_waits_in_the_spool_only_while_there_is_no_database(rec, monkeypatch, configured):
    """A first install writes events before `enterprise_db`; with a database configured the refusal stands."""
    from spoolwarden.enterprise.store import audit_spool
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.events import sink

    def refused():
        raise dm.DatastoreRefused("recovery_required", "a PostgreSQL store under HOME", mode=dm.HOME)

    rec(dm.HOME)
    spooled: list[str] = []     # the event kinds handed to the spool
    monkeypatch.setattr(sink.PgEventStore, "_store", staticmethod(refused))
    monkeypatch.setattr(audit_spool, "spool_event", lambda **kw: spooled.append(kw["kind"]))
    database = config.paths().etc / "enterprise" / "database.xml"
    if configured:
        database.parent.mkdir(parents=True, exist_ok=True)
        database.write_text("<database/>", encoding="utf-8")
    event = {"at": "2026-12-21T12:00:00Z", "kind": "device.paired", "severity": "info", "data": {},
             "subject": {"type": "device", "id": "d1", "name": "web"}, "actor": {"type": "hub", "id": "", "name": ""}}
    with pytest.raises(dm.DatastoreRefused if configured else StoreUnavailable):
        sink.PgEventStore()._pg_commit(event)
    assert spooled == ([] if configured else ["device.paired"])
    if not configured:          # a spool that cannot be written (a running Hub before `enterprise_db`)
        def unwritable(**kw):
            raise OSError("no state folder")

        monkeypatch.setattr(audit_spool, "spool_event", unwritable)
        with pytest.raises(dm.DatastoreRefused):
            sink.PgEventStore()._pg_commit(event)


def _bare_add(monkeypatch, write_items):
    """add_spools with everything before the inventory write stubbed out, so `write_items` is the write."""
    from spoolwarden import modules
    from spoolwarden.events import sink
    from spoolwarden.inventory import mutations
    monkeypatch.setattr(sink.demo, "is_on", lambda: False)
    monkeypatch.setattr(sink.config, "load", lambda: {})
    monkeypatch.setattr(modules, "enabled", lambda cfg: set())
    monkeypatch.setattr(mutations, "_validate", lambda items: None)
    monkeypatch.setattr(mutations, "_used_locations", lambda sm: [])
    monkeypatch.setattr(mutations.placement, "place", lambda items, used, rules: [])
    provider = SimpleNamespace(list_vendors=lambda: [], list_filaments=lambda: [])
    monkeypatch.setattr(mutations, "inventory_provider", lambda sm: provider)
    monkeypatch.setattr(mutations, "_pinned_products", lambda placed, products: {})
    monkeypatch.setattr(mutations, "_duplicate_products", lambda sm, placed, products: {})
    monkeypatch.setattr(mutations, "_write_items", write_items)
    return mutations


@posix_only
@pytest.mark.parametrize("when", ["during_the_write", "at_the_event_flush"])
def test_an_add_stopped_by_a_refusal_keeps_its_spool_ids_through_the_api(rec, monkeypatch, when):
    """Spools are made, then the database mode refuses, either inside the write
    or when the held events are written after it; add_spools raises AddFailed with the ids, and the API answers 503
    with partial_spool_ids."""
    from spoolwarden import event_sink
    from spoolwarden.api import middleware
    rec(dm.HOME)

    def write_items(sm, placed, vendors, fils, result, dry, exact):
        result.spool_ids.extend([7, 8])
        event_sink.emit("spool.added", {"type": "spool", "id": "7", "name": "x"})
        rec(dm.RECOVERY_REQUIRED, **_FIELDS[dm.RECOVERY_REQUIRED])
        if when == "during_the_write":
            raise dm.DatastoreRefused("cutover_row", mode=dm.RECOVERY_REQUIRED)

    mutations = _bare_add(monkeypatch, write_items)
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())    # the Hub's sink: it chooses the store per write
    with pytest.raises(AddFailed) as e:
        mutations.add_spools(object(), [{}], {}, False, parents_checked=True)
    assert e.value.partial.spool_ids == [7, 8]
    assert dm.refusal_from(e.value).reason == "cutover_row"
    status, body = _json(middleware._to_response(e.value))
    assert status == 503 and body["reason"] == "cutover_row" and body["partial_spool_ids"] == [7, 8]
