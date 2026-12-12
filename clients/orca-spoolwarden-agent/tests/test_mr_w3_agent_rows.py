"""Wave 3 lane c04, Orca agent rows.

RTA-X0146: the Hub's `preparing` state (PREPARE/SLICING) is not an offline printer.
RTA-X0147: `remaining_seconds` / `eta_seconds` are seconds; Orca's `mc_remaining_time` is minutes.
RTA-X0176: the HTTP client names a Hub refusal of the token (401, or 403 forbidden/unauthorized) as AgentAuthRefused.
It does not lock the agent: the Hub's status route still answers 401 to agent tokens that submit accepts (X0011 open),
and a 403 can be about one printer, so a refusal fails only the call it answered.
RTA-X0267: endpoint ids are escaped in request paths, a bad id gets an error code and never ends the worker, response
bodies are read under a cap, and a refused cancel returns ERR_PERMISSION_DENIED (it was ERR_CONNECTION_FAILED).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orca_spoolwarden_agent import SpoolwardenOrcaAgent, client as client_mod  # noqa: E402
from orca_spoolwarden_agent.agent import ERR_CONNECTION_FAILED, ERR_OK, ERR_PERMISSION_DENIED  # noqa: E402
from orca_spoolwarden_agent.client import AgentHttpError, SpoolwardenHttpClient  # noqa: E402
from orca_spoolwarden_agent.status_map import map_gateway_status  # noqa: E402

ATTEMPT = "6f1c2b4e-8a0d-4c55-9a51-3e2f7d9b0c11"  # a gateway attempt id for the cancel test
OBSERVATION = "0b7e9a52-3c1d-4f6e-8a2b-9d4c5e6f7a81"  # that attempt's run observation id


class _Conn:
    """Stands in for http.client.HTTPSConnection: records the path and answers with the class's reply."""

    reply: tuple[int, bytes] = (200, b"{}")  # (status, body) a request gets when no route below matches
    routes: dict[str, tuple[int, bytes]] = {}  # path suffix -> (status, body), checked before `reply`
    paths: list[str] = []  # the request paths seen, in order

    def __init__(self, *a, **k):
        pass

    def request(self, method, path, body=None, headers=None):
        _Conn.paths.append(path)

    def getresponse(self):
        status, body = next((ans for suf, ans in _Conn.routes.items() if _Conn.paths[-1].endswith(suf)), _Conn.reply)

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
    _Conn.routes = {}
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


def _answer(status: int, body: dict) -> tuple[int, bytes]:
    return status, json.dumps(body).encode()


def _agent() -> SpoolwardenOrcaAgent:
    return SpoolwardenOrcaAgent("https://localhost:9", "fka_scoped_agent_token")


def test_x0176_a_refused_status_read_does_not_refuse_the_next_print(hub):
    hub.routes["/status"] = _answer(401, {"error": "unauthorized"})
    hub.routes["/submit"] = _answer(200, {"state": "started"})
    agent = _agent()
    try:
        agent.select_endpoint("ep-a")
        assert agent.refresh_status_async("ep-a")
        agent._queue.join()
        assert agent.permission_state == "granted"
        assert agent.last_envelope["print"]["spoolwarden_reason"] == "credential_refused"
        rc, res = agent.start_print("ep-a", {"x": 1})
        assert rc == ERR_OK, res
    finally:
        agent.shutdown()


def test_x0176_a_forbidden_printer_does_not_lock_out_the_others(hub):
    hub.routes["ep-off/submit"] = _answer(403, {"error": "forbidden"})
    hub.routes["ep-on/submit"] = _answer(200, {"state": "started"})
    agent = _agent()
    try:
        rc_off, _ = agent.start_print("ep-off", {"x": 1})
        rc_on, res = agent.start_print("ep-on", {"x": 1})
        assert rc_off == ERR_CONNECTION_FAILED and agent.permission_state == "granted"
        assert rc_on == ERR_OK, res
    finally:
        agent.shutdown()


def test_x0267_a_refused_cancel_is_permission_denied_for_that_cancel_only(hub):
    hub.routes["ep-off/commands"] = _answer(403, {"error": "forbidden"})
    hub.routes["ep-on/commands"] = _answer(200, {"ok": True})
    hub.routes["/status"] = _answer(200, {"attempt": {   # the attempt cancel reads before it sends (X0083)
        "attempt_id": ATTEMPT, "attempt_revision": 1, "observation_id": OBSERVATION}})
    agent = _agent()
    try:
        rc_off, res_off = agent.cancel_print("ep-off", attempt_id=ATTEMPT, attempt_revision=1)
        assert rc_off == ERR_PERMISSION_DENIED and res_off["error"] == "forbidden"
        assert agent.permission_state == "granted"
        rc_on, res_on = agent.cancel_print("ep-on", attempt_id=ATTEMPT, attempt_revision=1)
        assert rc_on == ERR_OK, res_on
    finally:
        agent.shutdown()


@pytest.mark.parametrize("bad", ["", ".", ".."])
def test_x0267_a_bad_endpoint_id_does_not_end_the_worker(hub, bad):
    hub.routes["/status"] = _answer(200, {"state": "printing"})
    agent = _agent()
    try:
        agent.select_endpoint(bad)
        assert agent.refresh_status_async(bad)
        agent._queue.join()
        assert agent._worker.is_alive()
        agent.select_endpoint("ep-a")
        assert agent.refresh_status_async("ep-a")
        agent._queue.join()
        assert agent.last_envelope["print"]["gcode_state"] == "RUNNING"
    finally:
        agent.shutdown()


@pytest.mark.parametrize("bad", ["", ".", ".."])
def test_x0267_print_and_cancel_with_a_bad_endpoint_id_return_a_code(hub, bad):
    agent = _agent()
    try:
        rc_start, res = agent.start_print(bad, {"x": 1})
        assert rc_start == ERR_CONNECTION_FAILED and res["error"] == "invalid_endpoint"
        rc_cancel, res = agent.cancel_print(bad, attempt_id=ATTEMPT, attempt_revision=1)
        assert rc_cancel == ERR_CONNECTION_FAILED and res["error"] == "invalid_endpoint"
        assert hub.paths == [] and agent.permission_state == "granted"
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
