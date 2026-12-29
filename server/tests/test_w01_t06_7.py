"""T06-7: the seals and the hand-over to activation. AT06-8 before the commit: interrupted after the seals, the earlier
installation comes back with its sources unchanged and no seal left. Made-up folders; the database is a stand-in."""
from __future__ import annotations

import errno

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import _dump, database  # noqa: F401 - database is a fixture

from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_preflight, conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_seals as seals, import_registry


@pytest.fixture
def sources(hub, database, monkeypatch) -> dict:
    """A few stores of different shapes, and a preflight that finds nothing."""
    files = {hub.state / "reads.xml": "<reads/>", hub.state / "printers" / "p1" / "usage" / "2026-12.xml": "<u/>",
             hub.state / "events" / "2026-12.xml": "<e/>", hub.backups / "klipper-follow-queue": "add p1\n"}
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    monkeypatch.setattr(conversion_preflight, "check", lambda source=None: conversion_preflight.Report())
    return files


def _sealed(hub, tmp_path, **more):
    """A whole run up to the seals."""
    units = Units(hostlayout.HUB_UNIT)
    recovery.start(hub, accept=lambda report: True, work=tmp_path / "work", siem_targets=(), dump=_dump,
                   run=units.run, is_active=units.active, proc_root=tmp_path / "none", **more)
    return units, freezer.load_run()


def _stores(hub) -> tuple:
    return (hub.state / "reads.xml", hub.state / "printers" / "p1" / "usage", hub.state / "events",
            hub.backups / "klipper-follow-queue", hub.state / "orders.json")


@posix_only
def test_every_store_is_sealed_and_activation_gets_the_frozen_run(hub, sources, database, tmp_path):
    handed, locked = [], []

    def activate(handover):
        handed.append(handover)
        locked.append(handover.lock.fd >= 0)        # the lock is the caller's only while it runs

    _units, run = _sealed(hub, tmp_path, activate=activate)
    for store in _stores(hub):
        assert dm.read_seal(store) == run.cutover_id, store
    (got,) = handed
    assert got.run.cutover_id == run.cutover_id and locked == [True] and got.run.source.state.is_dir()
    digests = {item["path"]: item["sha256"] for item in got.seals}
    assert len(digests[str(hub.state / "events")]) == 64 and digests[str(hub.state / "orders.json")] == ""
    assert (run.source.state.parent / seals.JOURNAL).exists() and freezer.changed(run.source.state.parent, hub) == []
    assert dm.read_mode().mode == dm.MIGRATING


@posix_only
def test_interrupted_after_the_seals_the_earlier_installation_comes_back(hub, sources, database, tmp_path):
    def killed(_handover):
        raise RuntimeError("killed before the activation commit")

    with pytest.raises(RuntimeError):
        _sealed(hub, tmp_path, activate=killed)
    assert dm.is_sealed(hub.state / "reads.xml")
    dm.check_start()
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    assert not any(dm.is_sealed(store) for store in _stores(hub))
    assert all(path.read_text() == text for path, text in sources.items())


