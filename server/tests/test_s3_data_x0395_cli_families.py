"""RTA-X0395: the CLI's printer list includes the printers of extension families."""
from types import SimpleNamespace

import pytest

from spoolwarden.bridge import registry
from spoolwarden.cli import context


@pytest.fixture(autouse=True)
def modules_on(monkeypatch):
    monkeypatch.setattr(context.modules, "enabled", lambda cfg: frozenset({"server", "printers", "klipper"}))
    monkeypatch.setattr(context.config, "load", lambda: {})


def _registry(monkeypatch, *families):
    held = {f"p{i}": SimpleNamespace(family=f) for i, f in enumerate(families)}   # the registered printers by id
    monkeypatch.setattr(registry, "load", lambda: held)


def test_x0395_an_extension_printer_family_is_listed(monkeypatch):
    _registry(monkeypatch, "bambu", "acme", "acme")
    assert context._families() == {"bambu", "klipper", "acme"}


def test_x0395_with_only_built_in_printers_the_two_families_remain(monkeypatch):
    _registry(monkeypatch, "bambu", "klipper")
    assert context._families() == {"bambu", "klipper"}


def test_x0395_a_module_that_is_off_stays_off(monkeypatch):
    _registry(monkeypatch)
    monkeypatch.setattr(context.modules, "enabled", lambda cfg: frozenset({"server"}))
    assert context._families() == frozenset()
