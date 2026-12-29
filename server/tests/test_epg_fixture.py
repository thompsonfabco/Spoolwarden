"""The shared filled ENTERPRISE_PG fixture holds what it says it holds (w01-db-test-plan.md, point 1)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from spoolwarden import datastore_mode, moved_store
from spoolwarden.enterprise.store.repos import forms
from sw_epg import epg  # noqa: F401 - the fixture

pytestmark = pytest.mark.datastore_record  # the epg fixture patches datastore_mode.record_path
MIGRATIONS = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "store" / "migrations"  # the DDL


def _moved_tables() -> list[str]:
    """Every table of migrations 0041 to 0066, the moved stores."""
    files = [f for f in sorted(MIGRATIONS.glob("*.sql")) if 41 <= int(f.name[:4]) <= 66]
    return [t for f in files for t in re.findall(r"^CREATE TABLE ([a-z_]+\.[a-z0-9_]+)", f.read_text("utf-8"), re.M)]


def test_every_moved_table_holds_a_row(epg):
    tables = _moved_tables()
    assert len(tables) > 100
    with epg.connect() as connection:
        empty = [t for t in tables if connection.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() is None]
    assert empty == []


def test_the_product_reads_the_filled_database_as_enterprise_pg(epg):
    assert datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG
    with moved_store.read() as tx:
        assert forms.Sealed("O17").get(tx, "private") == "epg-secret"
