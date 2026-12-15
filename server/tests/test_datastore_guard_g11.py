"""G11 printer state: check the exact store on each operation and preserve a refusal across retries."""
from __future__ import annotations

import logging
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from spoolwarden import datastore_mode as dm, inventory_identity, inventory_port, work_admission
from spoolwarden.bridge import ams, calib3mf, manual, mapping, registry, slottest, snapshot
from spoolwarden.bridge.klipper import manager, manual as kmanual

pytestmark = pytest.mark.datastore_record  # These tests control the installation record.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME without seals")  # Linux authority.
SERIAL = "test-printer"  # Isolated printer directory under the temporary state root.


@pytest.fixture
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("FK_STATE", str(root))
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
