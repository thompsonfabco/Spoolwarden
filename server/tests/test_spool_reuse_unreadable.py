"""The reuse check of a number-only label on a files-mode Hub: a usage log or a record of Recently added that is there
and cannot be read is not "no evidence". The scan and the phone app answer 503; one that is not there is empty."""
from __future__ import annotations

import asyncio
import logging
import os
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from test_labels import FakeSm, kit_client, spool

from spoolwarden import datastore_mode, intake_history, inventory_port, labels, spool_reuse
from spoolwarden.api import middleware, routes_spools
from spoolwarden.bridge import registry, usage
from spoolwarden.bridge.klipper import usage as klipper_usage

RECORD = "0123456789ab"     # an id of a record of Recently added


def _klipper():
    pid = registry.add_klipper("Voron", "voron.example.com", 7125).serial
    path = klipper_usage._file(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    return pid, path


def _bambu():
    pid = "01P00A000000000"
    registry.add_bambu(pid, "Study", "X1C", "192.0.2.40", "12345678")
    path = usage._dir(pid) / usage.DIR / "2026-11.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    return pid, path


def _record():
    path = intake_history._root() / RECORD / "record.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    return RECORD, path


def _scan():
    client = kit_client(FakeSm(spool(214)))[0]
    return TestClient(client.app, raise_server_exceptions=False, follow_redirects=False).get("/s/214")


def _phone(monkeypatch):
    """The phone app's number-only label, answered as its route's wrapper answers an error."""
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda sm: SimpleNamespace(get_spool=lambda _id: spool(214)))
    monkeypatch.setattr(routes_spools.inventory, "spool_view", lambda s: {"location": None})
    monkeypatch.setattr(labels, "_generation", lambda cfg: "gen")
    monkeypatch.setattr(labels, "reference", lambda *a: "ref")
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(sm=None))),
                              path_params={"id": 214}, query_params={"label": "number"})
    try:
        return asyncio.run(routes_spools.spool_get(request))
    except Exception as exc:  # noqa: BLE001
        return middleware._to_response(exc)


def _refused_without_names(monkeypatch, caplog, pid, path):
    with caplog.at_level(logging.WARNING):
        scan = _scan()
    lines = [r.getMessage() for r in caplog.records if r.name == spool_reuse.__name__]
    assert scan.status_code == 503 and "location" not in scan.headers and scan.json()["error"] == "ent_db_unavailable"
    assert len(lines) == 1 and (path.name in lines[0])
    phone = _phone(monkeypatch)
    assert phone.status_code == 503
    for body in (scan.text, phone.body.decode()):
        assert pid not in body and path.name not in body


@pytest.mark.parametrize("make", [_klipper, _bambu, _record])
def test_a_damaged_log_or_record_is_a_503(monkeypatch, caplog, make):
    pid, path = make()
    path.write_bytes(b"<broken")
    _refused_without_names(monkeypatch, caplog, pid, path)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a file its reader may not open")
@pytest.mark.parametrize("make", [_klipper, _bambu, _record])
def test_a_log_or_record_without_permission_is_a_503(monkeypatch, caplog, make):
    pid, path = make()
    path.write_bytes(b"<usage/>")
    path.chmod(0)
    try:
        _refused_without_names(monkeypatch, caplog, pid, path)
    finally:
        path.chmod(0o600)


@pytest.mark.parametrize("make", [_klipper, _bambu, _record])
def test_a_damaged_log_or_record_does_not_stop_a_printer_from_being_followed(make):
    make()[1].write_bytes(b"<broken")
    assert spool_reuse.known_reused(spool(214)) is False


def test_no_log_and_no_record_still_opens_the_spool(monkeypatch):
    _klipper()
    _bambu()
    assert _scan().status_code == 302
    assert _phone(monkeypatch).status_code == 200


def test_a_record_pruned_while_it_is_read_is_no_refusal(monkeypatch):
    listed = iter([[RECORD]])
    monkeypatch.setattr(intake_history, "_ids_newest_first", lambda: next(listed, []))
    assert _scan().status_code == 302


@pytest.mark.datastore_record     # binds its own record
@pytest.mark.parametrize("state, reason", [("damaged", None), ("moving", "migrating")])
def test_both_routes_of_a_home_hub_answer_a_database_mode_refusal(monkeypatch, tmp_path, state, reason):
    path = tmp_path / "authority" / datastore_mode.RECORD_NAME
    path.parent.mkdir()
    monkeypatch.setattr(datastore_mode, "record_path", lambda: path)
    monkeypatch.setenv("SPOOLWARDEN_TEST_DATASTORE_RECORD", str(path))
    home = datastore_mode.Record(mode=datastore_mode.HOME, changed_at="2026-01-01T00:00:00Z", release="test")
    path.write_bytes(datastore_mode.render(home))
    datastore_mode.forget_cache()
    _klipper()
    assert _scan().status_code == 302
    moving = datastore_mode.transition(home, datastore_mode.MIGRATING, earlier_mode=datastore_mode.HOME)
    path.write_bytes(b"<x/>" if state == "damaged" else datastore_mode.render(moving))
    datastore_mode.forget_cache()
    scan, phone = _scan(), _phone(monkeypatch)
    datastore_mode.forget_cache()
    assert [scan.status_code, phone.status_code] == [503, 503] and "location" not in scan.headers
    assert reason is None or scan.json()["reason"] == reason
