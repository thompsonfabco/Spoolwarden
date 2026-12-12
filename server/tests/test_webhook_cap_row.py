"""Regression tests for the Hub webhook active-rule cap (maintenance release 0.8.2)."""
from __future__ import annotations

import socket

import pytest

from spoolwarden import webhooks


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    """Point the Hub state and config folders at a private folder and resolve every host to a public address."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))])
    return tmp_path




def _rule(url_n: int, **extra):
    """Create one rule for a distinct hook address."""
    return webhooks.configure({"url": f"https://hooks{url_n}.example.test/d", "kinds": ["backup.finished"], **extra})


def test_x0003_reenabling_a_disabled_rule_respects_the_active_cap(state_env):
    first = _rule(0)
    for n in range(1, 32):
        _rule(n)
    webhooks.configure({"id": first["id"], "version": 1, "disable": True})
    _rule(99)  # 32 active again
    with pytest.raises(ValueError, match="limit"):
        webhooks.configure({"id": first["id"], "version": 2, "url": "https://hooks0.example.test/d", "kinds": ["backup.finished"]})
    assert sum(1 for r in webhooks.view()["rules"] if r["enabled"]) == 32


def test_x0003_resaving_an_active_rule_at_the_cap_is_allowed(state_env):
    first = _rule(0)
    for n in range(1, 32):
        _rule(n)
    again = webhooks.configure({"id": first["id"], "version": 1, "url": "https://hooks0.example.test/d", "kinds": ["backup.finished"]})
    assert again["id"] == first["id"]


def test_x0003_reenabling_below_the_cap_still_works(state_env):
    first = _rule(0)
    webhooks.configure({"id": first["id"], "version": 1, "disable": True})
    webhooks.configure({"id": first["id"], "version": 2, "url": "https://hooks0.example.test/d", "kinds": ["backup.finished"]})
    assert [r["enabled"] for r in webhooks.view()["rules"]] == [1]
