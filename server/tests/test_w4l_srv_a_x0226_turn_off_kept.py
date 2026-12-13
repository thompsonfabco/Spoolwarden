"""RTA-X0226: the Turn-off drawer says what is kept. The feature preview (`GET /setup/api/preview?name=`) carries `kept`:
one line per feature the switch turns off (the feature and those that need it), saying what stays on the Hub. Turning
a feature on keeps nothing: an empty list."""
from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest

from spoolwarden import config, modules
from spoolwarden.setup_page.app import SetupPage


@pytest.fixture
def preview(monkeypatch):
    def run(name, on):
        monkeypatch.setattr(config, "load", lambda *a, **k: {})
        monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset(on))
        monkeypatch.setattr(modules, "missing_settings", lambda chosen, cfg: [])
        request = SimpleNamespace(query_params={"name": name})
        return anyio.run(SetupPage.preview, None, request, {})
    return run


def test_x0226_turning_enterprise_off_says_its_database_is_kept(preview):
    got = preview("enterprise", {"server", "enterprise"})
    assert got["on"] is False
    assert len(got["kept"]) == 1
    line = got["kept"][0]
    assert line.startswith(modules.MODULES["enterprise"].title + ":")
    assert "database" in line and "not deleted" in line


def test_x0226_every_feature_it_takes_along_gets_a_line(preview):
    gone = modules.dependents_closure("server", {"server", "web", "remote"})
    got = preview("web", {"server", "web", "remote"})
    titles = [line.split(":")[0] for line in got["kept"]]
    assert titles == [modules.MODULES[n].title for n in modules.MODULES if n in {"web", *modules.dependents_closure("web", {"server", "web", "remote"})}]
    assert gone  # the registry has dependents at all
    assert any("router route" in line for line in got["kept"])     # Remote access says what it removes


def test_x0226_turning_a_feature_on_keeps_nothing(preview):
    assert preview("web", {"server"})["kept"] == []
