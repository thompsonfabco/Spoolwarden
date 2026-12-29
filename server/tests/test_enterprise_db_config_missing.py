"""Enterprise on and no database.xml: every store open fails closed.

Each path that opens a database connection raises StoreUnavailable with reason `config_missing` and writes one
`enterprise.db_config_missing` event to the audit spool (no database can be reached without the file). None of
them looks for a host cluster (pg_lsclusters) or tries a default socket or port: nothing connects anywhere."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from spoolwarden import config, datastore_mode, event_kinds
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import admin_ops, audit_spool, cluster, conninfo, drill, health, pool, restore
from spoolwarden.enterprise.store.errors import StoreUnavailable

KIND = "enterprise.db_config_missing"


@pytest.fixture
def no_db_xml(tmp_path, monkeypatch, provision_audit_parent):
    """Enterprise on, FK_ETC without database.xml, and every way out of the process recorded instead of taken."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_DRILL_TMP", str(tmp_path / "drill"))
    (tmp_path / "drill").mkdir()
    provision_audit_parent()
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    assert not conninfo.database_xml_path().exists()

    calls: list[str] = []

    def _no_cluster(*_a, **_k):
        calls.append("cluster lookup")
        return []

    def _no_run(cmd, *_a, **_k):
        calls.append(f"subprocess {cmd!r}")
        raise AssertionError(f"no subprocess may run: {cmd!r}")

    def _no_connect(*_a, **_k):
        calls.append("connect")
        raise AssertionError("no connection may be opened")

    monkeypatch.setattr(cluster, "list_clusters", _no_cluster)
    monkeypatch.setattr(cluster, "cluster_info", lambda *a, **k: _no_cluster())
    monkeypatch.setattr(subprocess, "run", _no_run)
    # the Enterprise extra is installed wherever these tests run (pyproject `enterprise`); a missing driver fails
    import psycopg
    import psycopg_pool

    monkeypatch.setattr(psycopg, "connect", _no_connect)
    monkeypatch.setattr(psycopg_pool.ConnectionPool, "open", lambda self, *a, **k: _no_connect())
    monkeypatch.setattr(conninfo, "_MISSING_REPORTED", set())
    store.reset_for_tests()
    yield calls
    store.reset_for_tests()


def _spooled() -> list[dict]:
    """The config_missing events in the spool this process writes to."""
    source = "root" if getattr(os, "geteuid", lambda: -1)() == 0 else "service"
    d = audit_spool.spool_dir(source)
    if not d.is_dir():
        return []
    out = []
    for f in sorted(d.iterdir()):
        if f.name.startswith(".") or not f.name.endswith(".xml"):
            continue
        ev = audit_spool._parse_spool_xml(f.read_bytes())
        if ev["kind"] == KIND:
            out.append(ev)
    return out


def _openers(tmp_path: Path):
    yield from ((f"open_store({p})", lambda p=p: pool.open_store(p))
                for p in ("service", "web", "helper", "owner", "backup"))
    yield "store.get(service)", lambda: store.get("service")
    yield "restore.default_live_conninfo", lambda: restore.default_live_conninfo("backup")
    yield "restore.dump_to_file", lambda: restore.dump_to_file(tmp_path / "out" / "x.dump")
    yield "health._open_owner_conn", health._open_owner_conn
    yield "admin_ops.open_owner_connection", admin_ops.open_owner_connection


def test_the_kind_is_in_the_catalogue_and_a_security_kind():
    assert event_kinds.get(KIND) is not None
    assert event_kinds.is_security(KIND)


def test_every_store_open_fails_closed_with_the_reason_and_one_event(no_db_xml, tmp_path):
    for label, opener in _openers(tmp_path):
        conninfo._MISSING_REPORTED.clear()
        before = len(_spooled())
        with pytest.raises(StoreUnavailable) as err:
            opener()
        assert err.value.reason == "config_missing", (label, err.value, err.value.reason)
        evs = _spooled()
        assert len(evs) == before + 1, f"{label} wrote {len(evs) - before} events"
        assert evs[-1]["severity"] == "bad"
        assert evs[-1]["data"]["reason"] == "config_missing"
        assert evs[-1]["data"]["path"] == str(conninfo.database_xml_path())
    assert no_db_xml == [], f"a path left the process: {no_db_xml}"


def test_the_drill_fails_closed_without_a_cluster_lookup(no_db_xml):
    res = drill.run_drill()
    assert res.ok is False
    assert "configuration not found" in res.reason
    assert len(_spooled()) == 1
    assert no_db_xml == [], f"a path left the process: {no_db_xml}"


def test_one_event_per_process_until_the_file_is_back(no_db_xml):
    for _ in range(3):
        with pytest.raises(StoreUnavailable):
            pool.open_store("service")
    assert len(_spooled()) == 1
    assert no_db_xml == []


def test_a_first_install_without_a_database_yet_writes_no_event(no_db_xml, monkeypatch):
    """The record says HOME: no database was ever set up, so none is missing."""
    home = datastore_mode.ModeState(datastore_mode.HOME)     # what a first install's record says
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: home)
    assert conninfo.config_missing_refusal(process="owner").reason == "config_missing"
    assert _spooled() == []


def test_enterprise_off_still_refuses_but_writes_no_event(no_db_xml):
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": False}})
    with pytest.raises(StoreUnavailable) as err:
        restore.default_live_conninfo("backup")
    assert err.value.reason == "config_missing"
    assert _spooled() == []
    for source in ("root", "service"):            # no spool file, and no spool folder either
        assert not audit_spool.spool_dir(source).exists(), audit_spool.spool_dir(source)
    assert no_db_xml == []


def test_no_fallback_socket_or_port_is_left_in_the_openers():
    """The removed fallbacks named the other project's cluster socket and ports; none may come back."""
    src = (Path(restore.__file__).parent / "models.py").read_text(encoding="utf-8")
    body = src[src.index("def _build_conninfo_for_role"):src.index("def _params_from_conn")]
    assert "cluster_info" not in body
    src = (Path(health.__file__).parent / "pg_checks.py").read_text(encoding="utf-8")
    body = src[src.index("def _owner_connect_kwargs"):src.index("def _open_owner_conn")]
    assert "/run/spoolwarden-db" not in body and "5433" not in body
    src = Path(admin_ops.__file__).read_text(encoding="utf-8")
    body = src[src.index("def _owner_connect_kwargs"):src.index("def open_owner_connection")]
    assert "cluster_info" not in body
