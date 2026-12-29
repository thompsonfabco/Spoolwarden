"""Spool Passport evidence isolation, chronological projection, identity and last known location."""
from __future__ import annotations

import json

import pytest

from spoolwarden import inventory, spool_passport
from spoolwarden.inventory_backends import NATIVE_URL, configured_client
from spoolwarden.inventory_identity import authority_id, observation
from spoolwarden.inventory_port import inventory_provider
from spoolwarden.spoolman import Spoolman
from test_setup_page import STATIC


def _event(i, kind, authority="inventory-a", **data):
    printer = kind == "usage.recorded"
    return {"id": i, "kind": kind, "severity": "info", "at": f"2026-11-{i:02}T12:00:00Z",
            "actor": {"type": "user", "name": "Operator"},
            "subject": {"type": "printer" if printer else "spool", "id": "p1" if printer else "7"},
            "data": {"inventory_authority": authority, "spool": 7, **data}}


def test_chronological_passport_deduplicates_linked_print_and_preserves_archived_spool():
    spool = {"id": 7, "archived": True, "location": "Shelf B", "registered": "2026-10-01T00:00:00Z"}
    moves = [_event(5, "spool.emptied"), _event(2, "spool.loaded", after_location="Printer"),
             _event(3, "usage.recorded", entry="u1", printer="p1", grams=20, run="r-2"),
             _event(4, "spool.weighed", before_grams=200, after_grams=178)]
    usage = {"id": "u1", "at": "2026-11-03T12:00:00Z", "spool_id": 7, "grams": 20,
             "inventory_authority": "inventory-a"}
    res = spool_passport.project(spool, "inventory-a", moves, [("p1", "Printer", usage)], actors=True)
    assert res["coverage"] == "partial" and res["archived"] and res["earliest"].startswith("2026-11-02")
    assert [r["kind"] for r in res["events"]] == ["spool.loaded", "usage.recorded", "spool.weighed", "spool.emptied"]
    assert [r["mass_delta_g"] for r in res["events"]] == [None, -20, -22, None]
    assert all(r["actor"] == "Operator" for r in res["events"])
    assert res["locator"] == {"location": "Shelf B", "at": None, "home": None, "source": "record",
                              "confidence": "last_known"}


def test_coverage_is_complete_only_while_the_journal_reaches_back_to_the_spools_own_addition():
    spool = {"id": 7, "location": "Shelf", "registered": "2026-10-01T00:00:00Z"}
    added = _event(3, "spool.added", spool_registered=spool["registered"])

    def coverage(changes, **kw):
        return spool_passport.project(spool, "inventory-a", changes, [], **kw)["coverage"]

    assert coverage([added]) == coverage([added], removed_to=2) == "complete"
    assert coverage([added], removed_to=3) == "partial"           # events removed by age reach into its life
    assert coverage([added], scoped=True) == "partial"
    assert coverage([added, _event(4, "spool.moved", None)]) == "partial"     # a record that cannot be linked
    assert coverage([_event(3, "spool.added", spool_registered="2025-01-01T00:00:00Z")]) == "partial"
    assert coverage([_event(3, "spool.moved")]) == "partial"      # no addition in the journal


def test_the_passport_read_takes_the_removed_events_from_the_journals_note(monkeypatch):
    import xml.etree.ElementTree as ET
    from spoolwarden import audit_read

    spool = {"id": 7, "registered": "2026-10-01T00:00:00Z"}
    note = ET.fromstring('<pruned><removal id="2"/></pruned>')

    class Store:
        def last_id(self):
            return 3

        def read(self, cursor, limit, kinds, *, subject, **kw):
            rows = [_event(3, "spool.added", spool_registered=spool["registered"])] if subject == "spool:7" and not cursor else []
            return {"events": rows, "next": 3}

        def read_note(self, name):
            assert name == "pruned.xml"
            return note

    monkeypatch.setattr(spool_passport.events, "store", Store)
    monkeypatch.setattr(spool_passport.analytics, "_collect_entries", lambda *a, **kw: [])
    decision = audit_read.decide(None, caller=audit_read.caller("user", "example-session"))
    assert spool_passport.read(spool, "inventory-a", decision, enterprise=False)["coverage"] == "complete"
    note.find("removal").set("id", "9")
    assert spool_passport.read(spool, "inventory-a", decision, enterprise=False)["coverage"] == "partial"


def test_the_spool_page_says_complete_only_for_a_complete_passport():
    page = (STATIC / "setup_spools_detail.js").read_text(encoding="utf-8")
    assert 'tx(data.coverage === "complete" ? "passport_coverage_complete" : "passport_coverage", {' in page


def test_the_passport_shows_no_secret_of_an_event():
    spool = {"id": 7, "location": "Shelf B", "registered": "2026-10-01T00:00:00Z"}
    move = _event(2, "spool.loaded", after_slot="http://bob:HUSH@hub.lan/x")
    move["actor"]["name"] = "password=HUSH"
    (row,) = spool_passport.project(spool, "inventory-a", [move], [], actors=True)["events"]
    assert "HUSH" not in json.dumps(row) and "http://hub.lan/x" in row["text"] and row["actor"] == "password=<hidden>"


