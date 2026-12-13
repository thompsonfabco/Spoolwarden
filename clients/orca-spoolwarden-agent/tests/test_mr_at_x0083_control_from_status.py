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
from orca_spoolwarden_agent import agent as agent_mod  # noqa: E402
from orca_spoolwarden_agent.client import AgentAuthRefused, AgentHttpError  # noqa: E402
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


def _assert_control_result(action, rc, res):
    if action == "resume":
        assert rc == agent_mod.ERR_UNSUPPORTED_CONTROL and res["error"] == "circuit_required"
        assert res["message"] == "Orca cannot resume this print. Resume it on the Hub."
    else:
        assert rc == ERR_OK, res


def _commands_sent(hub) -> int:
    return sum(1 for method, path in hub.requests if method == "POST" and path.endswith("/commands"))


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_mr_at_x0083_control_sends_the_status_attempt_and_observation(hub_agent, action):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused" if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    _assert_control_result(action, rc, res)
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


OTHER = "9a3d5c71-2b4e-4f80-8c16-7e5d4b3a2f19"  # a second attempt that replaced the first on the same printer


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
@pytest.mark.parametrize("pin", [{"attempt_id": ATTEMPT}, {"attempt_id": ATTEMPT, "job_id": "j-1"},
                                 {"attempt_id": ATTEMPT.upper(), "attempt_revision": REVISION}])
