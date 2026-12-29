"""The bound-off lifecycle case (AT05-7) as far as it can be checked without a guest: the harness judgments with the
guest's commands replaced, and its prepare and toggle steps against a real database with the case's own mode()."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from at02 import lifecycle_cases
from fakes import serving
from spoolwarden import apply, config, hostlayout, inventory_backends, modules, native_inventory_service, pairing, readiness, status, storage
from spoolwarden import datastore_mode as dm, datastore_status
from spoolwarden.apply import executor
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import activation_archive, conversion_freeze
from spoolwarden.enterprise.store.health import probes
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
         ready=True, rebind=b"", disable_seconds=1):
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
            if timeout < disable_seconds:
                raise subprocess.TimeoutExpired(argv, timeout)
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
    ({"rebind": dm.render(replace(BOUND, cutover_id="d" * 32, epoch=8))}, "changed the mode record"),
    ({"rebind": dm.render(replace(BOUND, system_identifier="8", epoch=8))}, "changed the mode record"),
    ({"rebind": dm.render(replace(BOUND, changed_at="2026-12-23T00:00:01Z", epoch=8))}, "changed the mode record"),
    ({"rebind": dm.render(replace(BOUND, release="0.8.2", epoch=8))}, "changed the mode record"),
    ({"rebind": dm.render(replace(BOUND, epoch=6))}, "changed the mode record"),
    ({"rebind": _RISEN.replace(b">8</epoch>", b">9</epoch>")}, "changed the mode record"),
    ({"rebind": b"rewritten"}, "changed the mode record"),
    ({"ready": False}, "not ready"),
], ids=["toggle-allowed", "settings-saved", "generation", "database", "cutover", "system", "changed-at",
        "release", "epoch-fell", "checksum", "not-a-record",
        "not-ready"])
def test_each_fault_fails_the_case(tmp_path, monkeypatch, answers, message):
    with pytest.raises(RuntimeError, match=message):
        _run(tmp_path, monkeypatch, **answers)


def test_an_allowed_toggle_that_runs_a_whole_apply_fails_on_the_refusal_check(tmp_path, monkeypatch):
    """The toggle control: the allowed disable applies for minutes and saves the settings; the case must not end on its
    command's time limit instead."""
    with pytest.raises(RuntimeError, match="did not report its refusal"):
        _run(tmp_path, monkeypatch, disable=(0, ""), save=True, disable_seconds=600)


def test_a_result_without_readiness_is_not_accepted(tmp_path, monkeypatch):
    row = _run(tmp_path, monkeypatch)
    del row["ready"]
    with pytest.raises(KeyError):
        lifecycle_cases.check_bound_off(row)


@pytest.mark.parametrize("found", [dm.LEGACY_SPLIT, dm.ENTERPRISE_PG])
def test_prepare_starts_from_a_home_hub_only(monkeypatch, found):
    ran = []  # commands the prepare step started
    monkeypatch.setattr(guest, "installed", lambda expression: found)
    monkeypatch.setattr(guest, "command", lambda *argv, **kw: ran.append(argv))
    with pytest.raises(RuntimeError, match=f"expected HOME, found {found}"):
        guest.bind()
    assert not ran


def own_work_folder(monkeypatch, folder: Path) -> None:
    """The conversion's work folder, both where it is read by name and where it is a default."""
    monkeypatch.setattr(conversion_freeze, "WORK", folder)
    monkeypatch.setitem(conversion_freeze.conversion.__wrapped__.__kwdefaults__, "work", folder)


def switch_enterprise_on(monkeypatch, archive: Path) -> None:
    """What `modules enable enterprise` does to the record and the stores: the apply's own record and activation steps
    under its lock. The database cluster is the caller's database.xml; no unit is really started."""
    monkeypatch.setattr(activation_archive, "ARCHIVE", archive)
    own_work_folder(monkeypatch, archive.parent / "conversion-work")
    def finish(*args, **kwargs) -> list:                # the real one asks a serving Hub; the run ends all the same
        datastore_status.publish("finished")
        conversion_freeze.run_file().unlink(missing_ok=True)
        return []

    monkeypatch.setattr(activation_archive, "finish", finish)
    monkeypatch.setattr(executor, "_after_activation", lambda rest: rest)   # no backup timer: it is a system unit
    monkeypatch.delenv(executor.NO_FRESH_ACTIVATION, raising=False)
    apply.execute([apply.Action(kind) for kind in ("datastore_record", "datastore_recompute",
                                                   "datastore_activate_fresh")], run=lambda command: None, root=Path("/"))
    dm.forget_cache()
    config._invalidate_load_cache()


