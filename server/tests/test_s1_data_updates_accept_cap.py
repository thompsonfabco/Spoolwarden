"""The phone web app's preset-update accept takes the names the backend takes (F1): 2000 names is more than 64 KiB."""
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden.web import mcp_tools
from spoolwarden.web.intake import IntakeApp

HOME = ("192.168.1.20", 50000)       # a LAN client address the app serves


@pytest.fixture
def seen(monkeypatch):
    got = []                         # (stamp, number of names) of every accept that reached the tools

    def accept(self, stamp, names):
        got.append((stamp, len(names)))
        return {"ok": True}
    monkeypatch.setattr(mcp_tools.Tools, "accept_preset_updates", accept)
    return got


def _post(names):
    tools = mcp_tools.Tools(object())
    routes = IntakeApp(tools, public_url=None, lan_cidrs=["192.168.1.0/24"], push=False, host_ok=lambda r: True).routes()
    c = TestClient(Starlette(routes=routes), base_url="https://hub.local:8710", client=HOME)
    return c.post("/intake/api/updates_accept", json={"stamp": "s", "names": names},
                  headers={"Origin": "https://hub.local:8710"})


def test_two_thousand_names_pass_the_first_hop(seen):
    r = _post([f"Filament preset number {i:04d} " + "x" * 40 for i in range(2000)])
    assert r.status_code == 200, r.text
    assert seen == [("s", 2000)]


def test_a_body_over_one_mebibyte_is_still_refused(seen):
    r = _post(["x" * 1000 for _ in range(1100)])
    assert r.status_code == 413 and seen == []
