"""The PostgreSQL upgrade's last check reads the store's health as Store.health() gives it: a store that is not connected
fails the upgrade (RTA-X0036)."""
from __future__ import annotations

import pytest

from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import admin_ops, cluster, render


class _Conn:
    """An owner connection that takes the manifest calls."""

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def checked(monkeypatch):
    """Every step before the self-check passes; `set(health)` is what the store's health() answers."""
    monkeypatch.setattr(cluster, "reapply_config", lambda: None)
    monkeypatch.setattr(cluster, "check_config_drift", lambda: [])
    monkeypatch.setattr(render, "apply_manifest", lambda conn: None)
    monkeypatch.setattr(render, "check_rls_gate", lambda conn: None)
    monkeypatch.setattr(store, "reset_for_tests", lambda: None)
    answer = {}

    class _Store:
        def health(self):
            return answer["health"]

    monkeypatch.setattr(store, "get", lambda process: _Store())
    return lambda health: answer.__setitem__("health", health)


def test_x0036_a_store_that_does_not_connect_after_the_upgrade_fails_it(checked):
    checked({"connected": False, "closed": False, "error": "connection refused"})       # Store.health() has no "ok"
    with pytest.raises(admin_ops.AdminOpError, match="connection refused"):
        admin_ops._verify_upgraded_cluster(None, owner_conn=_Conn())


def test_x0036_a_closed_store_fails_it_too(checked):
    checked({"connected": False, "closed": True, "error": "store is closed"})
    with pytest.raises(admin_ops.AdminOpError, match="store is closed"):
        admin_ops._verify_upgraded_cluster(None, owner_conn=_Conn())


def test_x0036_a_connected_store_passes(checked):
    checked({"connected": True, "closed": False, "error": None})
    admin_ops._verify_upgraded_cluster(None, owner_conn=_Conn())
