"""The bound-off lifecycle case (AT05-7) as far as it can be checked without a guest: the harness judgments with the
guest's commands replaced, and the bind step's writes against the migrated schema."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest

from at02 import lifecycle_cases
from spoolwarden import config, datastore_mode
from test_datastore_ready import bound_database  # noqa: F401 - shared PostgreSQL fixture

_SOURCE = Path(__file__).resolve().parents[2] / "tools" / "at02" / "lifecycle_guest.py"  # the guest script
_SPEC = importlib.util.spec_from_file_location("at02_lifecycle_guest", _SOURCE)  # it is not part of a package
guest = importlib.util.module_from_spec(_SPEC)  # the loaded guest script
_SPEC.loader.exec_module(guest)


def _run(tmp_path, monkeypatch, *, disable=(1, "turning Enterprise off is the uninstall flow"), save=False,
         ready=True, rebind=False):
    """The case's measured part on a stand-in installation; each argument is one way the product could answer."""
    etc = tmp_path / "etc"  # stands for the installed settings folder
    etc.mkdir()
    for name in ("config.xml", "config.json"):
        (etc / name).write_bytes(b"enterprise on")
    record = tmp_path / "datastore-mode.xml"  # stands for the mode record
    record.write_bytes(b"bound")

    def command(*argv, timeout=90, success=True):
        if "disable" in argv:
            if save:
                (etc / "config.xml").write_bytes(b"enterprise off")
            return disable
        if rebind:
            record.write_bytes(b"rewritten")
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
    ({"rebind": True}, "changed the mode record"),
    ({"ready": False}, "not ready"),
], ids=["toggle-allowed", "settings-saved", "record-changed", "not-ready"])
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


def test_the_bind_insert_fits_the_migrated_schema(pg_cluster, pg_template_db):
    import psycopg
    import sw_pg

    name = "t057_" + uuid4().hex  # a private copy of the migrated database
    sw_pg._clone_database(pg_cluster, pg_template_db, name, psycopg, psycopg.sql)
    try:
        cutover = uuid4().hex  # the identity the insert writes
        with psycopg.connect(pg_cluster.conninfo(name)) as admin:
            admin.execute("SET ROLE sw_owner")
            admin.execute(guest.BIND_SQL.format(cutover=cutover, generation=3))
            assert admin.execute("SELECT cutover_id, generation, epoch FROM sw_meta.datastore_singleton"
                                 ).fetchall() == [(cutover, 3, 1)]
            with pytest.raises(psycopg.errors.UniqueViolation):
                admin.execute(guest.BIND_SQL.format(cutover=uuid4().hex, generation=4))
    finally:
        sw_pg._drop_database(pg_cluster, name, psycopg, psycopg.sql)


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_the_seeded_settings_are_what_a_bound_hub_reads(bound_database, tmp_path):
    etc = tmp_path / "etc"  # the fixture's settings folder
    (etc / "config.json").write_text('{"port": 8443, "server_name": "Fixture Hub"}', encoding="utf-8")
    config._invalidate_load_cache()
    with pytest.raises(datastore_mode.DatastoreRefused, match="not in its database"):
        config.load_raw()
    exec(guest.SEED, {})
    config._invalidate_load_cache()
    assert config.load_raw() == {"port": 8443, "server_name": "Fixture Hub"}