@pytest.fixture
def home_hub(hub, pg_cluster, pg_template_db, monkeypatch):
    """A HOME Hub with empty stores and a migrated database of its own that the enable may bind."""
    import psycopg
    import sw_pg

    name = "t057_" + uuid4().hex  # a private copy of the migrated database
    units = Units(hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT)  # the writers that run before the activation
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: hub))
    monkeypatch.setattr(conversion_freeze, "_systemctl", units.run)
    monkeypatch.setattr(conversion_freeze, "_is_active", units.active)
    with dm.record_lock():
        dm.write_record(dm.transition(dm.read_mode().record, dm.HOME))
    cfg = modules.set_mode(config._merge(config.DEFAULTS, {"port": 8443, "server_name": "Fixture Hub",
                                                           "inventory_backend": "native"}), "server")
    config.save(cfg)
    native_inventory_service.init_empty(hub.inventory / "inventory.db", hub.inventory / "inventory-meta.db")

    def enable() -> None:
        """The settings and the cluster `modules enable enterprise` makes before its apply."""
        config.save({**cfg, "modules": {**cfg["modules"], "enterprise": True}})
        sw_pg.write_database_xml(hub.etc, pg_cluster, name)

    store.reset_for_tests()
    sw_pg._clone_database(pg_cluster, pg_template_db, name, psycopg, psycopg.sql)
    try:
        yield SimpleNamespace(source=hub, units=units, database=name, enable=enable)
    finally:
        store.reset_for_tests()
        dm.forget_cache()
        sw_pg._drop_database(pg_cluster, name, psycopg, psycopg.sql)


def _guest_on(monkeypatch, tmp_path, home_hub) -> list:
    """The guest script on that Hub: its mode() is the real one, evaluated here; its commands run the product's steps.
    Returns the commands it ran."""
    ran = []  # the CLI commands the case started

    def command(*argv, timeout=90, success=True):
        ran.append(argv[1:])
        if argv[1:3] == ("locations", "add"):
            saved = storage.load() or storage.migrate(config.load())
            saved.locations.append(storage.Location(argv[3]))
            storage.save(saved)
        elif argv[1:4] == ("modules", "enable", "enterprise"):
            home_hub.enable()
            switch_enterprise_on(monkeypatch, tmp_path / "archive")
        return 0, ""

    def installed(expression):
        dm.forget_cache()
        return str(eval(expression, {"config": config}))

    monkeypatch.setattr(guest, "command", command)
    monkeypatch.setattr(guest, "installed", installed)
    return ran


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_the_prepare_step_leaves_a_ready_hub_on_its_database(home_hub, inventory_api, monkeypatch, tmp_path):
    ran = _guest_on(monkeypatch, tmp_path, home_hub)
    guest.bind()                                        # the case's own mode() before and after
    assert ran == [("modules", "enable", "enterprise", "--yes")]
    hub = home_hub.source
    assert dm.read_mode().mode == dm.ENTERPRISE_PG and (hub.etc / config.SPLIT_MARKER).exists()
    # The inventory service as it starts after the activation, asked by the Hub's own readiness probe.
    store.reset_for_tests()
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


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_the_toggle_step_stays_split_because_of_the_owners_record(home_hub, monkeypatch, tmp_path):
    ran = _guest_on(monkeypatch, tmp_path, home_hub)
    for name, value in (("writer_probe", None), ("observed", {}), ("expect_off", "LEGACY_SPLIT")):
        monkeypatch.setattr(guest, name, lambda *args, value=value: value)    # these need the guest's systemd
    assert guest.toggles("toggle")["mode"] == "LEGACY_SPLIT"
    assert ran == [("locations", "add", guest.OWNER_LOCATION), ("modules", "enable", "enterprise", "--yes"),
                   ("modules", "disable", "enterprise", "--yes")]


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_a_fresh_activation_asks_for_no_look(home_hub, monkeypatch, tmp_path):
    """F76: a healthy Hub right after the enable has no row that needs a look; on a later day the missing backup is
    the one that does."""
    home_hub.enable()
    # 16 as on Ubuntu 24.04: a test server below this computer's default would be a row of its own
    monkeypatch.setattr(probes, "_distro_default_pg_major", lambda: 16)
    monkeypatch.setattr(probes, "_measure_disk_percent", lambda *_a, **_k: 10.0)    # not how full this computer's disk is
    provider = None                                     # the inventory's store, open once the Hub is bound
    server = None                                       # the inventory service, on a free port
    try:
        cfg = config.load()
        cfg["modules"]["ai_intake"] = False             # no Anthropic key to ask for
        config.save(cfg)
        switch_enterprise_on(monkeypatch, tmp_path / "archive")
        store.reset_for_tests()
        assert dm.read_mode().mode == dm.ENTERPRISE_PG
        provider = native_inventory_service._backend()()
        server = serving.start(native_inventory_service.create_app(home_hub.source.inventory / "inventory.db",
                                                                   provider=provider))
        monkeypatch.setattr(inventory_backends, "NATIVE_URL", server.url)
        modules.native_settings(cfg)
        config.save(cfg)
        monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")    # the fixture has no units to ask systemd about
        (home_hub.source.etc / "cert.pem").write_bytes(b"cert")
        monkeypatch.setattr(pairing, "fingerprint", lambda pem: "ab" * 32)

        def asked() -> tuple[dict, list]:
            rows = list(status.rows(live_key=False))
            return {r.key: r for r in rows}, [r.key for r in rows if r.state == status.FAIL]

        found, failed = asked()
        assert failed == [], [(r.text, r.fix) for r in found.values() if r.state == status.FAIL]
        assert found["hub.backup"].state == status.INFO
        assert "sudo spoolwarden backup create" in found["hub.backup"].text
        monkeypatch.setattr(status, "BACKUP_FIRST_DAY", timedelta(0))
        found, failed = asked()
        assert failed == ["hub.backup"] and found["hub.backup"].fix == "sudo spoolwarden backup create"
    finally:
        if server is not None:
            server.stop()
        if provider is not None:
            provider.close()
