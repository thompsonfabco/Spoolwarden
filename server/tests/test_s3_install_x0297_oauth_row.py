"""RTA-X0297: the Hub's own service (the Overview, `GET /api/health`), which by design may not read the web unit's
sign-ins, is not told to "run as root"; a person running the command without sudo still is."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from spoolwarden import cli, config, modules, status

KIT_UID = 4242      # the uid these tests give the Hub's service user


def _oauth_denied(monkeypatch):
    f = config.paths().web / "oauth.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{}", encoding="utf-8")
    real = Path.read_text

    def denied(self, *a, **kw):
        if self.name == "oauth.json":
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "read_text", denied)


def _connectors_row(monkeypatch, euid: int) -> str:
    _oauth_denied(monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: euid)
    monkeypatch.setattr(config, "uid_of", lambda user: KIT_UID if user == config.KIT_USER else None)
    mods = {n: True for n in modules.MODES["server"]}
    mods["web"] = True
    cfg = config._merge(config.DEFAULTS, {"modules": mods, "web": {"public_url": "https://mcp.example.test/filament"}})
    monkeypatch.setattr(cli, "_web_health", lambda port: (True, ""))
    return next(r.text for r in status.web_rows(cfg) if r.key == "web.connectors")


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX users")
def test_x0297_the_hubs_own_service_is_not_told_to_run_as_root(monkeypatch):
    text = _connectors_row(monkeypatch, KIT_UID)
    assert "run as root" not in text and "sudo spoolwarden web status" in text


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX users")
def test_x0297_a_person_without_sudo_still_gets_the_hint(monkeypatch):
    assert "cannot read (run as root)" in _connectors_row(monkeypatch, 1000)
