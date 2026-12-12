"""Server wave 1, auth group: the restricted Hub state reply carries no live summaries (RTA-X0133)."""
from __future__ import annotations

import pytest

from spoolwarden.setup_console import summaries
from spoolwarden.setup_page import app as setup_app

ADMIN = {"username": "root", "role": "administrator"}   # a signed-in administrator


def _page():
    """A SetupPage without its constructor: `_state` only needs `_state_body` and the overview cache."""
    page = setup_app.SetupPage.__new__(setup_app.SetupPage)
    page.overview_cache = None
    return page


def _body(restricted):
    return {"enterprise": {"restricted": restricted}, "devices": [], "readers": {"list": []},
            "printers": {"list": []}, "mode": "custom"}


@pytest.mark.parametrize("restricted", [True])
def test_x0133_restricted_state_has_no_live_summaries(monkeypatch, restricted):
    """A sign-in page or a restricted session gets every navigation summary empty and builds none of them (the
    Recent one reads the newest intake record: a spool id and when it was saved)."""
    page = _page()
    monkeypatch.setattr(page, "_state_body", lambda **kw: _body(restricted))
    built = []   # calls of summaries.build
    monkeypatch.setattr(summaries, "build", lambda *a, **k: built.append(a) or {"recent": "Newest: spool 9, just now"})
    out = page._state(unlocked=False, user=None)
    assert built == []
    assert set(out["summaries"]) == set(summaries.SECTIONS) and all(v is None for v in out["summaries"].values())


def test_x0133_unrestricted_state_keeps_the_summaries(monkeypatch):
    page = _page()
    monkeypatch.setattr(page, "_state_body", lambda **kw: _body(False))
    monkeypatch.setattr(summaries, "build", lambda *a, **k: {"recent": "Newest: spool 9, just now"})
    assert page._state(unlocked=True, user=ADMIN)["summaries"] == {"recent": "Newest: spool 9, just now"}


@pytest.mark.parametrize("multiuser,rbac_on,user,want", [
    (True, False, None, True),                                                  # the sign-in page
    (True, False, {"role": "operator"}, True),                                  # rbac off: a non-admin is held out
    (True, True, {"role": "operator", "restrictions": ["enrol_phr"]}, True),    # a restricted session
    (True, True, {"role": "operator", "must_change_password": True}, True),
    (True, True, {"role": "operator", "mfa_enroll_required": True}, True),
    (True, False, ADMIN, False),
    (True, True, {"role": "operator"}, False),
    (False, False, None, False),                                                # no multi-user login: not restricted
])
def test_x0133_the_restriction_rule(multiuser, rbac_on, user, want):
    assert setup_app.enterprise_restricted(multiuser, rbac_on, user) is want
