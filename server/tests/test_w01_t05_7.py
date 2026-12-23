"""The bound-off lifecycle case (AT05-7) as far as it can be checked without a guest: the harness judgments with the
guest's commands replaced, and the bind step against a real database."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from at02 import lifecycle_cases
from spoolwarden import config, hostlayout, native_inventory_service, readiness
from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import conversion_freeze
from spoolwarden.import_adapters import core
from test_w01_t06_3 import Units, hub  # noqa: F401 - hub is a fixture

_SOURCE = Path(__file__).resolve().parents[2] / "tools" / "at02" / "lifecycle_guest.py"  # the guest script
_SPEC = importlib.util.spec_from_file_location("at02_lifecycle_guest", _SOURCE)  # it is not part of a package
guest = importlib.util.module_from_spec(_SPEC)  # the loaded guest script
_SPEC.loader.exec_module(guest)


BOUND = dm.Record(dm.ENTERPRISE_PG, generation=3, cutover_id="c" * 32, system_identifier="7", database_name="spoolwarden",
                  epoch=7, changed_at="2026-12-23T00:00:00Z", release="0.8.1")  # the record before the apply
_RISEN = dm.render(replace(BOUND, epoch=8))  # the same binding after a serving Hub raised the epoch


def test_a_raised_epoch_passes(tmp_path, monkeypatch):
    lifecycle_cases.check_bound_off(_run(tmp_path, monkeypatch, rebind=_RISEN))


def _run(tmp_path, monkeypatch, *, disable=(1, "turning Enterprise off is the uninstall flow"), save=False,
         ready=True, rebind=b""):
    """The case's measured part on a stand-in installation; each argument is one way the product could answer."""
    etc = tmp_path / "etc"  # stands for the installed settings folder
    etc.mkdir()
    for name in ("config.xml", "config.json"):
        (etc / name).write_bytes(b"enterprise on")
    record = tmp_path / "datastore-mode.xml"  # stands for the mode record
    record.write_bytes(dm.render(BOUND))

    def command(*argv, timeout=90, success=True):
        if argv[0] == guest.PYTHON:  # the record comparison, run as the guest runs it
            done = subprocess.run([sys.executable, "-c", *argv[3:]], capture_output=True, text=True)
            return done.returncode, done.stdout + done.stderr
        if "disable" in argv:
            if save:
                (etc / "config.xml").write_bytes(b"enterprise off")
            return disable
        if rebind:
            record.write_bytes(rebind)
        return 0, ""

    def hub(path, body=None):
        assert path == "/api/ready"
        return {"ready": ready}

    monkeypatch.setattr(guest, "ETC", etc)
    monkeypatch.setattr(guest, "RECORD", record)
    monkeypatch.setattr(guest, "command", command)
    monkeypatch.setattr(guest, "hub", hub)
    monkeypatch.setattr(guest, "mode", lambda expected: expected)
    monkeypatch.setattr(guest, "installed", lambda expression: "True")
    return guest.toggles("bound-off")


def test_a_refused_toggle_and_a_ready_hub_pass(tmp_path, monkeypatch):
    lifecycle_cases.check_bound_off(_run(tmp_path, monkeypatch))


@pytest.mark.parametrize("answers, message", [
    ({"disable": (0, "")}, "did not report its refusal"),
    ({"save": True}, "settings changed"),
    ({"rebind": dm.render(replace(BOUND, generation=4))}, "changed the mode record"),
    ({"rebind": dm.render(replace(BOUND, database_name="other", epoch=8))}, "changed the mode record"),
    ({"rebind": dm.render(replace(BOUND, epoch=6))}, "changed the mode record"),
    ({"rebind": _RISEN.replace(b">8</epoch>", b">9</epoch>")}, "changed the mode record"),
    ({"rebind": b"rewritten"}, "changed the mode record"),
    ({"ready": False}, "not ready"),
], ids=["toggle-allowed", "settings-saved", "generation", "database", "epoch-fell", "checksum", "not-a-record",
        "not-ready"])
def test_each_fault_fails_the_case(tmp_path, monkeypatch, answers, message):
    with pytest.raises(RuntimeError, match=message):
        _run(tmp_path, monkeypatch, **answers)


def test_a_result_without_readiness_is_not_accepted(tmp_path, monkeypatch):
    row = _run(tmp_path, monkeypatch)
    del row["ready"]
    with pytest.raises(KeyError):
        lifecycle_cases.check_bound_off(row)


def test_binding_is_refused_before_enterprise_has_its_record(monkeypatch):
    def mode(expected):
        raise RuntimeError(f"expected {expected}, found HOME")

    ran = []  # commands the bind step started
    monkeypatch.setattr(guest, "mode", mode)
    monkeypatch.setattr(guest, "command", lambda *argv, **kw: ran.append(argv))
    with pytest.raises(RuntimeError, match="found HOME"):
        guest.bind()
    assert not ran


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_the_bound_fixture_is_ready_on_a_real_database(hub, pg_cluster, pg_template_db, inventory_api, monkeypatch):
    import psycopg
    import sw_pg

    name = "t057_" + uuid4().hex  # a private copy of the migrated database
    units = Units(hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT)  # the writers that run before the bind
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: hub))
    monkeypatch.setattr(conversion_freeze, "_systemctl", units.run)
    monkeypatch.setattr(conversion_freeze, "_is_active", units.active)
    (hub.etc / "config.json").write_text('{"port": 8443, "server_name": "Fixture Hub", "inventory_backend": "native"}',
                                         encoding="utf-8")
    config._invalidate_load_cache()
    store.reset_for_tests()
    sw_pg._clone_database(pg_cluster, pg_template_db, name, psycopg, psycopg.sql)
    try:
        sw_pg.write_database_xml(hub.etc, pg_cluster, name)
        exec(guest.BIND, {})
        config._invalidate_load_cache()
        record = dm.read_mode().record
        assert record.mode == dm.ENTERPRISE_PG and (hub.etc / config.SPLIT_MARKER).exists()
        assert config.load_raw()["server_name"] == "Fixture Hub"
        assert units.running == {hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT}  # stopped, then started again
        assert ("restart", hostlayout.DATASTORE_CHECK_UNIT) in units.calls
        with psycopg.connect(pg_cluster.conninfo(name)) as admin:
            assert admin.execute("SELECT minimum_release IS NOT NULL, cutover_id::text FROM sw_meta.datastore_singleton"
                                 ).fetchone()[0]
        # The inventory service as it starts after the bind, asked by the Hub's own readiness probe.
        provider = native_inventory_service._backend()()  # the store the service's start picks in this mode
        try:
            app = native_inventory_service.create_app(hub.inventory / "inventory.db", provider=provider)
            with TestClient(app, base_url="http://localhost") as client:
                monkeypatch.setattr(readiness.urllib.request, "build_opener", lambda *handlers: SimpleNamespace(
                    open=lambda url, timeout: nullcontext(SimpleNamespace(status=client.get("/ready").status_code))))
                monkeypatch.setattr(readiness, "_cache", None)
                assert readiness.probe() == {"ready": True, "mode": dm.ENTERPRISE_PG}
        finally:
            provider.close()
    finally:
        store.reset_for_tests()
        dm.forget_cache()
        sw_pg._drop_database(pg_cluster, name, psycopg, psycopg.sql)