def test_mr_at_x0083_a_named_attempt_is_not_swapped_for_the_next_one(hub_agent, action, pin):
    """D29: the status switches to another attempt; a command naming the first one must not reach the second."""
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt())
    assert agent.refresh_status_async("ep-a")
    agent._queue.join()
    hub.status_by_endpoint["ep-a"] = _status(_attempt(attempt_id=OTHER, attempt_revision=1, state="paused"
                                                      if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a", **pin)
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert res["message"] == agent_mod.ATTEMPT_CHANGED_MESSAGE
    assert hub.commands == []


JOB = "3e8f1a26-7c4b-4d95-b0a2-6f1e9c8d7b53"  # the Hub job (submit receipt `job_id`) the first attempt prints
OTHER_JOB = "c5b2e7d4-1f3a-4a68-9e0b-2d7c6f5a4e81"  # another job, whose attempt replaced the first


def _without_job(block: dict) -> dict:
    block = dict(block)
    block.pop("job_id", None)
    return block


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
@pytest.mark.parametrize("served", ["absent", "null"])
@pytest.mark.parametrize("pin", [{"job_id": JOB}, {"job_id": "j-1"}, {"job_id": JOB, "attempt_id": ATTEMPT},
                                 {"job_id": JOB, "attempt_id": ATTEMPT, "attempt_revision": REVISION}])
def test_mr_at_x0083_a_named_job_the_hub_cannot_confirm_is_refused(hub_agent, action, served, pin):
    """D32: a Hub whose `attempt` block has no `job_id` (0.8.2), or a null one, cannot confirm which job is printing,
    so a command that names a job is refused and nothing is sent, even with a matching attempt pin."""
    hub, agent = hub_agent
    state = "paused" if action == "resume" else "running"
    block = _attempt(state=state, job_id=None) if served == "null" else _without_job(_attempt(state=state))
    hub.status_by_endpoint["ep-a"] = _status(block)
    rc, res = getattr(agent, f"{action}_print")("ep-a", **pin)
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert res["message"] == agent_mod.JOB_UNCONFIRMED_MESSAGE
    assert hub.commands == []


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_mr_at_x0083_no_job_named_acts_on_a_hub_that_names_no_job(hub_agent, action):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused" if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    _assert_control_result(action, rc, res)
    assert hub.commands[-1]["attempt_id"] == ATTEMPT


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
@pytest.mark.parametrize("job_id", [JOB, "j-1"])
def test_mr_at_x0083_a_named_job_is_not_swapped_for_another_job(hub_agent, action, job_id):
    """D29: the status shows another job's attempt; a command naming the first job must not reach it."""
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(attempt_id=OTHER, job_id=OTHER_JOB,
                                                      state="paused" if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a", job_id=job_id)
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert res["message"] == agent_mod.ATTEMPT_CHANGED_MESSAGE
    assert hub.commands == []


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
@pytest.mark.parametrize("kwargs", [{"job_id": JOB}, {"job_id": JOB.upper()}, {},
                                    {"job_id": JOB, "attempt_id": ATTEMPT}])
def test_mr_at_x0083_the_named_job_or_no_name_acts(hub_agent, action, kwargs):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(job_id=JOB, state="paused" if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a", **kwargs)
    _assert_control_result(action, rc, res)
    assert hub.commands[-1]["attempt_id"] == ATTEMPT and "job_id" not in hub.commands[-1]   # the Hub's parser has none


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_mr_at_x0083_a_revision_without_its_attempt_is_refused(hub_agent, action):
    """A revision alone cannot say which print it belongs to: after a switch, the new print can have that number."""
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused" if action == "resume" else "running"))
    rc, res = getattr(agent, f"{action}_print")("ep-a", attempt_revision=REVISION)
    assert rc == ERR_ATTEMPT_UNKNOWN and res["message"] == agent_mod.ATTEMPT_CHANGED_MESSAGE
    assert hub.commands == []


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_mr_at_x0083_a_hub_conflict_is_a_changed_print_not_a_connection_error(hub_agent, action):
    """The Hub answers 409 conflict when the print changed between the status read and the send."""
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused" if action == "resume" else "running"))

    def conflict(*_a, **_k):
        raise AgentHttpError(409, "conflict", "")

    agent._client.send_command = conflict
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    assert rc == ERR_ATTEMPT_UNKNOWN and res["error"] == "attempt_unknown"
    assert res["message"] == agent_mod.ATTEMPT_CHANGED_MESSAGE


@pytest.mark.parametrize("action", ["pause", "resume", "cancel"])
def test_mr_at_x0083_a_hub_without_the_attempt_block_is_named_too_old(hub_agent, action):
    """A 0.8.1 Hub's status has no `attempt` key at all: say the Hub is too old, not that no print is running."""
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = {"state": "printing", "connection_state": "connected"}
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    assert rc == ERR_ATTEMPT_UNKNOWN and res["message"] == agent_mod.OLD_HUB_MESSAGE
    assert hub.commands == []


def test_mr_at_x0083_a_null_attempt_still_says_no_print(hub_agent):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(None)
    rc, res = agent.cancel_print("ep-a")
    assert rc == ERR_ATTEMPT_UNKNOWN and res["message"] == agent_mod.NO_ATTEMPT_MESSAGE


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


def test_mr_x0026_resume_without_circuit_points_to_the_hub(hub_agent):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused"))
    rc, res = agent.resume_print("ep-a")
    _assert_control_result("resume", rc, res)
    assert _commands_sent(hub) == 1 and hub.commands[0]["action"] == "resume"
    assert agent.permission_state == "granted"


def test_mr_x0026_older_hub_can_still_queue_a_resume(hub_agent):
    hub, agent = hub_agent
    hub.require_resume_circuit = False
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused"))
    rc, res = agent.resume_print("ep-a")
    assert rc == ERR_OK and res["outcome"] == "queued"
    assert _commands_sent(hub) == 1 and hub.commands[0]["action"] == "resume"


@pytest.mark.parametrize("action,status,code", [
    ("resume", 422, "invalid_revision"),
    ("resume", 500, "circuit_required"),
    ("pause", 422, "circuit_required"),
    ("cancel", 422, "circuit_required"),
])
def test_mr_x0026_only_a_resume_refused_for_its_circuit_points_to_the_hub(hub_agent, monkeypatch, action, status, code):
    hub, agent = hub_agent
    hub.status_by_endpoint["ep-a"] = _status(_attempt(state="paused" if action == "resume" else "running"))
    send_json = hub.RequestHandlerClass._send_json

    def answer(handler, http_status, payload):
        if handler.path.endswith("/commands"):
            return send_json(handler, status, {"error": code})
        return send_json(handler, http_status, payload)

    monkeypatch.setattr(hub.RequestHandlerClass, "_send_json", answer)
    rc, res = getattr(agent, f"{action}_print")("ep-a")
    assert _commands_sent(hub) == 1 and hub.commands[0]["action"] == action
    assert agent.permission_state == "granted"
    assert rc == agent_mod.ERR_CONNECTION_FAILED
    assert "message" not in res
