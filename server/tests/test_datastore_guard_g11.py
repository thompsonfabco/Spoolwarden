"""Printer state: check the exact store on each operation and preserve a refusal across retries."""
from __future__ import annotations

import logging
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from spoolwarden import datastore_mode as dm, event_sink, events, inventory_identity, inventory_port, work_admission
from spoolwarden.bridge import ams, calib3mf, manual, mapping, registry, slottest, snapshot
from spoolwarden.bridge.klipper import manager, manual as kmanual
from spoolwarden.enterprise.store.errors import Unreachable

pytestmark = pytest.mark.datastore_record  # These tests control the installation record.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME without seals")  # Linux authority.
SERIAL = "test-printer"  # Isolated printer directory under the temporary state root.


@pytest.fixture
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(root))
    record = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    dm.forget_cache()

    def set_mode(mode, **fields):
        record.write_bytes(dm.render(dm.Record(mode=mode, **fields)))
        dm.forget_cache()
        return root

    yield set_mode
    dm.forget_cache()


def _seal(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    dm.seal_path(path).write_text("cutover", encoding="utf-8")


def _detect(monkeypatch):
    # Stop immediately after the real detected.xml write, before opening a subscription.
    client = Mock()
    client.info.return_value = {"state": "ready"}
    client.db_namespaces.return_value = []
    client.webcams.side_effect = StopIteration
    family = Mock()
    family.mr_factory.return_value = client
    conn = manager._Conn(family, registry.Printer(SERIAL))
    monkeypatch.setattr(manager.detect, "detect", lambda *a: manager.detect.Detected("generic", "single", False))
    with pytest.raises(StopIteration):
        conn._setup()


def _writers(root, monkeypatch):
    printer = root / "printers" / SERIAL
    yield "S04", root / "printers.xml", lambda: registry._write({})
    yield "S04", root / "printers.json", lambda: registry._write({})
    yield "M03", printer / "slotmap.xml", lambda: ams.save_map(SERIAL, ams.SlotMap())
    yield "M04", printer / "manual-map-offered", lambda: manual.ManualMaps(None).answer_offer(SERIAL, False)
    yield "M05", printer / "mapping.xml", lambda: mapping._save_status(SERIAL, mapping._Job("job"))
    yield "M08", printer / "slottest-snapshot.xml", lambda: snapshot.save(SERIAL, "slottest", [])
    yield "M26", printer / "detected.xml", lambda: _detect(monkeypatch)
    yield "M27", printer / "slot-map.xml", lambda: kmanual.save_map(SERIAL, {})
    yield "M27", printer / "slot-map.xml", lambda: kmanual.KlipperManualMaps(Mock())._write(
        SERIAL, ["A", "B"], "A", "B", "user")


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_allowed_printer_writes_and_snapshot_lifecycle(state, monkeypatch, mode):
    root = state(mode)
    for code, path, write in _writers(root, monkeypatch):
        write()
        assert path.is_file(), code
    assert snapshot.pending(SERIAL) and snapshot.pending_serials() == [SERIAL]
    assert snapshot.load(SERIAL)["kind"] == "slottest"
    snapshot.save(SERIAL, "slottest", [{"label": "A1", "ams_id": 0, "tray_id": 0, "setting": {}}])
    snapshot.forget(SERIAL, 0, 0)
    assert not snapshot.pending(SERIAL)
    snapshot.save(SERIAL, "calibration", [])
    printer = Mock()
    printer.state.return_value = "connected"
    printer.wait_report.return_value = {}
    assert snapshot.restore(printer, SERIAL) == []
    assert not snapshot.pending(SERIAL)


@posix_only
@pytest.mark.parametrize("mode,fields,reason", [
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row", "generation": 2}, "cutover_row"),
    (dm.ENTERPRISE_PG, {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}, "sealed_source"),
])
def test_refused_mode_does_not_create_state(state, monkeypatch, mode, fields, reason):
    root = state(mode, **fields)
    for code, path, write in _writers(root, monkeypatch):
        if mode == dm.ENTERPRISE_PG and code == "S04":     # the registry is in PostgreSQL there (test_t04_6_c.py)
            continue
        if mode == dm.ENTERPRISE_PG:
            # M03/M04/M05/M08/M26/M27 moved to PostgreSQL and fail closed when database.xml is absent.
            # M05 (mapping._save_status) and M26 (manager._Conn._setup) catch OSError/Unreachable and log instead of raising.
            if code in ("M05", "M26"):
                write()
            else:
                with pytest.raises(Unreachable):
                    write()
        else:
            with pytest.raises(dm.DatastoreRefused) as caught:
                write()
            assert caught.value.reason == reason and caught.value.action, (code, path)
        assert not root.exists(), code


@posix_only
def test_each_seal_alone_stops_the_writer_and_a_retry_rechecks(state, monkeypatch):
    root = state(dm.HOME)
    for code, path, write in _writers(root, monkeypatch):
        _seal(path)
        before = {f: f.read_bytes() for f in root.rglob("*") if f.is_file()}
        with pytest.raises(dm.DatastoreRefused) as caught:
            write()
        assert caught.value.reason == "sealed_source" and code in caught.value.detail
        assert {f: f.read_bytes() for f in root.rglob("*") if f.is_file()} == before
        dm.seal_path(path).unlink()
        write()
        assert path.is_file()


@posix_only
def test_registry_rechecks_xml_after_writing_compatibility_file(state, monkeypatch):
    root = state(dm.HOME)
    write = registry._write_atomic

    def between_files(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path.name == "printers.json":
            _seal(root / "printers.xml")

    monkeypatch.setattr(registry, "_write_atomic", between_files)
    with pytest.raises(dm.DatastoreRefused, match="S04"):
        registry._write({})
    assert (root / "printers.json").exists()
    assert not (root / "printers.xml").exists()


@posix_only
@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_rename_refusal_keeps_inventory_and_intent_unchanged(state, monkeypatch, mode):
    root = state(mode)
    intent = root / "printer-slot-rename.json"
    p = registry.Printer(SERIAL, name="Before")
    inventory = Mock()
    inventory.list_spools.return_value = [{"id": 1, "location": registry._slot_prefix(p.name) + "A1"}]
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda _: inventory)
    monkeypatch.setattr(inventory_identity, "client_authority", lambda _: None)
    _seal(intent)
    with pytest.raises(dm.DatastoreRefused, match="M07"):
        registry._move_slot_locations(p, "After", {SERIAL: p}, inventory)
    inventory.update_spool.assert_not_called()
    dm.seal_path(intent).unlink()
    assert registry._move_slot_locations(p, "After", {SERIAL: p}, inventory)
    inventory.update_spool.assert_called_once()
    original = intent.read_bytes()
    _seal(intent)
    with pytest.raises(dm.DatastoreRefused, match="M07"):
        registry._write_after_slot_rename({}, True)
    assert intent.read_bytes() == original and not (root / "printers.xml").exists()
    dm.seal_path(intent).unlink()
    registry._write_after_slot_rename({}, True)
    assert not intent.exists()


@posix_only
def test_snapshot_refusal_blocks_read_rewrite_delete_and_restore(state):
    root = state(dm.HOME)
    snapshot.save(SERIAL, "slottest", [{"label": "A1", "ams_id": 0, "tray_id": 0, "setting": {}}])
    path = root / "printers" / SERIAL / "slottest-snapshot.xml"
    original = path.read_bytes()
    _seal(path)
    printer = Mock()
    for call in (lambda: snapshot.pending(SERIAL), snapshot.pending_serials, lambda: snapshot.load(SERIAL),
                 lambda: snapshot.forget(SERIAL, 0, 0), lambda: snapshot.clear(SERIAL),
                 lambda: snapshot.restore(printer, SERIAL)):
        with pytest.raises(dm.DatastoreRefused, match="M08"):
            call()
        assert path.read_bytes() == original
    assert not printer.mock_calls


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_slot_and_calibration_jobs_clear_their_snapshots(state, monkeypatch, mode):
    state(mode)
    printer = Mock()
    printer.state.return_value = "connected"
    printer.wait_report.return_value = {}
    monkeypatch.setattr(slottest, "check_idle", lambda *a: None)
    monkeypatch.setattr(ams, "printer_model", lambda _: None)
    monkeypatch.setattr(ams, "units", lambda *a: [])
    monkeypatch.setattr(slottest, "_restore", lambda m, s, res, *a: setattr(res, "restored", True))
    clear = Mock(wraps=snapshot.clear)
    monkeypatch.setattr(snapshot, "clear", clear)
    slottest.run(printer, SERIAL, lambda _: None)
    clear.assert_called_once_with(SERIAL)
    assert not snapshot.pending(SERIAL)

    monkeypatch.setattr(calib3mf, "_collect_attempt_slots", lambda *a: ([], [], {}, []))
    monkeypatch.setattr(calib3mf.ftps, "Client", MagicMock())
    monkeypatch.setattr(calib3mf, "project_for", lambda *a: None)
    monkeypatch.setattr(calib3mf, "build", lambda *a: b"")
    monkeypatch.setattr(calib3mf, "_delete", lambda *a: None)
    monkeypatch.setattr(calib3mf, "_left_loaded", lambda *a: None)
    monkeypatch.setattr(calib3mf, "_job", lambda *a, **kw: None)
    monkeypatch.setattr(calib3mf, "_check_slots", lambda m, s, sm, trays, res: setattr(res, "restored", True))
    def attempt():
        calib3mf._attempt(printer, SERIAL, ams.SlotMap(), registry.Printer(SERIAL, access_code="test", configured=True),
                          None, None, SimpleNamespace(ams_mapping2=False), [], "legacy", [], {})

    attempt()
    assert clear.call_count == 2
    assert not snapshot.pending(SERIAL)
    if not dm.windows():
        _seal(snapshot.path(SERIAL).with_suffix(".xml"))
        with pytest.raises(dm.DatastoreRefused, match="M08"):
            slottest.run(printer, SERIAL, lambda _: None)
        with pytest.raises(dm.DatastoreRefused, match="M08"):
            attempt()
        assert clear.call_count == 2
        calib3mf.ftps.Client.assert_called_once()


def test_klipper_poller_retries_a_refusal_and_resumes_once(monkeypatch, caplog):
    family = Mock(backoff=(1, 2))
    conn = manager._Conn(family, registry.Printer(SERIAL))
    monkeypatch.setattr(conn, "_setup", lambda: True)
    refusal = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    poll = Mock(side_effect=[refusal, refusal, 12])
    monkeypatch.setattr(work_admission, "request_time", poll)
    observed = Mock()
    monkeypatch.setattr(work_admission, "observe", observed)
    conn.client.query.return_value = {"print_stats": {"state": "standby"}}

    def tick(timeout):
        if poll.call_count == 3:
            conn._stop.set()
            return True
        return False

    monkeypatch.setattr(conn._again, "wait", tick)
    with caplog.at_level(logging.WARNING, logger=manager.__name__):
        conn._run()
    assert poll.call_count == 3
    conn.client.query.assert_called_once()
    observed.assert_called_once_with(SERIAL, "klipper", "standby")
    assert caplog.text.count("maintenance polling paused") == 1 and refusal.action in caplog.text
    assert caplog.text.count("maintenance polling resumed") == 1


@pytest.mark.parametrize("refuse_at,changed", [("Testing slot A1", 0), ("Testing slot A2", 1), ("Restoring slot A1", 2)])
def test_progress_refusal_stops_testing_restores_changed_slots_and_keeps_snapshot(
        state, monkeypatch, refuse_at, changed):
    state(dm.HOME)
    original = ["FFFFFFFF", "0000FFFF"]
    colours = original.copy()
    writes = []
    printer = Mock()
    printer.state.return_value = "connected"
    printer.summary.return_value = {"gcode_state": "IDLE"}
    printer.wait_report.return_value = {"gcode_state": "IDLE"}

    def slots(*args):
        return [SimpleNamespace(ams_id=0, kind="ams", slots=[
            SimpleNamespace(tray_id=i, label=f"A{i + 1}", color=c) for i, c in enumerate(colours)
        ])]

    def write(serial, ams_id, tray_id, setting, *, kind):
        colours[tray_id] = setting["tray_color"]
        writes.append((tray_id, colours[tray_id]))
        return {"result": "success"}

    printer.set_slot.side_effect = write
    monkeypatch.setattr(ams, "printer_model", lambda _: None)
    monkeypatch.setattr(ams, "units", slots)
    monkeypatch.setattr(slottest.layout, "build", lambda *a: SimpleNamespace(units=[]))
    monkeypatch.setattr(slottest, "_raw_tray", lambda report, unit, slot: {"tray_color": slot.color})
    refusal = dm.DatastoreRefused("sealed_source", "M05")

    def progress(text):
        if text.startswith(refuse_at):
            raise refusal

    with pytest.raises(dm.DatastoreRefused) as caught:
        slottest.run(printer, SERIAL, progress)
    assert caught.value is refusal
    assert [i for i, colour in writes if colour != original[i]] == list(range(changed))
    assert len(writes) == 2 * changed and colours == original
    assert [s["setting"]["tray_color"] for s in snapshot.load(SERIAL)["slots"]] == original


@posix_only
def test_warm_printer_caches_recheck_their_own_seals(state):
    root = state(dm.HOME)
    folder = root / "printers" / SERIAL
    registry._write({SERIAL: registry.Printer(SERIAL)})
    kmanual.save_map(SERIAL, {})
    family = manager.KlipperFamily(Mock(), hw_loader=lambda: SimpleNamespace(model=lambda key: key, systems={}))
    family._conns[SERIAL] = SimpleNamespace(detected=manager.detect.Detected("generic", "single", True))
    assert SERIAL in registry.load()
    assert registry._cache is not None
    assert family.verified(SERIAL) and family.model(SERIAL)[0] == "generic"
    assert family.slot_map(SERIAL) == {} and SERIAL in family._maps
    for path, code, read in (
        (root / "printers.xml", "S04", registry.load),
        (root / "printers.json", "S04", registry.load),
        (folder / "detected.xml", "M26", lambda: family.verified(SERIAL)),
        (folder / "detected.xml", "M26", lambda: family.model(SERIAL)),
        (folder / "slot-map.xml", "M27", lambda: family.slot_map(SERIAL)),
    ):
        _seal(path)
        with pytest.raises(dm.DatastoreRefused, match=code):
            read()
        dm.seal_path(path).unlink()
        read()


@posix_only
def test_registry_sealed_event_store_does_not_publish_printer(state, monkeypatch):
    root = state(dm.HOME)
    _seal(root / "events")
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink(events.EventStore(root / "events")))
    follow = Mock()
    monkeypatch.setattr(registry, "_follow_listener", follow)
    with pytest.raises(dm.DatastoreRefused, match="O01"):
        registry.add_klipper("Bench", "bench.invalid", actor="cli")
    assert not (root / "printers.xml").exists() and not (root / "printers.json").exists()
    follow.assert_not_called()


