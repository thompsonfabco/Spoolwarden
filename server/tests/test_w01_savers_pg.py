"""test_w01_savers.py's cases with the settings in the database (F102, ENTERPRISE_PG)."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from test_w01_savers import *  # noqa: F401,F403  (the cases)
from test_w01_savers import installed, pytestmark  # noqa: F401  (fixture, marks)


@pytest.fixture(autouse=True)
def in_the_database(moved_pg):  # noqa: F811
    """Every case of this file runs on a database of its own."""
