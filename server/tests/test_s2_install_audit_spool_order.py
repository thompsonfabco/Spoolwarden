"""RTA-X0042: the audit spool is drained in the order the chain was linked, not in the order of the file names."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from spoolwarden.enterprise import store as store_pkg
from spoolwarden.enterprise.store import audit_spool
from spoolwarden.enterprise.store.repos import events as events_repo

EV = {"severity": "info", "subject": None, "actor": None}      # the fields every spooled event needs
T0 = datetime(2026, 12, 11, 22, 0, 0, tzinfo=timezone.utc)      # a whole second, as a settings change is stamped


@pytest.fixture
def drained(tmp_path, monkeypatch, provision_audit_parent):
    """The drain with the database left out: what it appended, and every broken-chain report it made."""
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    provision_audit_parent()
    out = {"appended": [], "broken": []}

    class Cursor:
        def execute(self, sql):
            if sql != "SELECT pg_catalog.current_database()":
                raise ValueError(sql)

        def fetchone(self):
            return ("spoolwarden",)

    @contextmanager
    def tx_of(store, source):
        from types import SimpleNamespace
        yield SimpleNamespace(cur=Cursor())

    def broken(store, **kw):
        source = kw["source"]
        with tx_of(store, source) as tx:
            target = audit_spool._verify_drain(tx.cur, audit_spool.spool_dir(source))
            out["broken"].append(kw["reason"])
            return target

    def append(tx, **kw):
        out["appended"].append(kw["kind"])
        return len(out["appended"])

    monkeypatch.setattr(store_pkg, "get", lambda name="service": object())
    monkeypatch.setattr(audit_spool, "_open_drain_tx", tx_of)
    monkeypatch.setattr(events_repo, "append_via_api", append)
    monkeypatch.setattr(audit_spool, "_emit_spool_broken", broken)
    return out


def test_x0042_events_spooled_out_of_name_order_drain_without_a_broken_chain(drained):
    audit_spool.spool_event(kind="a.first", at=T0 + timedelta(seconds=5, microseconds=123456), source="service", **EV)
    audit_spool.spool_event(kind="b.second", at=T0, source="service", **EV)       # linked second, its name sorts first
    audit_spool.spool_event(kind="c.third", at=T0 + timedelta(seconds=7), source="service", **EV)
    assert audit_spool.drain(source="service") == (3, 0)
    assert drained["broken"] == []
    assert drained["appended"] == ["a.first", "b.second", "c.third"]


def test_x0042_a_file_missing_from_the_chain_is_still_reported(drained):
    audit_spool.spool_event(kind="a.first", at=T0, source="service", **EV)
    audit_spool.spool_event(kind="b.second", at=T0 + timedelta(seconds=1), source="service", **EV)
    audit_spool.spool_event(kind="c.third", at=T0 + timedelta(seconds=2), source="service", **EV)
    middle = sorted(audit_spool.spool_dir("service").glob("*Z-*.xml"))[1]
    middle.unlink()
    assert audit_spool.drain(source="service") == (2, 1)
    assert drained["broken"] == ["chain_gap"]
