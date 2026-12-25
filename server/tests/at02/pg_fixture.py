"""Disposable local PostgreSQL targets for the Linux datastore acceptance cases."""
from __future__ import annotations

import importlib.util
import os
import shutil
from xml.etree import ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import conninfo, restore as pg_restore, server_ca
from spoolwarden.envnames import new_name


def load_rig():
    """Load the PostgreSQL helper supplied alongside the test export."""
    if os.name != "posix" or os.geteuid() == 0:
        pytest.fail("Run the PostgreSQL rig as the non-root Linux testbox user")
    directory = Path(os.environ["AT02_RIG_DIR"]).resolve(strict=True)
    spec = importlib.util.spec_from_file_location("at02_rig", directory / "rig_lib.py")
    rig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rig)
    ddl = Path(__file__).resolve().parents[3] / "docs/architecture/datastore_singleton.sql"
    assert rig.SINGLETON_DDL_PATH.read_bytes() == ddl.read_bytes()
    return rig


@contextmanager
def authority(tmp_path, monkeypatch):
    """Isolate both the in-process authority and the inherited test hook."""
    with monkeypatch.context() as patch:
        path = tmp_path / "authority" / dm.RECORD_NAME
        patch.setattr(dm, "record_path", lambda: path)
        patch.setenv("SPOOLWARDEN_TEST_DATASTORE_RECORD", str(path))
        dm.forget_cache()
        dm.ensure_folder()
        try:
            yield
        finally:
            dm.forget_cache()


def bind(primary, epoch):
    """Bind to the source of a copy, never to identity obtained from the copy."""
    record = dm.transition(None, dm.ENTERPRISE_PG, database_name=primary["database"],
                           system_identifier=primary["system_identifier"],
                           cutover_id=primary["cutover_id"], epoch=epoch)
    assert record.generation == primary["generation"]
    with dm.record_lock():
        dm.write_record(record)
    assert dm.read_mode().record == record
    return record


def checked_xml(root):
    """Reject inherited config overrides and symlink escapes before any write or removal."""
    xml = conninfo.database_xml_path()
    if not xml.resolve().is_relative_to(root.resolve(strict=True)) or xml.is_symlink():
        pytest.fail("database.xml must be inside the isolated test directory")
    return xml


def pin_etc(root, patch, directory="etc"):
    for name in ("FK_ETC", new_name("FK_ETC")):  # both generations: some fixtures still read the older one
        patch.setenv(name, str(root / directory))
    xml = checked_xml(root)
    assert xml == root / directory / "enterprise" / "database.xml"
    return xml


@pytest.fixture(autouse=True)
def isolated_pg_paths(tmp_path, monkeypatch, _isolate_paths):
    # pg_db writes via the legacy settings alias before the test body, while config prefers SPOOLWARDEN_ETC.
    pin_etc(tmp_path, monkeypatch, "pg-etc").parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)


def point_at(root, port):
    xml = checked_xml(root)
    xml.parent.mkdir(parents=True, exist_ok=True)
    xml.write_text(f'<enterprise-database><server mode="local" host="127.0.0.1" port="{port}" '
                   'dbname="spoolwarden"/></enterprise-database>\n', encoding="utf-8")
    assert conninfo.load_config().port == port
    return xml


@contextmanager
def _outage(case, tmp_path, monkeypatch):
    rig = load_rig()
    bins = rig._pg_bins()
    stage = tmp_path / "outage"
    owner = uuid4().hex
    rig._init_stage_marker(stage, owner)
    try:
        with authority(tmp_path, monkeypatch):
            pin_etc(tmp_path, monkeypatch, "outage-etc")
            data, port, _, primary, _ = rig._setup_primary(bins, stage)
            record = bind(primary, primary["epoch"])
            xml = point_at(tmp_path, port)
            assert dm.probe_database(xml)[0] == dm.DB_ROW
            if case == "AT02-1":
                assert rig.remove_database_xml(checked_xml(tmp_path).parent.parent)["existed_before"]
                assert not xml.exists()
            else:
                assert case == "AT02-2"
                rig._stop_cluster(bins["pg_ctl"], data, mode="fast")
                assert xml.exists() and not (data / "postmaster.pid").exists()
            assert dm.probe_database(xml)[0] == dm.DB_NO_ANSWER
            yield case
            assert dm.read_mode().record == record
    finally:
        rig.teardown_stage(stage, owner=owner)