def test_registry_late_event_refusal_restores_both_files_and_cache(state, monkeypatch):
    root = state(dm.HOME)
    registry._write({SERIAL: registry.Printer(SERIAL, family="klipper", configured=True, name="Bench")})
    before = registry.load()
    original = {path: path.read_bytes() for path in (root / "printers.xml", root / "printers.json")}
    refusal = dm.DatastoreRefused("sealed_source", "O21")
    monkeypatch.setattr(event_sink, "emit", Mock(side_effect=refusal))
    follow = Mock()
    monkeypatch.setattr(registry, "_follow_listener", follow)
    with pytest.raises(dm.DatastoreRefused) as caught:
        registry.remove(SERIAL, actor="cli")
    assert caught.value is refusal
    assert {path: path.read_bytes() for path in original} == original
    assert registry.load() == before
    follow.assert_not_called()


@posix_only
def test_klipper_start_survives_sealed_registry_and_sync_recovers(state, monkeypatch, caplog):
    root = state(dm.HOME)
    _seal(root / "printers.xml")
    family = manager.KlipperFamily(Mock())
    monkeypatch.setattr(family, "_follow_start", Mock())
    thread = Mock()
    monkeypatch.setattr(manager, "threading", SimpleNamespace(Thread=thread))
    forget = Mock()
    monkeypatch.setattr(family, "_forget_twins", forget)
    ticks = iter(range(4))

    def wait(timeout):
        n = next(ticks)
        if n == 2:
            dm.seal_path(root / "printers.xml").unlink()
        return n == 3

    monkeypatch.setattr(family._stop_sync, "wait", wait)
    with caplog.at_level(logging.INFO, logger=manager.__name__):
        family.start()
        thread.return_value.start.assert_called_once()
        thread.call_args.kwargs["target"]()
    forget.assert_called_once()
    assert caplog.text.count("sealed_source") == 1
    assert dm.DatastoreRefused("sealed_source").action in caplog.text
    assert "resum" in caplog.text.lower()
    assert not any(r.exc_info for r in caplog.records)