def test_locator_ignores_offline_reader_unbound_movements_and_previous_authority():
    spool = {"id": 7, "location": "Shelf", "registered": "2026-10-01T00:00:00Z"}
    changed = [_event(1, "spool.moved", after_location="Shelf"), _event(2, "device.down", after_location="Other"),
               _event(3, "spool.moved", None, after_location="Old shelf"),
               _event(4, "spool.moved", "inventory-b", after_location="Private shelf"),
               _event(5, "spool.moved", after_location="Wrong", spool_registered="2025-11-05T00:00:00Z")]
    res = spool_passport.project(spool, "inventory-a", changed, [])
    assert len(res["events"]) == 1 and res["events"][0]["actor"] is None
    assert res["unbound_history"] and res["locator"]["confidence"] == "last_known"
    assert res["locator"]["at"].startswith("2026-11-01") and "Private shelf" not in str(res)
    checked = {**spool, "location": "Printer", "extra": inventory.prev_extra("Shelf", "2026-11-06T10:00:00Z")}
    loc = spool_passport.locator(checked)
    assert loc["home"] == "Shelf" and loc["at"].startswith("2026-11-06") and loc["source"] == "checkout"


@pytest.mark.parametrize("name,url", [("native", NATIVE_URL)])      # the old backend is refused now
def test_observed_port_preserves_transport_shape_and_uses_selected_authority(name, url, monkeypatch):
    cfg = {"spoolman_url": url, "inventory_backend": name}
    payload = {"id": 7, "registered": "2026-10-05T00:00:00Z", "location": "Shelf"}
    monkeypatch.setattr(Spoolman, "get", lambda self, path: [payload] if path == "spool" else payload)
    port = inventory_provider(configured_client(cfg))
    for row in [port.get_spool(7), *port.list_spools()]:
        assert json.loads(json.dumps(row)) == payload
        assert observation(row) == {"inventory_authority": authority_id(cfg), "spool_registered": payload["registered"]}
    assert observation(payload) == {}


def test_passport_enterprise_reads_caller_scoped_operational_events_only(monkeypatch):
    from spoolwarden import audit_read

    reads = []
    proof = audit_read.caller("user", "example-session")
    decision = audit_read.decide(None, caller=proof)
    class ScopedStore:
        def workshop_access(self, audit, *, inventory, actors=False):
            from contextlib import nullcontext
            return nullcontext()

        def workshop_rows(self, rows, audit, high, *, inventory=False):
            assert audit is decision
            return rows

        def last_id(self):
            return 1001

        def read(self, cursor, limit, kinds, *, subject, activity, include_undo, audit):
            assert audit_read.caller_of(audit) is proof and activity and include_undo
            reads.append((subject, cursor))
            row = {**_event(1, "spool.moved", after_location="Shelf"), "id": 1001}
            return {"events": [row] if subject == "spool:7" and cursor else [], "next": 1001 if cursor else 1000}

    monkeypatch.setattr(spool_passport.events, "PgEventStore", ScopedStore)
    monkeypatch.setattr(spool_passport.events, "store", ScopedStore)
    monkeypatch.setattr(spool_passport.events, "_is_root", lambda: False)
    monkeypatch.setattr(spool_passport.analytics, "_collect_entries", lambda *a, **kw: pytest.fail("global usage read"))
    result = spool_passport.read({"id": 7}, "inventory-a", decision, enterprise=True)
    assert reads == [("spool:7", 0), ("spool:7", 1000), ("printer", 0), ("printer", 1000)]
    assert [r["id"] for r in result["events"]] == ["event-1001"]
    monkeypatch.setattr(spool_passport.events, "_is_root", lambda: True)
    with pytest.raises(PermissionError):
        spool_passport.read({"id": 7}, "inventory-a", decision, enterprise=True)
    monkeypatch.setattr(spool_passport.events, "_is_root", lambda: False)
    monkeypatch.setattr(spool_passport.events, "store", object)
    with pytest.raises(PermissionError):
        spool_passport.read({"id": 7}, "inventory-a", decision, enterprise=True)


