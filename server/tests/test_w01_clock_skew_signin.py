"""A sign-in on the Hub page works with the Hub's clock 10 minutes from the database's, behind or ahead."""
from __future__ import annotations

import datetime as real_dt
import sys
import time
import types

import pytest

import test_enterprise_char_signin as cs
from spoolwarden.enterprise import sessions, users
from test_enterprise_char_signin import api_app, enterprise_signin_env  # noqa: F401

REAL_DATETIME, REAL_TIME = real_dt.datetime, time.time     # kept before any of it is replaced


@pytest.fixture
def hub_clock(monkeypatch):
    """Move the clock of the Hub's Python alone; PostgreSQL keeps its own."""
    off = [0.0]     # seconds the Hub is ahead of the database

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, REAL_DATETIME)

    class Skewed(REAL_DATETIME, metaclass=_Meta):
        @classmethod
        def now(cls, tz=None):
            return REAL_DATETIME.now(tz) + real_dt.timedelta(seconds=off[0])

    shim = types.ModuleType("skewed_datetime")     # for the modules that import `datetime` itself
    shim.__dict__.update({k: v for k, v in vars(real_dt).items() if not k.startswith("__")})
    shim.datetime = Skewed

    def move(minutes: int) -> None:
        off[0] = minutes * 60.0
        monkeypatch.setattr(time, "time", lambda: REAL_TIME() + off[0])
        for name, module in list(sys.modules.items()):
            if module is None or not name.startswith("spoolwarden"):
                continue
            for key, value in list(vars(module).items()):
                if value is REAL_DATETIME:
                    monkeypatch.setattr(module, key, Skewed)
                elif value is real_dt:
                    monkeypatch.setattr(module, key, shim)

    return move


@pytest.mark.parametrize("skew", [-10, 10], ids=["hub-clock-behind", "hub-clock-ahead"])
def test_a_password_sign_in_with_the_clocks_apart(enterprise_signin_env, hub_clock, skew):
    cs._toggles()
    users.create_user("op", "operator", password=cs.OP_PW)
    hub_clock(skew)
    assert cs._hub_session_cookie("op", cs.OP_PW)


@pytest.mark.parametrize("skew", [-10, 10], ids=["hub-clock-behind", "hub-clock-ahead"])
def test_a_two_step_sign_in_with_the_clocks_apart(enterprise_signin_env, api_app, monkeypatch, hub_clock, skew):
    cs._toggles()
    cs._wire_helper(monkeypatch, cs._real_helper_call)
    users.create_user("op", "operator", password=cs.OP_PW)
    hub_clock(skew)
    secret, _ = cs._enrol_totp(api_app, "op", cs.OP_PW)     # enrolled on the Hub's skewed clock, as a real Hub would
    sessions.clear_rate_limits()
    client = cs._setup_client()
    first = client.post("/auth/login", headers=cs.ORIGIN, json={"username": "op", "password": cs.OP_PW})
    assert first.status_code == 200 and first.json().get("mfa_required"), first.text
    second = client.post("/auth/mfa/verify", headers=cs.ORIGIN,
                         json={"mfa_token": first.json()["mfa_token"], "code": cs._next_totp(secret)})
    assert second.status_code == 200 and client.cookies.get(sessions.SESSION_COOKIE), second.text
