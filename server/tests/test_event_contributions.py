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
