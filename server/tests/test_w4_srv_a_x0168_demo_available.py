"""RTA-X0168: the page's state says whether "Try the demo" would work from the setup page now (`demo_available`), so
the Start card and Settings > General can leave the button out instead of offering one that answers 404 or 409. True
only when the page's route (`POST /setup/api/demo`) is mounted, this version can mount the demo, Enterprise is off
and the Hub is empty (or the demo is already on). The state also carries `demo` (on or off) for the page's banner."""
from __future__ import annotations

import pytest
from test_console_core import PLANTED, app, helper, owned  # noqa: F401
from test_setup_page import client, env, post  # noqa: F401

from spoolwarden import demo

HOME = frozenset({"server"})                 # the modules of a Hub without Enterprise


def _state(app) -> dict:
    r = client(app).get("/setup/api/state")
    assert r.status_code == 200
    return r.json()


@pytest.fixture
def hub(monkeypatch):
    """The demo's inputs: mountable, off, and an emptiness answer (None = empty, a reason, or an error to raise)."""
    asked = []

    def set_hub(empty=None, on=False, mountable=True):
        monkeypatch.setattr(demo, "MOUNTABLE", mountable)
        monkeypatch.setattr(demo, "is_on", lambda: on)

        def real_data(*a, **kw):
            asked.append(True)
            if isinstance(empty, Exception):
                raise empty
            return empty
        monkeypatch.setattr(demo, "real_data", real_data)
        return asked
    return set_hub


def test_x0168_the_page_route_is_not_mounted_so_the_state_says_no(app, owned, hub):
    asked = hub()
    st = _state(app)
    assert st["demo_available"] is False and st["demo"] is False
    assert asked == []                         # no inventory read for a route that is not there


def test_x0168_an_empty_hub_with_the_route_can_start_it(hub):
    hub()
    assert demo.available(HOME, page_route=True) is True


@pytest.mark.parametrize("why", ["spools", "printers"])
def test_x0168_a_hub_with_real_data_cannot(hub, why):
    hub(empty=why)
    assert demo.available(HOME, page_route=True) is False


def test_x0168_a_hub_that_cannot_tell_if_it_is_empty_cannot(hub):
    hub(empty=demo.CannotTell())
    assert demo.available(HOME, page_route=True) is False


def test_x0168_no_demo_with_enterprise_on_or_when_this_version_cannot_mount_it(hub):
    asked = hub()
    assert demo.available(HOME | {"enterprise"}, page_route=True) is False
    hub(mountable=False)
    assert demo.available(HOME, page_route=True) is False
    assert demo.available(HOME, page_route=False) is False
    assert asked == []


def test_x0168_a_demo_already_on_stays_available(hub):
    hub(empty="spools", on=True)
    assert demo.available(HOME, page_route=True) is True
