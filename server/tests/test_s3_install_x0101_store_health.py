"""RTA-X0101: Store.health() keeps a refusal the database gave (a restore not finished, a failed role check, a schema
this release cannot use) apart from an outage, so the health rows say which one it is instead of "unreachable"."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise import store as store_pkg
from spoolwarden.enterprise.store.errors import (RestorePendingError, RoleCheckError, SchemaIncompatibleError,
                                                 StoreUnavailable)
from spoolwarden.enterprise.store.health import probes
from spoolwarden.enterprise.store.pool import Store

REQUIRED = 34       # the schema version these tests take as the one this release needs


class _Refusing:
    """A read connector whose every connection fails with `exc`, as the store's connectors raise."""

    def __init__(self, exc: BaseException):
        self.exc = exc
        self.self_check_info = None

    @contextmanager
    def connection(self):
        raise self.exc
        yield  # pragma: no cover - a generator, never reached

    def stats(self):
        return {"used": 0, "max": 1}

    def close(self):
        pass


def _store(exc: BaseException) -> Store:
    return Store(process="service", config=SimpleNamespace(mode="local"), read_connector=_Refusing(exc),
                 write_connector=None)


@pytest.fixture
def snapshot(monkeypatch):
    """The health snapshot with the store the test gives it; nothing on the host is probed."""
    monkeypatch.setattr(probes, "_distro_default_pg_major", lambda: None)
    monkeypatch.setattr(probes, "_measure_disk_percent", lambda mode: None)
    monkeypatch.setattr(probes, "_schema_requirement_safe", lambda: (REQUIRED, REQUIRED))
    probes._clear_unreachable()

    def take(exc: BaseException) -> dict:
        st = _store(exc)
        monkeypatch.setattr(store_pkg, "get", lambda process="service": st)
        try:
            return probes._collect_health_snapshot()
        finally:
            probes._clear_unreachable()
    return take


def test_x0101_health_names_a_failed_role_check(snapshot):
    h = _store(RoleCheckError("the role may log in as a superuser", check="role_attrs")).health()
    assert h["connected"] is False and h["role_check_failed"] == "role_attrs"
    snap = snapshot(RoleCheckError("the role may log in as a superuser", check="role_attrs"))
    assert snap["role_failed"] == "role_attrs" and snap["unreachable_since"] is None


def test_x0101_health_names_a_schema_this_release_cannot_use(snapshot):
    snap = snapshot(SchemaIncompatibleError("too old", actual=REQUIRED - 2, required=REQUIRED))
    assert snap["schema_old"] == (REQUIRED - 2, REQUIRED) and snap["unreachable_since"] is None
    snap = snapshot(SchemaIncompatibleError("too new", actual=REQUIRED + 3, required=REQUIRED,
                                            compatible_from=REQUIRED + 1))
    assert snap["schema_new"] == (REQUIRED + 3, REQUIRED + 1) and snap["unreachable_since"] is None


def test_x0101_health_names_a_restore_that_has_not_finished(snapshot):
    h = _store(RestorePendingError(step="data")).health()
    assert h["restore_incomplete"] is True and h["restore_step"] == "data"
    snap = snapshot(RestorePendingError(step="data"))
    assert snap["restore_step"] == "data" and snap["restore_incomplete"] is True and snap["unreachable_since"] is None


def test_x0101_a_database_that_does_not_answer_is_still_unreachable(snapshot):
    h = _store(StoreUnavailable("connection refused", reason="connect_failed")).health()
    assert h["connected"] is False and "role_check_failed" not in h and "schema_incompatible" not in h
    snap = snapshot(StoreUnavailable("connection refused", reason="connect_failed"))
    assert snap["connected"] is False and snap["unreachable_since"] is not None and snap["role_failed"] is None
