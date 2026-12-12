"""Server wave 2, auth group: a loopback browser is never locked out by a Home network list (RTA-X0361)."""
from __future__ import annotations

import pytest

from spoolwarden.helper import ops_storage

LOOPBACK_KEY = "loopback"   # what the setup page reports as the client for any loopback address


@pytest.mark.parametrize("client", [LOOPBACK_KEY, " loopback ", "127.0.0.1", "::1"])
def test_loopback_client_is_not_locked_out(client):
    assert ops_storage._lan_lockout_refusal({"client": client}, ["192.168.0.0/16"]) is None


def test_lan_client_outside_the_new_list_is_still_refused():
    assert ops_storage._lan_lockout_refusal({"client": "10.1.2.3"}, ["192.168.0.0/16"]) is not None


def test_lan_client_inside_the_new_list_is_accepted():
    assert ops_storage._lan_lockout_refusal({"client": "192.168.1.5"}, ["192.168.0.0/16"]) is None