@pytest.mark.parametrize("name,url", [("native", NATIVE_URL)])      # the old backend is refused now
def test_replaced_authority_refuses_undo_even_with_matching_after_values(name, url, tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from spoolwarden import events, undo
    from spoolwarden.inventory_identity import rotate
    cfg = {"spoolman_url": url, "inventory_backend": name}
    row = {"id": 7, "registered": "2026-11-01T00:00:00Z", "location": "Shelf"}
    monkeypatch.setattr(Spoolman, "get", lambda self, path: row.copy())
    writes = []
    monkeypatch.setattr(Spoolman, "patch", lambda self, path, data: writes.append(data))
    client = configured_client(cfg)
    origin = observation(inventory_provider(client).get_spool(7))
    st = events.EventStore(tmp_path / "events")
    now = datetime.now(timezone.utc)

    def event(extra):
        return st.write("spool.moved", {"type": "spool", "id": "7"}, "page",
                        {"spool": "7", "before_location": "A", "after_location": "Shelf", **extra}, now=now)

    for fields in ({}, {**origin, "spool_registered": "2001-01-01T00:00:00Z"}):
        with pytest.raises(undo.UndoError):
            undo.undo_event(event(fields)["id"], client, store=st, now=now)
    old = event(origin)
    assert undo.evaluate(old, sm=client, now=now)["possible"]
    assert rotate(cfg, origin["inventory_authority"]) != origin["inventory_authority"]
    with pytest.raises(ValueError):
        rotate(cfg, origin["inventory_authority"])
    with pytest.raises(undo.UndoError):
        undo.undo_event(old["id"], client, store=st, now=now)
    assert not writes


def test_generation_read_waits_for_an_in_progress_publication(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from spoolwarden import inventory_identity as identity

    path = tmp_path / "epoch"
    publishing, reader_started, can_publish = Event(), Event(), Event()
    read_during_write = Event()
    real_read = identity.safe_fs.read_bytes

    def write_record(target, data, mode, state_owned):
        publishing.set()
        assert can_publish.wait(5)
        target.write_bytes(data)

    def read_record(target, **kwargs):
        if publishing.is_set() and not can_publish.is_set():
            read_during_write.set()
        return real_read(target, **kwargs)

    def reader():
        reader_started.set()
        return identity._epoch(path)

    monkeypatch.setattr(identity.pairing, "_write_atomic", write_record)
    monkeypatch.setattr(identity.safe_fs, "read_bytes", read_record)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(identity._new_epoch, path)
        try:
            assert publishing.wait(5)
            observation = pool.submit(reader)
            assert reader_started.wait(5)
            assert not read_during_write.wait(0.1)
        finally:
            can_publish.set()
        assert observation.result(timeout=5) == writer.result(timeout=5)


def test_spool_detail_last_use_uses_only_current_public_authority(monkeypatch):
    from types import SimpleNamespace
    from spoolwarden import enterprise
    from spoolwarden.bridge import usage
    from spoolwarden.setup_console import spools_tab
    spool = {"id": 7, "registered": "2026-11-01T00:00:00Z"}
    rows = [{"spool_id": 7, "grams": 15, "at": "2026-11-02T00:00:00Z", "inventory_authority": "B"},
            {"spool_id": 7, "grams": 41, "at": "2026-11-03T00:00:00Z", "inventory_authority": "A"}]
    monkeypatch.setattr(spools_tab.registry, "load", lambda: {"printer": SimpleNamespace(name="Main")})
    monkeypatch.setattr(usage, "entries", lambda serial, **kw: rows)
    monkeypatch.setattr(enterprise, "is_enabled", lambda: False)
    assert spools_tab._last_use(spool, "B")["grams"] == 15
    monkeypatch.setattr(enterprise, "is_enabled", lambda: True)
    assert spools_tab._last_use(spool, "B") is None


def test_native_birth_is_immutable_and_precise_in_whole_second_event_history():
    import sqlite3
    from contextlib import closing
    from spoolwarden.inventory_database import NativeInventory, import_inventory
    from spoolwarden.spoolman import SpoolmanError

    with closing(sqlite3.connect(":memory:")) as db:
        import_inventory(db, vendors=[], filaments=[{"id": 1}], spools=[{"id": 6, "filament_id": 1}])
        native = NativeInventory(db)
        assert native.get_spool(6).get("registered") is None
        spool = native.create_spool({"filament_id": 1})
        born = spool["registered"]
        with pytest.raises(SpoolmanError):
            native.update_spool(spool["id"], {"registered": "2001-01-01T00:00:00Z"})
        assert native.get_spool(spool["id"])["registered"] == born
        stamp = born[:19] + "Z"
        detail = {"spool": spool["id"], "spool_registered": born, "printer": "p1", "entry": "deduction", "grams": "20"}
        used = {**_event(1, "usage.recorded", **detail), "at": stamp}
        undone = {**_event(2, "usage.undone", **detail), "at": stamp}
        before_birth = {**used, "at": "2001-01-01T00:00:00Z"}
        assert not spool_passport.project(spool, "inventory-a", [before_birth], [])["events"]
        rows = spool_passport.project(spool, "inventory-a", [used, undone], [])["events"]
        assert len(rows) == 1 and rows[0]["undone"] and rows[0]["mass_delta_g"] is None
        other = {**undone, "data": {**undone["data"], "inventory_authority": "inventory-b"}}
        assert spool_passport.project(spool, "inventory-a", [used, other], [])["events"][0]["mass_delta_g"] == -20
