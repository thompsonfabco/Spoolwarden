"""RTA-X0226: the Turn-off drawer says what is kept. The feature preview (`GET /setup/api/modules/preview?name=`)
carries `kept`: one entry per feature the switch turns off (the feature and those that need it), each with the module,
a stable text key the page translates (`module_kept_enterprise`, `module_kept_remote`, `module_kept_settings`) and the
English sentence as a fallback. Turning a feature on keeps nothing: an empty list."""
from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest

from spoolwarden import config, modules
from spoolwarden.setup_page.app import SetupPage

KEYS = {"module_kept_enterprise", "module_kept_remote", "module_kept_settings"}   # the contract's keys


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
    assert [(e["module"], e["key"]) for e in got["kept"]] == [("enterprise", "module_kept_enterprise")]
    text = got["kept"][0]["text"]
    assert text.startswith(modules.MODULES["enterprise"].title + ":")
    assert "database" in text and "not deleted" in text


def test_x0226_every_feature_it_takes_along_gets_an_entry(preview):
    on = {"server", "web", "remote"}
    got = preview("web", on)
    gone = {"web", *modules.dependents_closure("web", on)}
    assert [e["module"] for e in got["kept"]] == [n for n in modules.MODULES if n in gone]
    by = {e["module"]: e for e in got["kept"]}
    assert by["remote"]["key"] == "module_kept_remote" and "router route" in by["remote"]["text"]
    assert by["web"]["key"] == "module_kept_settings"
    assert {e["key"] for e in got["kept"]} <= KEYS


def test_x0226_turning_a_feature_on_keeps_nothing(preview):
    assert preview("web", {"server"})["kept"] == []
