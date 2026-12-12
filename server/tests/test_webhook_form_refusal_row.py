"""RTA-X0316: the Hub page's webhook form answers with the reason the subscription was refused."""
from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace

import pytest

from spoolwarden import webhooks
from spoolwarden.setup_console import webhooks_tab
from spoolwarden.setup_page import Refused

_GENERIC = "Check the subscription version, selected events and permitted HTTPS destination."  # the old catch-all text


@pytest.fixture
def manage(tmp_path, monkeypatch):
    """The page's webhook handler over a private state folder, with every host resolving to a public address."""
    for name in ("etc", "state"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))])

    async def unlocked(_request, **_kw):
        return True

    page = SimpleNamespace(_is_unlocked=unlocked, guard=lambda fn, **_kw: fn, audit=lambda *_a: None)
    handler = webhooks_tab.routes(page)[1][1]
    request = SimpleNamespace(method="POST", state=SimpleNamespace(enterprise_on=False), cookies={})
    return lambda body: asyncio.run(handler(request, body))


@pytest.mark.parametrize("body,reason", [
    ({"url": "https://hooks.example.test/d", "kinds": ["no.such.kind"]}, "Select supported public event types."),
    ({"url": "http://hooks.example.test/d", "kinds": ["backup.finished"]}, "Use HTTPS without credentials"),
    ({"url": "https://hooks.example.test/d", "kinds": ["backup.finished"], "private_ip": "8.8.8.8"},
     "Enter an exact private network address"),
    ({"url": "https://hooks.example.test/d", "kinds": ["backup.finished"], "private_ip": "not an address"},
     "Enter an exact private network address"),
    ({"id": "gone", "version": 1, "url": "https://hooks.example.test/d", "kinds": ["backup.finished"]},
     "Subscription changed. Reload before editing."),
])
def test_x0316_each_refusal_names_its_reason(manage, body, reason):
    with pytest.raises(Refused) as exc:
        manage(body)
    assert exc.value.status == 400
    assert exc.value.message.startswith(reason)


def test_x0316_a_restricted_destination_and_the_cap_name_their_reason(manage, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))])
    with pytest.raises(Refused) as exc:
        manage({"url": "https://hooks.example.test/d", "kinds": ["backup.finished"]})
    assert exc.value.message == "Destination is restricted."


def test_x0316_an_unexpected_failure_keeps_the_general_text(manage, monkeypatch):
    def broken(*_a, **_kw):
        raise OSError("disk detail that must not reach the page")

    monkeypatch.setattr(webhooks, "configure", broken)
    with pytest.raises(Refused) as exc:
        manage({"url": "https://hooks.example.test/d", "kinds": ["backup.finished"]})
    assert exc.value.message == _GENERIC


def test_x0316_a_saved_subscription_still_answers_with_its_key(manage):
    result = manage({"url": "https://hooks.example.test/d", "kinds": ["backup.finished"]})
    assert result["signing_key"]
