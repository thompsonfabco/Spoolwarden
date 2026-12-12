"""RTA-X0395: the CLI's printer list includes the extension families the running Hub has loaded."""
from types import SimpleNamespace

import pytest

from spoolwarden.cli import context


@pytest.fixture(autouse=True)
def modules_on(monkeypatch):
    monkeypatch.setattr(context.modules, "enabled", lambda cfg: frozenset({"server", "printers", "klipper"}))
    monkeypatch.setattr(context.config, "load", lambda: {})


def test_x0395_extension_families_of_the_hub_are_listed(monkeypatch):
    asked = []   # the Hub paths the CLI asked for
    api = SimpleNamespace(get=lambda p: asked.append(p) or {"printers": [], "extension_families": [{"family": "acme", "operations": []}]})
    monkeypatch.setattr(context, "_server_api", lambda: api)
    assert context._families() == {"bambu", "klipper", "acme"}
    assert asked == ["/api/printers?families=1"]


def test_x0395_without_a_hub_the_two_built_in_families_remain(monkeypatch):
    monkeypatch.setattr(context, "_server_api", lambda: None)
    assert context._families() == {"bambu", "klipper"}


def test_x0395_an_answer_without_families_adds_none(monkeypatch):
    monkeypatch.setattr(context, "_server_api", lambda: SimpleNamespace(get=lambda p: {"printers": []}))
    assert context._families() == {"bambu", "klipper"}
