"""T06-1, AT06-1: every store that moves is registered exactly once. No database."""
from __future__ import annotations

import dataclasses

import pytest

from spoolwarden.enterprise.store import import_registry as registry


def test_the_census_has_the_104_stores_that_move():
    codes = registry.census()
    assert len(codes) == len(set(codes)) == 104


def test_every_store_is_accounted_for_exactly_once():
    registry.check()


def test_a_removed_registration_is_refused():
    first = registry.ADAPTERS[0]
    with pytest.raises(registry.RegistryError, match=f"{first.codes[0]}: not registered"):
        registry.check(registry.ADAPTERS[1:])


def test_a_duplicated_registration_is_refused():
    first = registry.ADAPTERS[0]
    with pytest.raises(registry.RegistryError, match=f"{first.codes[0]}: registered 2 times"):
        registry.check((*registry.ADAPTERS, first))


def test_a_store_outside_the_census_is_refused():
    stray = dataclasses.replace(registry.ADAPTERS[0], codes=("Z99",), tables=())
    with pytest.raises(registry.RegistryError, match="Z99: not in the census"):
        registry.check((*registry.ADAPTERS, stray))


def test_the_abandon_list_has_no_control_table():
    control = {t for a in registry.ADAPTERS for t in a.control}
    assert not control & set(registry.import_tables())
