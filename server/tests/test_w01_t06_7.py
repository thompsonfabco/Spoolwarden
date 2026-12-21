"""T06-7: the seals and the hand-over to activation. AT06-8 before the commit: interrupted after the seals, the earlier
installation comes back with its sources unchanged and no seal left. Made-up folders; the database is a stand-in."""
from __future__ import annotations

import pytest
from test_w01_t06_3 import Units, hub, posix_only  # noqa: F401 - hub is a fixture
from test_w01_t06_6 import _dump, database  # noqa: F401 - database is a fixture

from spoolwarden import datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.enterprise.store import conversion_preflight, conversion_recovery as recovery
from spoolwarden.enterprise.store import conversion_seals as seals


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
    handed = []
    _units, run = _sealed(hub, tmp_path, activate=handed.append)
    for store in _stores(hub):
        assert dm.read_seal(store) == run.cutover_id, store
    (got,) = handed
    assert got.run.cutover_id == run.cutover_id and got.lock.fd >= 0 and got.run.source.state.is_dir()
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
