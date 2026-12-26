"""Extension schemas cannot redefine the central audit and condition contracts."""
from types import SimpleNamespace

import pytest

from spoolwarden import event_kinds as events
from spoolwarden.core import plugins


def install(monkeypatch, *specs, trusted=True):
    monkeypatch.setattr(plugins, "discover_plugins", lambda **kw: {
        "extra": SimpleNamespace(trusted=trusted, event_specs=specs),
    })


def test_extension_event(monkeypatch):
    spec = events.Kind("extension.extra.sample", ("info",), ("value",))
    install(monkeypatch, spec)
    assert events.get(spec.name) is spec
    assert spec.name in events.catalogue_names()
    assert not events.is_security(spec.name)


@pytest.mark.parametrize("name", ["auth.login", "print.finished", "extension.other.sample"])
def test_extension_cannot_redefine_kind(monkeypatch, name):
    install(monkeypatch, events.Kind(name, ("info",)))
    with pytest.raises(ValueError):
        events.contributed_kinds()


def test_untrusted_schema_ignored(monkeypatch):
    install(monkeypatch, events.Kind("extension.extra.sample", ("info",)), trusted=False)
    assert events.get("extension.extra.sample") is None


def test_extension_prefix_keeps_historical_kinds_visible():
    from spoolwarden.events.sink import _expand_sql_kinds
    assert _expand_sql_kinds(("extension.extra.",)) == ("extension.extra.",)
    assert _expand_sql_kinds(("extension.", "print.finished")) == ("extension.", "print.finished")
    assert "print.finished" in _expand_sql_kinds(("print.",))


def test_extension_schema_fits_enterprise_catalogue(monkeypatch):
    install(monkeypatch, events.Kind("extension.extra." + "x" * 60, ("info",)))
    with pytest.raises(ValueError):
        events.contributed_kinds()
    install(monkeypatch, events.Kind("extension.extra.sample", ("info",), ("x" * 42,)))
    with pytest.raises(ValueError):
        events.contributed_kinds()


def test_the_names_are_kept_until_plugins_change(monkeypatch):
    spec = events.Kind("extension.extra.sample", ("info",))
    found = {"extra": SimpleNamespace(trusted=True, event_specs=(spec,))}
    scans = []
    monkeypatch.setattr(plugins, "discover_plugins", lambda **kw: scans.append(1) or dict(found))
    assert events.get(spec.name) is spec and spec.name in events.catalogue_names() and len(scans) == 1
    found.clear()                                       # removed
    assert events.get(spec.name) is spec
    events.forget_contributed_kinds()
    assert events.get(spec.name) is None and len(scans) == 2


def test_a_scan_running_while_plugins_change_is_not_kept(monkeypatch):
    spec = events.Kind("extension.extra.sample", ("info",))
    found = {"extra": SimpleNamespace(trusted=True, event_specs=(spec,))}
    scans = []

    def scan(**kw):
        seen = dict(found)
        scans.append(1)
        if len(scans) == 1:      # the plugin is removed while the first scan runs
            found.clear()
            events.forget_contributed_kinds()
        return seen

    monkeypatch.setattr(plugins, "discover_plugins", scan)
    assert events.get(spec.name) is spec
    assert events.get(spec.name) is None and len(scans) == 2


def test_a_plugin_turned_on_and_off_or_loaded_is_read_again(monkeypatch):
    from spoolwarden import config
    from spoolwarden.core.hooks import CoreProviderRegistry

    real, scans = plugins.discover_plugins, []
    monkeypatch.setattr(plugins, "discover_plugins", lambda **kw: scans.append(1) or real(**kw))
    names = events.contributed_kinds()
    for turned_on in (True, False):
        cfg = config.load()
        cfg["modules"] = {**(cfg.get("modules") or {}), "orders": turned_on}
        config.save(cfg)
        before = len(scans)
        assert events.contributed_kinds() == names and len(scans) > before
    plugins.activate_plugins({}, (), CoreProviderRegistry())
    before = len(scans)
    assert events.contributed_kinds() == names and len(scans) == before + 1
