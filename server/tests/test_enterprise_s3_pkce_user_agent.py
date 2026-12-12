"""Server wave 3, auth group: a long browser User-Agent does not break the PKCE exchange of a local account
(RTA-X0300)."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.auth.signin import flow_continue
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store.repos import sessions as sessions_repo
from spoolwarden.helper import ops_enterprise_auth

VERIFIER = "v" * 64   # a well-formed PKCE code verifier


def _exchange(monkeypatch, user_agent):
    sent = []   # the payloads that reached the helper

    class _Write:
        @contextlib.contextmanager
        def task(self, _name):
            yield SimpleNamespace()

    monkeypatch.setattr(flow_continue._fd, "_load_policy", lambda: {})
    monkeypatch.setattr(flow_continue._lockout, "_check_ip_rate_limit", lambda *a: 0)
    monkeypatch.setattr(flow_continue._fd, "_store", lambda: SimpleNamespace(write=_Write()))
    monkeypatch.setattr(sessions_repo, "pkce_exchange_federated",
                        lambda tx, **kw: SimpleNamespace(status="helper_required"))

    def call(op, payload, **_kw):
        sent.append(payload)
        return {}   # no token: the exchange ends refused, after the helper was asked

    monkeypatch.setattr(helper_client, "call", call)
    client = ClientContext(kind="client", surface="api", client_type="android", client_ip="192.0.2.8",
                           user_agent=user_agent)
    flow_continue.exchange_pkce("code-1", VERIFIER, None, client)
    return sent[0]


@pytest.mark.parametrize("length", (512, 513, 4000))
def test_x0300_the_helper_takes_the_user_agent_the_exchange_sends(monkeypatch, length):
    payload = _exchange(monkeypatch, "u" * length)
    spec = next(s for s in ops_enterprise_auth.OP_SPECS if s.name == "enterprise_pkce_exchange")
    for key, value in payload.items():
        spec.schema[key](key, value)          # raises for a field the helper would refuse
    assert payload["user_agent"] == ("u" * length)[:512]
