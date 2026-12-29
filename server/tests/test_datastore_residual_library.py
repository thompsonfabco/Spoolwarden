"""Catalog planning and analytics must distinguish a refused store from missing data."""
from __future__ import annotations

from importlib import import_module

import pytest

from spoolwarden import analytics, datastore_mode as dm, library


@pytest.mark.datastore_record  # This test owns the temporary record path to simulate first install.
def test_catalog_probe_defers_only_before_bootstrap(monkeypatch, tmp_path):
    planner = import_module("spoolwarden.apply.plan")
    record = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: record)

    def missing():
        raise dm.DatastoreRefused("record_missing", mode=dm.RECOVERY_REQUIRED)

    monkeypatch.setattr(library, "load", missing)
    assert planner._library_missing() is False
    assert not record.exists()
    record.write_bytes(b"damaged")
    with pytest.raises(dm.DatastoreRefused, match="missing"):
        planner._library_missing()


def test_catalog_probe_reports_seal_and_tolerates_broken_catalog(monkeypatch):
    planner = import_module("spoolwarden.apply.plan")

    def sealed():
        raise dm.DatastoreRefused("sealed_source", mode=dm.HOME)

    monkeypatch.setattr(library, "load", sealed)
    with pytest.raises(dm.DatastoreRefused) as caught:
        planner._library_missing()
    assert caught.value.reason == "sealed_source"

    def broken():
        raise ValueError("broken catalog")

    monkeypatch.setattr(library, "load", broken)
    assert planner._library_missing() is False


def test_finished_spools_refusal_after_first_page(monkeypatch):
    def read(cursor, *args, **kwargs):
        if not cursor:
            return {"events": [{"at": "2026-12-01"}] * 1000, "next": 1000}
        raise dm.DatastoreRefused("migrating", mode=dm.MIGRATING)

    monkeypatch.setattr(analytics.events, "read", read)
    with pytest.raises(dm.DatastoreRefused) as caught:
        analytics._spools_finished_in_month("2026-12")
    assert caught.value.reason == "migrating"
    assert analytics._spools_finished_in_month("invalid") == 0
