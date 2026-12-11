"""Wave 3 lane c04, Orca agent rows.

RTA-X0146: the Hub's `preparing` state (PREPARE/SLICING) is not an offline printer.
RTA-X0147: `remaining_seconds` / `eta_seconds` are seconds; Orca's `mc_remaining_time` is minutes.
RTA-X0176: the agent's re-enrol path waits for a PermissionError, which the HTTP client never raised: a Hub that
refuses the token (401, or 403 forbidden/unauthorized) now raises one, so the agent moves to `denied` until re-enrolled.
RTA-X0267: endpoint ids are escaped in request paths, response bodies are read under a cap, and a refused cancel
returns ERR_PERMISSION_DENIED (it was ERR_CONNECTION_FAILED).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orca_spoolwarden_agent import SpoolwardenOrcaAgent, client as client_mod  # noqa: E402
from orca_spoolwarden_agent.agent import ERR_PERMISSION_DENIED  # noqa: E402
from orca_spoolwarden_agent.client import AgentHttpError, SpoolwardenHttpClient  # noqa: E402
from orca_spoolwarden_agent.status_map import map_gateway_status  # noqa: E402

ATTEMPT = "6f1c2b4e-8a0d-4c55-9a51-3e2f7d9b0c11"  # a gateway attempt id for the cancel test


class _Conn:
    """Stands in for http.client.HTTPSConnection: records the path and answers with the class's reply."""

    reply: tuple[int, bytes] = (200, b"{}")  # (status, body) every request gets
    paths: list[str] = []  # the request paths seen, in order

    def __init__(self, *a, **k):
        pass

    def request(self, method, path, body=None, headers=None):
        _Conn.paths.append(path)

    def getresponse(self):
        status, body = _Conn.reply

        class _Resp:
            def __init__(self):
                self.status = status
                self._data = body

            def read(self, n=-1):
                data = self._data if n is None or n < 0 else self._data[:n]
                self._data = self._data[len(data):]
                return data
        return _Resp()

    def close(self):
        pass


@pytest.fixture
def hub(monkeypatch):
    _Conn.paths = []
    _Conn.reply = (200, b"{}")
    monkeypatch.setattr(client_mod.http.client, "HTTPSConnection", _Conn)
    return _Conn


def _client() -> SpoolwardenHttpClient:
    return SpoolwardenHttpClient("https://localhost:9", "fka_scoped_agent_token")


def test_x0146_preparing_is_prepare_and_available():
    env = map_gateway_status({"state": "preparing", "connection_state": "connected"})["print"]
    assert env["gcode_state"] == "PREPARE" and env["spoolwarden_available"] is True


@pytest.mark.parametrize("key", ["remaining_seconds", "eta_seconds"])
def test_x0147_seconds_become_minutes(key):
    assert map_gateway_status({"state": "printing", key: 900})["print"]["mc_remaining_time"] == 15
    assert map_gateway_status({"state": "printing", key: 61})["print"]["mc_remaining_time"] == 2


def test_x0147_orca_s_own_minutes_pass_through():
    assert map_gateway_status({"state": "printing", "mc_remaining_time": 15})["print"]["mc_remaining_time"] == 15


@pytest.mark.parametrize("status,code", [(401, "unauthorized"), (403, "forbidden")])
def test_x0176_a_refused_token_is_a_permission_error(hub, status, code):
    hub.reply = (status, json.dumps({"error": code}).encode())
    with pytest.raises(PermissionError) as info:
        _client().get_status("ep-a")
    assert isinstance(info.value, AgentHttpError) and info.value.status == status


def test_x0176_other_refusals_stay_plain_http_errors(hub):
    hub.reply = (403, json.dumps({"error": "approval_required"}).encode())
    with pytest.raises(AgentHttpError) as info:
        _client().get_status("ep-a")
    assert not isinstance(info.value, PermissionError)


def test_x0176_the_agent_moves_to_denied_until_re_enrolled(hub):
    hub.reply = (401, json.dumps({"error": "unauthorized"}).encode())
    agent = SpoolwardenOrcaAgent("https://localhost:9", "fka_scoped_agent_token")
    try:
        agent.select_endpoint("ep-a")
        assert agent.refresh_status_async("ep-a")
        agent._queue.join()
        assert agent.permission_state == "denied"
        assert agent.last_envelope["print"]["spoolwarden_reason"] == "credential_refused"
    finally:
        agent.shutdown()


def test_x0267_a_refused_cancel_is_permission_denied(hub):
    hub.reply = (403, json.dumps({"error": "forbidden"}).encode())
    agent = SpoolwardenOrcaAgent("https://localhost:9", "fka_scoped_agent_token")
    try:
        rc, _ = agent.cancel_print("ep-a", attempt_id=ATTEMPT, attempt_revision=1)
        assert rc == ERR_PERMISSION_DENIED and agent.permission_state == "denied"
    finally:
        agent.shutdown()


@pytest.mark.parametrize("bad", ["../admin", "ep?x=1", "ep#frag", "a/b"])
def test_x0267_endpoint_ids_are_escaped_in_paths(hub, bad):
    _client().get_status(bad)
    path = hub.paths[-1]
    assert path.startswith("/api/production/v1/gateway/endpoints/") and path.endswith("/status")
    segment = path[len("/api/production/v1/gateway/endpoints/"):-len("/status")]
    assert "/" not in segment and "?" not in segment and "#" not in segment, path


def test_x0267_an_oversized_answer_is_refused(hub):
    hub.reply = (200, b'{"x": "' + b"a" * (client_mod.MAX_RESPONSE_BYTES + 10) + b'"}')
    with pytest.raises(AgentHttpError) as info:
        _client().get_status("ep-a")
    assert info.value.code == "response_too_large"