@pytest.fixture(params=["AT02-1", "AT02-2"])
def unavailable_pg(request, tmp_path, monkeypatch):
    with _outage(request.param, tmp_path, monkeypatch) as case:
        yield case


@pytest.fixture
def stopped_pg(tmp_path, monkeypatch):
    with _outage("AT02-2", tmp_path, monkeypatch) as case:
        yield case


def _product_cluster(rig, bins, home):
    """A running cluster whose `spoolwarden` database has the whole product schema and no identity row."""
    import psycopg
    from spoolwarden.enterprise.store import migrate, remote

    # `home` is one level below the stage: the rig looks for the stage's marker two levels above a socket folder
    # whose path is too long
    data, sock = home / "pgdata", home / "sock"
    rig._init_cluster(bins["initdb"], data)
    port = rig._start_cluster(bins["pg_ctl"], data, sock)
    rig._psql_file(bins["psql"], port, "postgres", rig._bootstrap_sql_path().read_text(encoding="utf-8"))
    rig._psql_query(bins["psql"], port, "spoolwarden", "\n".join(remote.render_catalog_acl(remote.DEFAULT_ROLES)))
    with psycopg.connect(host="127.0.0.1", port=port, dbname="spoolwarden", user="sw_owner") as conn:
        migrate.run_migrations(conn, pre_dump=False)
    return data, sock, port


@contextmanager
def second_cluster(root, *, remote, source=None):
    """A second installation, either freshly provisioned or bound behind a pinned TLS connection."""
    from test_enterprise_pg_remote import _generate_tls_pki

    rig = load_rig()
    bins = rig._pg_bins()
    stage = root / "second"
    owner = uuid4().hex
    rig._init_stage_marker(stage, owner)
    try:
        if source:
            (stage / "dumps").mkdir()
            copy, _ = rig._setup_4a_logical_copy(bins, stage, source["port"], source["system_identifier"], True)
            data, port = Path(copy["pgdata"]), copy["port"]
            rig._psql_query(bins["psql"], port, "spoolwarden",
                            "CREATE ROLE at02_delegate LOGIN INHERIT; GRANT sw_service_w TO at02_delegate; "
                            "GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO at02_delegate;")
        elif remote:
            data, port, _, _, _ = rig._setup_primary(bins, stage)
        else:
            data, _, port = _product_cluster(rig, bins, stage / "unbound")
        if remote:
            rig._stop_cluster(bins["pg_ctl"], data, mode="fast")
            hostname = "pg.remote.test"
            directory = stage / "tls"
            pki = _generate_tls_pki(directory, hostname, ["sw_owner", "sw_helper_r", "at02_delegate"])
            for name in ("owner", "helper_r", "service_w"):
                role = "at02_delegate" if name == "service_w" else f"sw_{name}"
                for suffix in ("crt", "key"):
                    shutil.copy(directory / f"{role}.{suffix}", directory / f"{name}.{suffix}")
            with (data / "postgresql.conf").open("a", encoding="utf-8") as stream:
                stream.write("\nssl = on\n")
                for field, key in (("ca", "ca"), ("cert", "server_crt"), ("key", "server_key")):
                    path = str(pki[key]).replace("'", "''")
                    stream.write(f"ssl_{field}_file = '{path}'\n")
            hba = data / "pg_hba.conf"
            hba.write_text("hostssl spoolwarden sw_owner,sw_helper_r,at02_delegate 127.0.0.1/32 cert\n"
                           "host all sw_owner,sw_helper_r,at02_delegate 127.0.0.1/32 reject\n"
                           + hba.read_text(encoding="utf-8"), encoding="utf-8")
            port = rig._start_cluster(bins["pg_ctl"], data, data.parent / "sock")
            cfg = ET.Element("enterprise-database", version="1")
            ET.SubElement(cfg, "server", mode="remote", host=hostname, hostaddr="127.0.0.1",
                          port=str(port), sslmode="verify-full", sslrootcert=str(pki["ca"]),
                          auth="cert", credentials_dir=str(directory))
            if source:
                ET.SubElement(cfg, "roles", service_w="at02_delegate")
            xml = checked_xml(root)
            xml.parent.mkdir(parents=True, exist_ok=True)
            xml.write_bytes(ET.tostring(cfg))
            server_ca.sync(str(pki["ca"]))   # the Hub connects with its own copy
            assert dm.probe_database(xml)[0] == dm.DB_ROW
            if not source:
                assert "cutover row" in pg_restore.destination_refusal()
        else:
            xml = point_at(root, port)
            assert dm.probe_database(xml)[0] == dm.DB_NO_ROW
            assert not pg_restore.destination_refusal()
        before = rig._inspect_state(bins["psql"], port)
        yield before
        assert rig._inspect_state(bins["psql"], port) == before
    finally:
        rig.teardown_stage(stage, owner=owner)


