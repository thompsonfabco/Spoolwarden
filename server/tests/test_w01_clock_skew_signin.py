"""A sign-in on the Hub page works with the Hub's clock 10 minutes from the database's, behind or ahead."""
from __future__ import annotations

import datetime as real_dt
import sys
import time
import types

import jwt.api_jwt
import pytest

import test_enterprise_char_signin as cs
import test_enterprise_r12_sso_reauth as sso
from spoolwarden.enterprise import sessions, users
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.store import get as get_store
from test_enterprise_char_signin import api_app, enterprise_signin_env  # noqa: F401
from test_enterprise_r12_sso_reauth import env  # noqa: F401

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

    def move(minutes: int, *also) -> None:     # `also`: test modules that stand in for a provider on the Hub's clock
        off[0] = minutes * 60.0
        monkeypatch.setattr(time, "time", lambda: REAL_TIME() + off[0])
        for name, module in list(sys.modules.items()):
            if module is None or not (name.startswith("spoolwarden") or module in also):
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


# ---------- company sign-in: OIDC and SAML, the provider on the Hub's clock ----------

def _company(kind: str, monkeypatch):
    """A started sign-in at `kind`'s provider and the function that answers it."""
    if kind == "oidc":
        idp = sso._Idp(monkeypatch)
        out, _ = idp.start()
        return out, lambda **late: idp.answer(out, **late)
    out = sso._saml_start()

    def answer():
        response = sso._saml_response(out.challenge.data["request_id"], name_id="skewed@example.test")
        return signin.continue_step(out.pending_ref, "saml", {"saml_response": response}, sso._ctx())

    return out, answer


@pytest.mark.parametrize("kind", ["oidc", "saml"])
@pytest.mark.parametrize("skew", [-10, 10], ids=["hub-clock-behind", "hub-clock-ahead"])
def test_a_company_sign_in_with_the_clocks_apart(env, hub_clock, monkeypatch, skew, kind):
    hub_clock(skew, sso, jwt.api_jwt)     # the Hub's process has one clock, its JWT library included
    _, answer = _company(kind, monkeypatch)
    out = answer()
    assert out.state == "COMPLETE", out


@pytest.mark.parametrize("kind,table", [("oidc", "federation.oidc_flow"), ("saml", "federation.saml_request")])
@pytest.mark.parametrize("skew", [-10, 10], ids=["hub-clock-behind", "hub-clock-ahead"])
def test_an_expired_company_sign_in_is_refused_with_the_clocks_apart(env, hub_clock, monkeypatch, pg_role_conn,
                                                                     skew, kind, table):
    hub_clock(skew, sso, jwt.api_jwt)     # the Hub's process has one clock, its JWT library included
    _, answer = _company(kind, monkeypatch)
    with pg_role_conn("postgres") as db:     # past its time on the database's clock; the pending sign-in itself lives on
        assert db.execute(f"UPDATE {table} SET expires_at = statement_timestamp() - interval '1 second'").rowcount == 1
        db.commit()
    out = answer()
    assert out.state == "REFUSED" and _sessions() == 0, out


def test_a_provider_token_out_of_its_time_is_still_refused(env, monkeypatch):
    idp = sso._Idp(monkeypatch)
    now = int(time.time())
    out = idp.sign_in(iat=now - 1200, exp=now - 600)
    assert out.state == "REFUSED" and _sessions() == 0, out


def test_a_saml_answer_out_of_its_time_is_still_refused(env, monkeypatch):
    _, answer = _company("saml", monkeypatch)
    real = sso.dt

    class Late(real.datetime):
        @classmethod
        def now(cls, tz=None):
            return real.datetime.now(tz) - real.timedelta(minutes=20)

    monkeypatch.setattr(sso, "dt", types.SimpleNamespace(datetime=Late, timedelta=real.timedelta, timezone=real.timezone))
    out = answer()
    assert out.state == "REFUSED" and _sessions() == 0, out


def _sessions() -> int:
    with get_store("helper").read.helper() as tx:
        return tx.cur.execute("SELECT count(*) FROM auth.session").fetchone()[0]
