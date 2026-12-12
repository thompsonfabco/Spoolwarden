"""MR-AT-X0083: pause, resume and cancel name the attempt the Hub's status shows, with its run observation.

The endpoint status carries an `attempt` block (attempt_id, attempt_revision, state, observation_id), scoped to the
caller's project; it is null when the caller may not see the printer's attempt or none is active. The Hub's command
admission needs all three ids for pause, resume and cancel, and `confirm_intervention: true` for resume only. So the
agent reads the block right before it sends, and with no attempt (or no observation yet) it refuses locally with a
plain message and sends nothing.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from orca_spoolwarden_agent import SpoolwardenOrcaAgent  # noqa: E402
from orca_spoolwarden_agent.agent import ERR_ATTEMPT_UNKNOWN, ERR_OK, ERR_PERMISSION_DENIED  # noqa: E402
from orca_spoolwarden_agent.client import AgentAuthRefused  # noqa: E402
from test_orca_agent_contract import _AgentMockHub, _make_ca_and_leaf  # noqa: E402

ATTEMPT = "6f1c2b4e-8a0d-4c55-9a51-3e2f7d9b0c11"  # the gateway attempt of the running print
REVISION = 3  # its current revision
OBSERVATION = "0b7e9a52-3c1d-4f6e-8a2b-9d4c5e6f7a81"  # the attempt's newest correlated run observation


def _status(attempt):
    return {"state": "printing", "connection_state": "connected", "attempt": attempt}


def _attempt(**over):
    block = {"attempt_id": ATTEMPT, "attempt_revision": REVISION, "state": "running", "observation_id": OBSERVATION}
    block.update(over)
    return block


@pytest.fixture
def hub_agent(tmp_path):
    ca, cert, key = _make_ca_and_leaf(tmp_path / "x83s", name="x83s", san_dns="localhost")
    with _AgentMockHub(cert, key) as hub:
        agent = SpoolwardenOrcaAgent(f"https://localhost:{hub.port}", "fka_scoped_agent_token", ca_file=ca)
        try:
            agent.select_endpoint("ep-a")
            yield hub, agent
        finally:
            agent.shutdown()


def _commands_sent(hub) -> int:
    return sum(1 for method, path in hub.requests if method == "POST" and path.endswith("/commands"))


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_mr_at_x0083_control_sends_the_status_attempt_and_observation(hub_agent, action):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused" if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    assert rc == ERR_OK, res
    body = hub.commands[-1]
    assert (body["action"], body["attempt_id"], body["attempt_revision"], body["observation_id"]) == (
        action, ATTEMPT, REVISION, OBSERVATION)
    # resume is the only action that confirms the intervention; the Hub refuses the flag on the others
    assert body.get("confirm_intervention") is (True if action == "resume" else None)
    status_reads = [i for i, (m, p) in enumerate(hub.requests) if m == "GET" and p.endswith("/ep-a/status")]
    command = [i for i, (m, p) in enumerate(hub.requests) if m == "POST" and p.endswith("/commands")]
    assert status_reads and status_reads[-1] < command[-1]  # read right before the send


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
@pytest.mark.parametrize("snapshot", [
    _status(None),                                              # no active attempt, or not in this caller's project
    {"state": "offline", "stale": True},                        # an older Hub: no attempt block at all
    _status(_attempt(observation_id=None)),                     # the run is not observed yet
    _status(_attempt(attempt_id="j-1")),                        # not an attempt id
    _status(_attempt(attempt_revision=0)),                      # not a revision
    _status(_attempt(attempt_revision=True)),                   # a bool is not a revision
    _status(_attempt(attempt_revision="3")),                    # nor is a string
    _status(_attempt(observation_id="obs-1")),                  # not an observation id
    _status("attempt"),                                         # not a block
])
def test_mr_at_x0083_control_without_a_usable_attempt_is_refused_and_not_sent(hub_agent, action, snapshot):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = snapshot
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert res["message"] and "attempt_id" not in res["message"]  # plain words, not field names
    assert _commands_sent(hub) == 0 and hub.commands == []


@pytest.mark.parametrize("pin", [
    {"attempt_id": "11111111-1111-1111-1111-111111111111"},     # the print shown in Orca is not the Hub's now
    {"attempt_id": ATTEMPT, "attempt_revision": REVISION - 1},  # it changed since Orca showed it
])
def test_mr_at_x0083_cancel_of_a_print_that_changed_is_refused(hub_agent, pin):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt())
    rc, res = agent.cancel_print("ep-a", **pin)
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert hub.commands == []


def test_mr_at_x0083_a_refused_status_read_sends_nothing(hub_agent):
    hub, agent = hub_agent

    def refuse(_endpoint_id):
        raise AgentAuthRefused(401, "unauthorized", "")

    agent._client.get_status = refuse
    rc, res = agent.pause_print("ep-a")
    assert rc == ERR_PERMISSION_DENIED and res["error"] == "unauthorized"
    assert hub.commands == [] and agent.permission_state == "granted"


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
@pytest.mark.parametrize("observation", [None, "obs-1"])
def test_mr_at_x0083_client_needs_the_observation_for_control(hub_agent, action, observation):
    hub, agent = hub_agent
    with pytest.raises(ValueError):
        agent._client.send_command("ep-a", action, attempt_id=ATTEMPT, attempt_revision=REVISION,
                                   observation_id=observation)
    assert hub.commands == []