@posix_only
@pytest.mark.parametrize("filename,code", [("mapping.xml", "M05"), ("slotmap.xml", "M03")])
def test_begin_refuses_before_acquiring_the_printer(state, monkeypatch, filename, code):
    root = state(dm.HOME)
    registry._write({SERIAL: registry.Printer(SERIAL)})
    _seal(root / "printers" / SERIAL / filename)
    take = Mock()
    monkeypatch.setattr(mapping, "_take_for_mapping", take)
    mapper = mapping.Mapper(Mock())
    with pytest.raises(dm.DatastoreRefused, match=code):
        mapper._begin(SERIAL)
    take.assert_not_called()
    assert not mapper.running(SERIAL) and SERIAL not in mapping._MAPPING_NOW


@posix_only
def test_run_preserves_first_refusal_when_final_status_is_sealed(state, monkeypatch):
    root = state(dm.HOME)
    mapper = mapping.Mapper(Mock())
    job, lock = mapping._Job("job"), Mock()
    refusal = dm.DatastoreRefused("sealed_source", "M08")
    monkeypatch.setattr(mapper, "_map", Mock(side_effect=refusal))
    _seal(root / "printers" / SERIAL / "mapping.xml")
    with pytest.raises(dm.DatastoreRefused) as caught:
        mapper._run(SERIAL, job, lock, None)
    assert caught.value is refusal
    assert job.state == "failed" and job.released.is_set()
    lock.release.assert_called_once()


