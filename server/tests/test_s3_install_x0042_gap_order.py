"""RTA-X0042 (review note): after a real gap in the audit spool's chain, the files the walk from the drained head cannot
reach are still drained in the order they were linked, so one gap is reported once, not once per file whose name sorts
out of link order."""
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


def _lose(kind: str) -> None:
    for f in audit_spool.spool_dir("service").glob("*Z-*.xml"):
        if kind.encode() in f.read_bytes():
            f.unlink()


def test_x0042_after_a_gap_the_rest_still_drains_in_chain_order(drained):
    audit_spool.spool_event(kind="a.first", at=T0, source="service", **EV)
    audit_spool.spool_event(kind="b.lost", at=T0 + timedelta(seconds=1), source="service", **EV)
    audit_spool.spool_event(kind="c.third", at=T0 + timedelta(seconds=9), source="service", **EV)
    audit_spool.spool_event(kind="d.fourth", at=T0 + timedelta(seconds=5), source="service", **EV)   # name before c
    _lose("b.lost")
    assert audit_spool.drain(source="service") == (3, 1)
    assert drained["broken"] == ["chain_gap"]
    assert drained["appended"] == ["a.first", "c.third", "d.fourth"]


def test_x0042_a_lost_first_file_leaves_the_rest_in_order(drained):
    audit_spool.spool_event(kind="a.first", at=T0, source="service", **EV)
    audit_spool.spool_event(kind="b.second", at=T0 + timedelta(seconds=1), source="service", **EV)
    audit_spool.spool_event(kind="c.third", at=T0 + timedelta(seconds=2), source="service", **EV)
    _lose("a.first")
    assert audit_spool.drain(source="service") == (2, 1)
    assert drained["appended"] == ["b.second", "c.third"]