@contextmanager
def tls_service_hub(root):
    """A full-schema database on a cluster of its own that serves only TLS and client certificates: the service reads
    as `sw_service_r` and writes as the delegate role `at02_delegate`, a member of `sw_service_w` that ops.process_role
    names for the `service_w` process. The pool opens a store with both logins, so both need a certificate."""
    from test_enterprise_pg_remote import _generate_tls_pki

    rig = load_rig()
    bins = rig._pg_bins()
    stage = root / "tls-hub"
    owner = uuid4().hex
    rig._init_stage_marker(stage, owner)
    try:
        data, sock, port = _product_cluster(rig, bins, stage / "hub")
        rig._psql_query(bins["psql"], port, "spoolwarden",
                        "INSERT INTO sw_meta.datastore_singleton(cutover_id, generation, epoch) VALUES ('c-1', 1, 7); "
                        "CREATE ROLE at02_delegate LOGIN INHERIT; GRANT sw_service_w TO at02_delegate; "
                        "UPDATE ops.process_role SET role = 'at02_delegate' WHERE process = 'service_w';")
        primary = rig._inspect_state(bins["psql"], port)
        rig._stop_cluster(bins["pg_ctl"], data, mode="fast")
        directory, hostname = stage / "tls", "pg.remote.test"
        pki = _generate_tls_pki(directory, hostname, ["sw_service_r", "at02_delegate"])
        for name, role in (("service_r", "sw_service_r"), ("service_w", "at02_delegate")):
            for suffix in ("crt", "key"):
                shutil.copy(directory / f"{role}.{suffix}", directory / f"{name}.{suffix}")
        with (data / "postgresql.conf").open("a", encoding="utf-8") as stream:
            stream.write("\nssl = on\n")
            for field, key in (("ca", "ca"), ("cert", "server_crt"), ("key", "server_key")):
                stream.write(f"ssl_{field}_file = '{pki[key]}'\n")
        hba = data / "pg_hba.conf"
        hba.write_text("hostssl spoolwarden sw_service_r,at02_delegate 127.0.0.1/32 cert\n"
                       "host all sw_service_r,at02_delegate 127.0.0.1/32 reject\n"
                       + hba.read_text(encoding="utf-8"), encoding="utf-8")
        port = rig._start_cluster(bins["pg_ctl"], data, sock)
        cfg = ET.Element("enterprise-database", version="1")
        ET.SubElement(cfg, "server", mode="remote", host=hostname, hostaddr="127.0.0.1", port=str(port),
                      sslmode="verify-full", sslrootcert=str(pki["ca"]), auth="cert", credentials_dir=str(directory))
        ET.SubElement(cfg, "roles", service_w="at02_delegate")
        xml = checked_xml(root)
        xml.parent.mkdir(parents=True, exist_ok=True)
        xml.write_bytes(ET.tostring(cfg))
        server_ca.sync(str(pki["ca"]))
        assert dm.probe_database(xml)[0] == dm.DB_ROW
        yield {"xml": xml, "port": port, "ca": pki["ca"], "tls": directory, "host": hostname, "state": primary}
    finally:
        rig.teardown_stage(stage, owner=owner)