@posix_only
def test_a_partial_set_is_completed_and_a_foreign_seal_stops_it(hub, sources, database, tmp_path):
    units, run = _sealed(hub, tmp_path)
    dm.seal_path(hub.state / "events").unlink()
    recovery.resume(hub, run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert dm.read_seal(hub.state / "events") == run.cutover_id
    dm.seal_path(hub.state / "events").write_text("someone-else\n")
    dm.seal_path(hub.state / "reads.xml").unlink()
    with pytest.raises(freezer.FreezeRefused) as refused:
        recovery.resume(hub, run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert refused.value.code == "foreign_seal" and not dm.is_sealed(hub.state / "reads.xml")
    recovery.abandon(hub, run=units.run, is_active=units.active)
    assert dm.read_seal(hub.state / "events") == "someone-else" and not dm.is_sealed(hub.state / "orders.json")


@posix_only
def test_nothing_is_sealed_when_a_source_changed(hub, sources, database, tmp_path):
    units = Units(hostlayout.HUB_UNIT)
    with pytest.raises(freezer.FreezeRefused), freezer.conversion(
            hub, work=tmp_path / "work", siem_targets=(), dump=_dump, run=units.run, is_active=units.active,
            proc_root=tmp_path / "none") as run:
        (hub.state / "reads.xml").write_text("<changed/>")
        seals.seal(hub, run)
    assert not any(dm.is_sealed(store) for store in _stores(hub))


# code -> (source root, the path the program's own guard call checks)
GUARDED = {code: ("state", path) for code, path in {
    "I03": "inventory-observations.sqlite3", "I05": "inventory-epochs/aa", "I22": "printers/p1/usage/2026-12.xml",
    "I24": "printers/p1/usage/.migrated", "I25": "printers/p1/usage/.pending-old",
    "I26": "printers/p1/usage/.pending-old.draining", "I27": "printers/p1/usage/last-print.json",
    "I08": "storage.xml", "I16": "inventory-import-report.xml", "I23": "printers/p1/usage.jsonl",
    "O03": "events/conditions.xml", "I28": "printers/p1/usage.xml", "I30": "intake-saves/aa.xml", "M03": "printers/p1/slotmap.xml",
    "M04": "printers/p1/manual-map-offered", "M05": "printers/p1/mapping.xml", "M07": "printer-slot-rename.xml",
    "M08": "printers/p1/slottest-snapshot.xml", "M10": "events/conditions-stale", "M11": "events/high-water",
    "M12": "firstrun.xml", "M13": "inventory-equivalence.json", "M14": "inventory-recalls.json",
    "M15": "inventory-health.sqlite3", "M16": "languages.xml", "M18": "profiles/builds/s1/held",
    "M19": "inventory-preferences.sqlite3", "M20": "shopping-list.json", "M21": "cost-currency-" + "a" * 64 + ".json",
    "M22": "voice.xml", "M26": "printers/p1/detected.xml", "M27": "printers/p1/slot-map.xml", "O01": "events",
    "O02": "events/next-id", "O04b": "events/siem-cursor.xml", "O06": "operational-rules.json",
    "O07": "telemetry-history.json", "O08": "telemetry-history.json.page-01",
    "O09": "telemetry-history.json.projection-x", "O10": "environment/sensors.json",
    "O11": "environment/battery.json", "O12": "environment/drying/aa.json", "O13": "environment/policies/aa.json",
    "O14": "alerts.xml", "O15": "alert-schedule-aa.json", "O20": "webhook-delivery.sqlite3",
    "O21": "webhook-delivery.sqlite3", "O22": "intake-history/aa/share.xml", "O23": "workshop-digests.json",
    "O24": "maintenance-schedule.json", "O25": "printer-care/aa.json", "O26": "printer-observations/aa.json",
    "O27": "operations-assurance.json", "O28": "work-admission/command-aa.json",
    "O29": "printer-maintenance-request.json", "O40": "production/artifacts", "O41a": "production/quarantine",
    "O42": "print-management/webhooks.json", "C01": "profiles/lines.xml", "C02": "profiles/live",
    "C03": "profiles/owner-edits.xml", "C04": "profiles/builds/s1", "C05": "profiles/current.xml",
    "C06": "profiles/installed.xml", "C07": "profiles/updates.xml", "C08": "profiles/pc-heartbeat.xml",
    "C09": "library/aa.xml", "C10": "library/versions", "C11": "library-local/aa.xml", "C12": "pairing_hub_id.xml",
    "C13": "devices.xml", "C14": "pending.xml", "C15": "station-requests.xml", "C16": "pc-sync-bindings.xml",
    "C17": "web/reader_tokens", "C18": "reader-seen", "C19": "reader-config.xml", "C21": "pins.xml",
    "C36": "overview-layout.sqlite3", "S04": "printers.xml", "S10": "reads.xml", "S12": "orders.json",
    "S13": "failed/aa", "S14": "intake-history/pending/aa", "S15": "intake-history/aa",
}.items()} | {
    "I01": ("inventory", "inventory.db"), "I02": ("inventory", "inventory-meta.db"),
    "I06": ("etc", "inventory-api-clients.xml"), "E13a": ("etc", "enterprise/last-drill.xml"),
    "S08": ("etc", "anthropic_key"), "S09": ("etc", "local_intake_token"), "S26": ("etc", "github_token"),
    "O16": ("web", "push.xml"), "C34": ("web", "push.xml"), "O17": ("web", "vapid.pem"), "C35": ("web", "vapid.pem"),
    "I18": ("backups", "klipper-follow-queue"), "I19": ("backups", "klipper-follow-queue.work"),
    "I15": ("inventory", "../.native-import-aa/report.pending.xml"),
    "C29": ("web", "oauth.xml"), "O43": ("state", "print-management/webhooks.key"),
}
FOLDERS = {"events", "production/artifacts", "production/quarantine", "profiles/live", "profiles/builds/s1",
           "profiles/builds/s1/held", "library/versions", "web/reader_tokens", "reader-seen", "failed/aa",
           "intake-history/aa", "intake-history/pending/aa", "inventory-epochs/aa"}     # stores that are folders


def test_the_table_of_guarded_paths_names_every_imported_store():
    assert set(import_registry.census()) - set(import_registry.NO_ROWS) <= set(GUARDED)


@posix_only
def test_every_imported_store_refuses_the_programs_own_guard_after_sealing(hub):
    for top, name in GUARDED.values():
        path = getattr(hub, top) / name
        (path if name in FOLDERS else path.parent).mkdir(parents=True, exist_ok=True)
        if name not in FOLDERS:
            path.touch()
    for _name, store in seals.places(hub):
        dm.seal_path(store).write_text("a" * 32)
    open_still = []
    for code, (top, name) in GUARDED.items():
        try:
            dm.guard_store(code, getattr(hub, top) / name)
        except dm.DatastoreRefused as refused:
            assert refused.reason == "sealed_source", code
        else:
            open_still.append(code)
    assert open_still == []
    seals.remove("a" * 32, hub)
    for code, (top, name) in GUARDED.items():       # abandon's removal opens them again, parent seals included
        dm.guard_store(code, getattr(hub, top) / name)


@posix_only
def test_a_seal_that_cannot_be_looked_at_counts(monkeypatch, tmp_path):
    def broken(path, **_kw):
        raise OSError(errno.EIO, "read error", str(path))

    monkeypatch.setattr(dm.os, "lstat", broken)
    assert dm.is_sealed(tmp_path / "store")


@posix_only
@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM])
def test_a_folder_without_access_is_not_called_sealed(hub, monkeypatch, code):
    def denied(path, **_kw):
        raise PermissionError(code, "denied", str(path))

    monkeypatch.setattr(dm.os, "lstat", denied)
    assert not dm.is_sealed(hub.state / "reads.xml")
    dm.guard_store("S10", hub.state / "reads.xml")     # HOME and LEGACY_SPLIT: the store's own error comes next


@posix_only
def test_a_stop_while_sealing_is_resumed_where_it_stopped(hub, sources, database, tmp_path):
    units, run = _sealed(hub, tmp_path)
    dm.seal_path(hub.state / "events").rename(hub.state / "events.moved-to-postgresql.conversion-pending")
    assert freezer.changed(run.source.state.parent, hub) == []
    recovery.resume(hub, run=units.run, is_active=units.active, proc_root=tmp_path / "none")
    assert dm.read_seal(hub.state / "events") == run.cutover_id
    assert not (hub.state / "events.moved-to-postgresql.conversion-pending").exists()


@posix_only
def test_a_planted_link_under_the_pending_name_is_refused_and_its_target_stays(hub, sources, database, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("root's own")
    (hub.state / "reads.xml.moved-to-postgresql.conversion-pending").symlink_to(outside)
    with pytest.raises(freezer.FreezeRefused) as refused:
        _sealed(hub, tmp_path)
    assert refused.value.code in ("link", "changed") and outside.read_text() == "root's own"

