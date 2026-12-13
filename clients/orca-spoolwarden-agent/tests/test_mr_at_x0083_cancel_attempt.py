"""MR-AT-X0083: the Orca agent's cancel names the gateway attempt and its current revision, or is not sent at all.

The Hub's command contract (server gateway/commands.py validate_command_payload) takes `attempt_id` as the gateway
attempt's UUID and `attempt_revision` as an integer from 1; an unknown attempt is not found. A job id is not an attempt
id, and a random id or a fixed revision 1 can never name the right attempt, so without a known attempt the agent
refuses the cancel and sends nothing.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from orca_spoolwarden_agent import SpoolwardenOrcaAgent  # noqa: E402
from orca_spoolwarden_agent.agent import ERR_ATTEMPT_UNKNOWN, ERR_OK  # noqa: E402
from test_orca_agent_contract import _AgentMockHub, _make_ca_and_leaf  # noqa: E402

ATTEMPT = "6f1c2b4e-8a0d-4c55-9a51-3e2f7d9b0c11"  # the gateway attempt of the running print
REVISION = 3  # its current revision
OBSERVATION = "0b7e9a52-3c1d-4f6e-8a2b-9d4c5e6f7a81"  # its run observation, from the Hub's status
JOB = "3e8f1a26-7c4b-4d95-b0a2-6f1e9c8d7b53"  # the Hub job the attempt prints (status `attempt.job_id`)


@pytest.fixture
def hub_agent(tmp_path):
    ca, cert, key = _make_ca_and_leaf(tmp_path / "x83", name="x83", san_dns="localhost")
    with _AgentMockHub(cert, key) as hub:
        agent = SpoolwardenOrcaAgent(f"https://localhost:{hub.port}", "fka_scoped_agent_token", ca_file=ca)
        agent.select_endpoint("ep-a")
        yield hub, agent


def _commands_sent(hub) -> int:
    return sum(1 for method, path in hub.requests if method == "POST" and path.endswith("/commands"))


def test_mr_at_x0083_cancel_sends_the_gateway_attempt_and_revision(hub_agent):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = {"state": "printing", "attempt": {
        "attempt_id": ATTEMPT, "attempt_revision": REVISION, "state": "running", "observation_id": OBSERVATION,
        "job_id": JOB}}
    rc, _ = agent.cancel_print("ep-a", attempt_id=ATTEMPT, attempt_revision=REVISION, job_id=JOB)
    assert rc == ERR_OK
    body = hub.commands[-1]
    assert (body["action"], body["attempt_id"], body["attempt_revision"]) == ("cancel", ATTEMPT, REVISION)
    assert body["observation_id"] == OBSERVATION and "confirm_intervention" not in body


@pytest.mark.parametrize("kwargs", [
    {"job_id": "j-1"},                                            # the Hub's job id only
    {"job_id": "11111111-1111-1111-1111-111111111111"},           # a job id that happens to be a UUID
    {},                                                           # nothing known (e.g. after an agent restart)
    {"attempt_id": ATTEMPT},                                      # attempt without its revision
    {"attempt_revision": REVISION},                               # revision without an attempt
    {"attempt_id": "j-1", "attempt_revision": REVISION},          # not a UUID
    {"attempt_id": ATTEMPT, "attempt_revision": 0},               # not a revision
])
def test_mr_at_x0083_cancel_without_a_known_attempt_is_refused_and_not_sent(hub_agent, kwargs):
    hub, agent = hub_agent
    rc, res = agent.cancel_print("ep-a", **kwargs)
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert _commands_sent(hub) == 0 and hub.commands == []


def test_mr_at_x0083_client_never_makes_up_an_attempt(hub_agent):
    hub, agent = hub_agent
    with pytest.raises(TypeError):
        agent._client.send_command("ep-a", "cancel")  # attempt id and revision are required
    assert hub.commands == []