def test_recover_reports_snapshot_refusal_without_traceback(state, monkeypatch, caplog):
    state(dm.HOME)
    printer, lock = Mock(), Mock()
    printer.state.return_value = "connected"
    printer.wait_report.return_value = {"gcode_state": "IDLE"}
    refusal = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    monkeypatch.setattr(mapping, "_take_for_mapping", lambda serial: lock)
    monkeypatch.setattr(mapping, "_delete_leftover_job", lambda serial: None)
    monkeypatch.setattr(slottest, "check_idle", lambda *args: None)
    monkeypatch.setattr(snapshot, "restore", Mock(side_effect=refusal))
    mapping.Mapper(printer)._recover(SERIAL, 1)
    assert refusal.reason in caplog.text and refusal.action in caplog.text
    assert not any(r.exc_info for r in caplog.records)
    lock.release.assert_called_once()


@pytest.mark.parametrize("refused", ["_check_map", "_due"])
def test_layout_retries_same_report_after_refusal(state, monkeypatch, caplog, refused):
    state(dm.HOME)
    mapper = Mock()
    mapper.in_progress.return_value = False
    watch = mapping.LayoutWatch(Mock(), mapper, settle=0, sync=True)
    report = {"ams": {"ams": []}, "gcode_state": "IDLE"}
    monkeypatch.setattr(mapping.layout, "build", lambda *args: SimpleNamespace(fingerprint=[], units=[]))
    refusal = dm.DatastoreRefused("migrating", mode=dm.MIGRATING)
    for name in ("_check_map", "_due"):
        check = Mock(side_effect=[refusal, refusal, True]) if name == refused else Mock(return_value=True)
        monkeypatch.setattr(watch, name, check)
    watch(SERIAL, report, True)
    watch(SERIAL, report, False)
    mapper.start.assert_not_called()
    assert caplog.text.count(refusal.reason) == 1 and refusal.action in caplog.text
    assert not any(r.exc_info for r in caplog.records)
    watch(SERIAL, report, False)
    mapper.start.assert_called_once_with(SERIAL, auto=True)


