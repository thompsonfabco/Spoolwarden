"""RTA-X0168: the page's state says whether this Hub can switch the demo on (`demo_available`), so the Start card and
Settings > General can leave out "Try the demo" / "Try with sample data" instead of offering a button that answers 404;
it also carries `demo` (on or off), which the page's banner reads."""
from __future__ import annotations

from test_console_core import PLANTED, app, helper, owned  # noqa: F401
from test_setup_page import client, env, post  # noqa: F401

from spoolwarden import demo


def _state(app) -> dict:
    r = client(app).get("/setup/api/state")
    assert r.status_code == 200
    return r.json()


def test_x0168_a_hub_whose_demo_cannot_be_switched_on_says_so(app, owned, monkeypatch):
    monkeypatch.setattr(demo, "MOUNTABLE", False)
    st = _state(app)
    assert st["demo_available"] is False and st["demo"] is False


def test_x0168_the_flag_follows_the_demo_switch(app, owned, monkeypatch):
    monkeypatch.setattr(demo, "MOUNTABLE", True)
    assert _state(app)["demo_available"] is True


def test_x0168_no_demo_with_enterprise_on():
    assert demo.available(frozenset({"server", "enterprise"})) is False
    assert demo.available(frozenset({"server"})) is demo.MOUNTABLE
