"""Intake stores must refuse before creating files and re-check when an operation resumes."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from spoolwarden import datastore_mode as dm, intake, intake_history as history, orders_import, share_queue
from spoolwarden.enterprise.store.errors import Unreachable

pytestmark = pytest.mark.datastore_record  # Each test controls the authority record.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows has fixed HOME and no seals")  # mode tests
RID = "abc123abc123"  # Stable destination for the save and its share queue.
ORDER = '[{"seller":"shop","material":"PLA"}]'  # One valid imported order.
SAVED = [{"values": {"material": "PLA"}, "spool_ids": [7]}]  # An already saved spool.


@pytest.fixture
def authority(tmp_path, monkeypatch):
    record = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)
    for name in ("STATE", "ETC", "FAILED_DIR"):
        monkeypatch.setenv("SPOOLWARDEN_" + name, str(tmp_path / name.lower()))
    monkeypatch.setattr(history, "keep", lambda cfg=None: 0 if cfg == {"prune": True} else 5)
    monkeypatch.setattr(share_queue, "want", lambda cfg: False)
    monkeypatch.setattr(share_queue, "INLINE", True)

    def write(mode, **fields):
        record.write_bytes(dm.render(dm.Record(mode=mode, **fields)))
        dm.forget_cache()

    write(dm.HOME)
    yield write
    dm.forget_cache()


def _seal(path):
    marker = dm.seal_path(path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("cutover", encoding="utf-8")
    return marker


def _snapshot(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def _save(monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(history.secrets, "token_hex", lambda n: RID)
        return history.record_save(SAVED, source="phone", read_id="read1")


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_intake_round_trip(authority, tmp_path, monkeypatch, mode):
    if os.name == "nt" and mode == dm.LEGACY_SPLIT:
        pytest.skip("Windows has fixed HOME")
    authority(mode)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    cap = intake.ReadCap(state / "reads.json", 2)
    ticket = cap.take()
    assert intake.reads_today(cap.path) == 1
    cap.refund(ticket)
    assert intake.reads_today(cap.path) == 0
    assert orders_import.import_orders(ORDER)["imported"] == 1
    assert orders_import.load_orders()[0]["material"] == "PLA"
    intake._keep("read1", [b"photo"], "note", None)
    assert intake.is_kept("read1")
    intake._forget("read1")
    assert not intake.is_kept("read1")
    history.stash_read("read1", [b"photo"], {})
    assert _save(monkeypatch) == RID
    assert history.photo(RID, 1) == b"photo"
    assert not history._pending("read1").exists()
    st = {"entries": {}, "failed": None}
    assert share_queue._fail(RID, st, "offline")["state"] == "not_queued"
    assert share_queue.sync(RID, {})["state"] == "none"
    assert history.prune({"prune": True}) == [RID]


@posix_only
@pytest.mark.parametrize("mode,fields,reason", [
    (dm.MIGRATING, {"earlier_mode": dm.HOME, "generation": 2}, "migrating"),
    (dm.RECOVERY_REQUIRED, {"reason": "cutover_row", "generation": 2}, "cutover_row"),
    (dm.ENTERPRISE_PG, {"cutover_id": "c1", "system_identifier": "1", "database_name": "db"}, "sealed_source"),
])
def test_no_store_or_lock_is_created(authority, tmp_path, monkeypatch, mode, fields, reason):
    authority(mode, **fields)
    cap = intake.ReadCap(tmp_path / "state" / "reads.json", 2)
    before = _snapshot(tmp_path)
    calls = (
        ("S10", cap.take),
        ("S10", lambda: cap.refund("ticket")),
        ("S10", lambda: cap._save([])),
        ("S12", lambda: orders_import.import_orders(ORDER)),
        ("S12", lambda: orders_import._save_orders_locked([])),
        ("S13_keep", lambda: intake._keep("read1", [b"x"], "", None)),
        ("S13_sweep", intake._sweep_failed),
        ("S13_forget", lambda: intake._forget("read1")),
        ("S14_stash", lambda: history.stash_read("read1", [b"x"], {})),
        ("S14", history._sweep_pending),
        ("S15_save", lambda: _save(monkeypatch)),
        ("S15", lambda: history._save({"id": RID})),
        ("S15", history.prune),
        ("O22", lambda: share_queue.sync(RID)),
        ("O22", lambda: share_queue.state(RID)),
        ("O22", lambda: share_queue._write(RID, {"entries": {}, "failed": None})),
        ("O22", lambda: share_queue._fail(RID, {}, "offline")),
    )
    for code, call in calls:
        if mode == dm.ENTERPRISE_PG:
            # S10/S12/S13/S14/S15/O22 moved to PostgreSQL and fail closed with Unreachable when database.xml is absent;
            # private file-mode helpers still refuse directly with DatastoreRefused("sealed_source").
            # ReadCap.refund acquires state/reads.lock before opening the database transaction.
            # intake._keep, intake._sweep_failed, intake._forget, history.stash_read and history.record_save catch Unreachable and return None by design.
            if code in ("S13_keep", "S13_sweep", "S13_forget", "S14_stash", "S15_save"):
                assert call() is None
            else:
                with pytest.raises((Unreachable, dm.DatastoreRefused)) as caught:
                    call()
                if isinstance(caught.value, dm.DatastoreRefused):
                    assert caught.value.reason == reason and caught.value.action
            extra = set(_snapshot(tmp_path)) - set(before)
            assert extra <= {Path("state"), Path("state/reads.lock")}
        else:
            with pytest.raises(dm.DatastoreRefused) as caught:
                call()
            assert caught.value.reason == reason and caught.value.action
            assert _snapshot(tmp_path) == before


@posix_only
def test_individual_seals_block_reads_and_writes(authority, tmp_path, monkeypatch):
    state = tmp_path / "state"
    cap = intake.ReadCap(state / "reads.json", 2)
    failed = intake._failed_dir() / "read1"
    pending = history._pending("read1")
    record = history._dir(RID)
    for code, path, operations in (
        ("S10", cap.path, [cap.take, lambda: intake.reads_today(cap.path)]),
        ("S10", cap.path.with_suffix(".xml"), [cap.take, lambda: cap.refund("ticket")]),
        ("S12", orders_import.orders_path(), [lambda: orders_import.import_orders(ORDER), orders_import.load_orders]),
        ("S13", failed, [lambda: intake._keep("read1", [b"x"], "", None), lambda: intake._forget("read1")]),
        ("S13", failed.parent, [intake._sweep_failed, lambda: intake.is_kept("read1")]),
        ("S14", pending, [lambda: history.stash_read("read1", [b"x"], {}), lambda: _save(monkeypatch)]),
        ("S14", pending.parent, [history._sweep_pending]),
        ("S15", record, [lambda: _save(monkeypatch), lambda: history._load(RID), lambda: history._save({"id": RID})]),
        ("S15", record.parent, [history.prune, history._ids_newest_first]),
        ("O22", record / "share.xml", [lambda: share_queue.sync(RID), lambda: share_queue.state(RID),
                                       lambda: share_queue.schedule(RID), lambda: share_queue._fail(RID, {}, "off")]),
    ):
        marker = _seal(path)
        before = _snapshot(tmp_path)
        for call in operations:
            with pytest.raises(dm.DatastoreRefused) as caught:
                call()
            assert caught.value.reason == "sealed_source" and code in caught.value.detail and caught.value.action
            assert _snapshot(tmp_path) == before
        marker.unlink()


@posix_only
def test_seals_appearing_between_opens(authority, tmp_path, monkeypatch):
    cap = intake.ReadCap(tmp_path / "state" / "reads.json", 2)
    monkeypatch.setattr(cap, "_load", lambda now: _seal(cap.path) and [])
    with pytest.raises(dm.DatastoreRefused):
        cap.take()
    assert not cap.path.with_suffix(".xml").exists()
    read_orders = orders_import._read_orders  # the real reader, put back below
    monkeypatch.setattr(orders_import, "_read_orders", lambda: (_seal(orders_import.orders_path()) and [], False))
    with pytest.raises(dm.DatastoreRefused):
        orders_import.import_orders(ORDER)
    assert not orders_import.orders_path().exists()
    monkeypatch.setattr(orders_import, "_read_orders", read_orders)
    marker = dm.seal_path(orders_import.orders_path())
    marker.unlink()
    orders_import.orders_path().parent.mkdir(parents=True, exist_ok=True)
    orders_import.orders_path().write_text("damaged", encoding="utf-8")
    second_name = orders_import._second_name
    monkeypatch.setattr(orders_import, "_second_name",
                        lambda path, name: (second_name(path, name), _seal(orders_import.orders_path())))
    with pytest.raises(dm.DatastoreRefused):
        orders_import.import_orders(ORDER, replace=True)
    assert orders_import.orders_path().read_text(encoding="utf-8") == "damaged"
    assert not list(orders_import.orders_path().parent.glob("*.damaged-*"))
    original = history._write_atomic

    def write_then_seal(path, *args, **kwargs):
        original(path, *args, **kwargs)
        _seal(path.parent)

    monkeypatch.setattr(history, "_write_atomic", write_then_seal)
    with pytest.raises(dm.DatastoreRefused):
        history.stash_read("read1", [b"a", b"b"], {})
    assert not (history._pending("read1") / "photo2.jpg").exists()


@posix_only
def test_prune_preserves_sealed_queue_and_sweeps_preserve_sealed_photos(authority, monkeypatch):
    assert _save(monkeypatch) == RID
    _seal(history._dir(RID) / "share.xml")
    with pytest.raises(dm.DatastoreRefused):
        history.prune({"prune": True})
    assert history._dir(RID).exists()
    intake._keep("read2", [b"x"], "", None)
    history.stash_read("read2", [b"y"], {})
    for folder, sweep in ((intake._failed_dir() / "read2", intake._sweep_failed),
                          (history._pending("read2"), history._sweep_pending)):
        os.utime(folder, (1, 1))
        _seal(folder)
        with pytest.raises(dm.DatastoreRefused):
            sweep()
        assert folder.exists()


@posix_only
@pytest.mark.parametrize("seal_queue", [True, False])
def test_late_seal_discards_unpublished_photos_only(authority, monkeypatch, seal_queue):
    history.stash_read("read1", [b"photo", b"another"], {})
    pending = history._pending("read1")
    before = _snapshot(pending)
    target = history._dir(RID)
    original = history._write_atomic

    def seal_after_first_copy(path, *args, **kwargs):
        original(path, *args, **kwargs)
        if path.name == "photo1.jpg":
            _seal(target / "share.xml" if seal_queue else pending)

    monkeypatch.setattr(history, "_write_atomic", seal_after_first_copy)
    with pytest.raises(dm.DatastoreRefused):
        _save(monkeypatch)
    assert _snapshot(pending) == before
    assert not list(history._root().glob(".record-*"))
    if seal_queue:
        assert set(target.iterdir()) == {dm.seal_path(target / "share.xml")}
    else:
        assert not target.exists()


@posix_only
def test_queue_stops_before_delete_after_sealed_lookup(authority, monkeypatch):
    def lookup(cfg, key):
        _seal(history._dir(RID) / "share.xml")
        return "reader-id"

    delete = Mock()
    monkeypatch.setattr(share_queue, "_find", lookup)
    monkeypatch.setattr(share_queue.local_reader, "feedback_delete", delete)
    with pytest.raises(dm.DatastoreRefused):
        share_queue._forget({}, RID, None, RID)
    delete.assert_not_called()


@posix_only
def test_queue_checks_before_each_lookup(authority, monkeypatch):
    rec = {"id": RID, "revisions": [{}], "read": {"items": [{}, {}]}, "saved": [{}, {}]}
    monkeypatch.setattr(history, "_load", lambda rid: rec)
    monkeypatch.setattr(share_queue, "want", lambda cfg: True)
    monkeypatch.setattr(share_queue.local_reader, "health",
                        lambda cfg: {"capabilities": {"feedback": True, "source_record": True}})
    lookup = Mock(side_effect=lambda cfg, key: _seal(history._dir(RID) / "share.xml"))
    monkeypatch.setattr(share_queue, "_find", lookup)
    with pytest.raises(dm.DatastoreRefused):
        share_queue.sync(RID, {})
    lookup.assert_called_once_with({}, RID)


@posix_only
@pytest.mark.parametrize("undo", [False, True])
@pytest.mark.parametrize("seal_queue", [False, True])
def test_correction_rechecks_before_inventory_mutation(authority, monkeypatch, undo, seal_queue):
    values = {"vendor": "Company", "name": "Filament", "net": 500}
    rec = {"id": RID, "saved": [{"item": 0, "spool_ids": [7], "values": values}],
           "revisions": [{"n": 1, "changes": [], "spool_ids": [7], "values_before": values,
                          "filaments": {"from": 1, "to": 1, "edited": {"weight": 500}}}]}
    monkeypatch.setattr(history, "_load", lambda rid: rec)
    provider = Mock()
    monkeypatch.setattr(history, "inventory_provider", lambda sm: provider)
    provider.get_spool.return_value = {"filament": {"id": 1}}
    target = history._dir(RID)
    seal = target / "share.xml" if seal_queue else target

    def read_then_seal(*args, **kwargs):
        _seal(seal)
        return [] if undo else {}

    provider.list_spools.return_value = []
    if undo:
        provider.list_spools.side_effect = read_then_seal
    else:
        provider.get_filament.side_effect = read_then_seal
    with pytest.raises(dm.DatastoreRefused):
        if undo:
            history.undo(None, RID, 1)
        else:
            history.apply(None, RID, values={"net": 750})
    provider.update_filament.assert_not_called()
    provider.update_spool.assert_not_called()


@posix_only
def test_missing_order_history_needs_no_seal(authority, tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from spoolwarden import api, config, modules, pairing
    from spoolwarden.inventory_client import InventoryClient

    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    cfg = config.load()
    modules.native_settings(cfg)
    cfg["modules"] = {n: True for n in modules.MODES["server"] | {"ai_intake", "orders"}}
    path = tmp_path / "state" / "absent-orders.json"
    cfg["orders"] = {"file": str(path)}
    config.save(cfg)
    sm = InventoryClient("http://127.0.0.1:9")
    app = api.create_app(sm, enabled_modules=frozenset(modules.enabled(cfg)) - {"printers"})
    token = pairing.redeem_code(pairing.issue("web (MCP)", role="web").code)
    _seal(path)
    # D462.3: orders.file is a client input file, not a Hub store, so sealing it does not trigger a datastore guard.
    context = intake.read_context(cfg, sm, app_tag=True)
    assert context["orders"] is None
    response = TestClient(app).get("/api/intake/orders", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert response.json() == {"orders": None}
    assert not path.exists()


@posix_only
def test_refused_retention_keeps_published_history(authority, monkeypatch):
    assert _save(monkeypatch) == RID
    old = history._dir(RID)
    (old / "made").write_text("1", encoding="utf-8")
    _seal(old / "share.xml")
    history.stash_read("read2", [b"new"], {})
    monkeypatch.setattr(history, "keep", lambda cfg=None: 1)
    new = history.record_save(SAVED, source="phone", read_id="read2")
    assert new and new != RID
    assert history.photo(new, 1) == b"new"
    assert not history._pending("read2").exists()
    assert old.exists() and (history._dir(new) / "made").is_file()
    with pytest.raises(dm.DatastoreRefused):
        history.prune()


@pytest.mark.parametrize("refused", ["rebuild", "emit"])
def test_correction_and_undo_survive_late_refusal(authority, monkeypatch, refused):
    from spoolwarden.profiles import builds

    values = {"vendor": "Company", "name": "Filament", "net": 500}
    rid = history.record_save([{"values": values, "spool_ids": [7]}], source="phone")
    provider = Mock()
    monkeypatch.setattr(history, "inventory_provider", lambda sm: provider)
    provider.get_spool.return_value = {"filament": {"id": 1}}
    provider.list_spools.return_value = []
    provider.get_filament.return_value = {"weight": 500}
    rebuild, emit = Mock(), Mock()
    monkeypatch.setattr(builds, "request_rebuild", rebuild)
    monkeypatch.setattr(history.event_sink, "emit", emit)
    blocked = rebuild if refused == "rebuild" else emit
    blocked.side_effect = dm.DatastoreRefused("sealed_source", mode=dm.HOME)
    history.apply(None, rid, values={"net": 750})
    assert history._load(rid)["saved"][0]["values"]["net"] == 750
    history.undo(None, rid, 1)
    assert history._load(rid)["revisions"][0]["undone"]
    assert blocked.call_count == 2 and provider.update_filament.call_count == 2


def test_background_share_refusal_does_not_escape_the_worker(authority, monkeypatch):
    monkeypatch.setattr(share_queue, "INLINE", False)
    monkeypatch.setattr(share_queue, "want", lambda cfg: True)
    sync = Mock(side_effect=dm.DatastoreRefused("sealed_source", mode=dm.HOME))
    monkeypatch.setattr(share_queue, "sync", sync)
    thread = Mock()
    monkeypatch.setattr(share_queue.threading, "Thread", thread)
    share_queue.schedule(RID)
    thread.return_value.start.assert_called_once()
    worker = thread.call_args.kwargs
    worker["target"](*worker.get("args", ()))
    sync.assert_called_once_with(RID)


def test_a_later_look_at_a_sent_correction_does_not_let_a_refusal_escape(authority, monkeypatch):
    sync = Mock(side_effect=dm.DatastoreRefused("sealed_source", mode=dm.HOME))
    monkeypatch.setattr(share_queue, "sync", sync)
    timer = Mock()
    monkeypatch.setattr(share_queue.threading, "Timer", timer)
    share_queue._recheck(RID)
    timer.return_value.start.assert_called_once()
    timer.call_args.args[1]()
    sync.assert_called_once_with(RID)
    assert RID not in share_queue._RECHECKS