@posix_only
def test_final_manual_confirmation_refuses_before_map_or_session_change(state, monkeypatch):
    root = state(dm.HOME)
    maps = manual.ManualMaps(Mock())
    session = manual._Session("session", SERIAL, [{"id": "A1", "label": "A1", "ams_id": 0, "tray_id": 0}], False)
    maps._sessions[SERIAL] = session
    monkeypatch.setattr(maps, "_address", lambda *args: (0, 0))
    write = Mock()
    monkeypatch.setattr(maps, "_write", write)
    _seal(root / "printers" / SERIAL / "manual-map-offered")
    with pytest.raises(dm.DatastoreRefused, match="M04"):
        maps.confirm(SERIAL, session.id, "A1", "A1")
    write.assert_not_called()
    assert session.open and not session.answers


def test_rename_event_refusal_restores_pending_intent_and_original_name(state, monkeypatch):
    root = state(dm.HOME)
    registry._write({SERIAL: registry.Printer(SERIAL, configured=True, name="Before")})
    intent = root / "printer-slot-rename.json"
    original = {path: path.read_bytes() for path in (root / "printers.xml", root / "printers.json")}

    def prepared(*args):
        intent.write_bytes(b'{"pending":true}')
        return True

    monkeypatch.setattr(registry, "_slot_rename_lease", lambda active: nullcontext())
    monkeypatch.setattr(registry, "_prepare_slot_rename", prepared)
    monkeypatch.setattr(event_sink, "emit", Mock(side_effect=dm.DatastoreRefused("sealed_source", "O01")))
    with pytest.raises(dm.DatastoreRefused, match="O01"):
        registry.rename(SERIAL, "After", actor="cli", inventory_client=Mock())
    assert intent.read_bytes() == b'{"pending":true}'
    assert {path: path.read_bytes() for path in original} == original
    assert registry.load()[SERIAL].name == "Before"


@posix_only
def test_delete_leftover_surfaces_registry_refusal_without_opening_ftps(state, monkeypatch):
    root = state(dm.HOME)
    _seal(root / "printers.xml")
    client = Mock()
    monkeypatch.setattr(calib3mf.ftps, "Client", client)
    problems = calib3mf.delete_leftover(SERIAL)
    assert len(problems) == 1 and "sealed_source" in problems[0]
    assert dm.DatastoreRefused("sealed_source").action in problems[0]
    client.assert_not_called()
