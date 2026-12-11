"""RTA-X0011 (client half): a Hub that refuses the agent's service-account token is not an offline printer.

The Hub's gateway list and status routes accept only user sessions today (server `private_api._proof`), so they answer
the agent's `fka_` token with 401. The agent showed that as `connection_error`, the same as a Hub it cannot reach. It
now says `credential_refused` for a 401 or 403, so the user is sent to the token and not to the network.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orca_spoolwarden_agent import SpoolwardenOrcaAgent  # noqa: E402
from orca_spoolwarden_agent.client import AgentHttpError  # noqa: E402


class _Hub:
    """Stands in for SpoolwardenHttpClient: get_status raises what the test gives it."""

    def __init__(self, exc: Exception):
        self.exc = exc  # the error every status read raises

    def get_status(self, endpoint_id: str) -> dict:
        raise self.exc


def _reason(exc: Exception) -> str:
    agent = SpoolwardenOrcaAgent("https://localhost:9", "fka_scoped_agent_token")
    try:
        agent._client = _Hub(exc)
        agent.select_endpoint("ep-a")
        assert agent.refresh_status_async("ep-a")
        agent._queue.join()
        return agent.last_envelope["print"]["spoolwarden_reason"]
    finally:
        agent.shutdown()


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_token_is_reported_as_such(status):
    assert _reason(AgentHttpError(status, "unauthorized", "no such user")) == "credential_refused"


@pytest.mark.parametrize("exc", [OSError("no route"), AgentHttpError(502, "bad_gateway")])
def test_an_unreachable_hub_stays_a_connection_error(exc):
    assert _reason(exc) == "connection_error"
