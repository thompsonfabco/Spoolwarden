"""Diagnostic contributions must respect module activation and trust."""
from types import SimpleNamespace

from spoolwarden import modules, report
from spoolwarden.core import plugins


def test_module_report_contributions(monkeypatch):
    contribution = ("Extra", lambda cfg, journal: [])
    monkeypatch.setattr(modules, "enabled", lambda cfg: {"on", "untrusted"})
    monkeypatch.setattr(plugins, "discover_plugins", lambda **kwargs: {
        "on": SimpleNamespace(trusted=True, report_contributors=(contribution,)),
        "off": SimpleNamespace(trusted=True, report_contributors=(contribution,)),
        "untrusted": SimpleNamespace(trusted=False, report_contributors=(contribution,)),
    })
    assert report.module_report_contributors({}) == (contribution,)
