"""Reauthentication at the identity provider: the clock skew of its time check and the short answer (A1-1, A1-3),
run against the real engine and PostgreSQL store.

- A reauthentication's OIDC `auth_time` or SAML `AuthnInstant` must be at or after the request time less the
  modules' 120 s clock skew: earlier is refused, within it is accepted.
- A short reauthentication's new session is ended before any cookie or token is returned, and the older session
  keeps its own aal and sign-in time.
"""
from __future__ import annotations

import datetime as dt
import time

from spoolwarden.enterprise import oidc_auth, saml_auth
from spoolwarden.enterprise.auth import signin
from test_enterprise_r12_sso_reauth import (  # noqa: F401  (env is a fixture)
    AC,
    _ctx,
    _Idp,
    _saml_response,
    _saml_start,
    _user_sessions,
    env,
)

SKEW_S = 120


def test_a1_1_both_modules_use_the_same_120_s_skew():
    assert oidc_auth.CLOCK_SKEW_S == SKEW_S and saml_auth.CLOCK_SKEW_S == SKEW_S
    reauth = oidc_auth.Reauth(required_aal=1, requested_at=1_000_000.0)
    at = lambda ts: dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
    assert oidc_auth.reauth_time_ok(at(1_000_000.0 - SKEW_S), reauth)
    assert not oidc_auth.reauth_time_ok(at(1_000_000.0 - SKEW_S - 1), reauth)
    assert oidc_auth.reauth_time_ok(at(1_000_000.0 + 5), reauth)
    assert not oidc_auth.reauth_time_ok(None, reauth)


def test_a1_1_an_oidc_auth_time_before_the_request_less_the_skew_is_refused(env, monkeypatch):
    idp = _Idp(monkeypatch, sub="sub-a1-skew")
    t0 = time.time()
    out, _ = idp.start(reauth_aal=1)
    late = idp.answer(out, amr=["pwd"], auth_time=int(t0) - (SKEW_S + 10))
    assert (late.state, late.error_code) == ("REFUSED", "invalid_token"), late
    assert late.session_token == ""


def test_a1_1_an_oidc_auth_time_within_the_skew_is_accepted(env, monkeypatch):
    idp = _Idp(monkeypatch, sub="sub-a1-skew-ok")
    t0 = time.time()
    out, _ = idp.start(reauth_aal=1)
    ok = idp.answer(out, amr=["pwd"], auth_time=int(t0) - (SKEW_S - 10))
    assert ok.state == "COMPLETE", ok
    assert ok.session_token


def _saml_answer(name_id: str, authn_instant: dt.datetime):
    out = _saml_start(reauth_aal=1)
    resp = _saml_response(out.challenge.data["request_id"], name_id=name_id, authn_instant=authn_instant)
    return signin.continue_step(out.pending_ref, "saml", {"saml_response": resp}, _ctx())


def test_a1_1_a_saml_authn_instant_before_the_request_less_the_skew_is_refused(env):
    t0 = dt.datetime.now(dt.timezone.utc)
    late = _saml_answer("saml-a1-skew", t0 - dt.timedelta(seconds=SKEW_S + 10))
    assert (late.state, late.error_code) == ("REFUSED", "invalid_assertion"), late
    assert late.session_token == ""


def test_a1_1_a_saml_authn_instant_within_the_skew_is_accepted(env):
    t0 = dt.datetime.now(dt.timezone.utc)
    ok = _saml_answer("saml-a1-skew-ok", t0 - dt.timedelta(seconds=SKEW_S - 10))
    assert ok.state == "COMPLETE", ok
    assert ok.session_token


# ---------------------------------------------------------------- A1-3: the short reauthentication


def _assert_nothing_handed_out(out):
    assert (out.state, out.error_code, out.http_status) == ("REFUSED", "step_up_unavailable", 403), out
    assert out.session_token == "" and out.session is None and out.principal is None, out
    assert out.device_marker == "", out


def _assert_older_untouched(older: dict):
    rows = _user_sessions(older["user_id"])
    assert [r.id for r in rows] == [older["id"]], rows          # the short session is gone, the older one stays
    assert rows[0].aal == older["aal"] == 1, rows[0]
    assert abs(rows[0].auth_time.timestamp() - float(older["auth_time"])) < 1, (rows[0].auth_time, older)


def test_a1_3_a_short_oidc_reauthentication_hands_out_nothing_and_leaves_the_older_session(env, monkeypatch):
    idp = _Idp(monkeypatch, sub="sub-a1-short")
    older = idp.sign_in(amr=["pwd"], auth_time=int(time.time()) - 600)
    assert older.state == "COMPLETE" and older.session["aal"] == 1, older
    short = idp.sign_in(reauth_aal=2, amr=["pwd"], auth_time=int(time.time()))
    _assert_nothing_handed_out(short)
    _assert_older_untouched(older.session)


def test_a1_3_a_short_saml_reauthentication_hands_out_nothing_and_leaves_the_older_session(env):
    name_id = "saml-a1-short"
    first = _saml_start()
    resp = _saml_response(first.challenge.data["request_id"], name_id=name_id, acr=AC + "PasswordProtectedTransport",
                          authn_instant=dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10))
    older = signin.continue_step(first.pending_ref, "saml", {"saml_response": resp}, _ctx())
    assert older.state == "COMPLETE" and older.session["aal"] == 1, older
    again = _saml_start(reauth_aal=2)
    resp = _saml_response(again.challenge.data["request_id"], name_id=name_id, acr=AC + "PasswordProtectedTransport")
    short = signin.continue_step(again.pending_ref, "saml", {"saml_response": resp}, _ctx())
    _assert_nothing_handed_out(short)
    _assert_older_untouched(older.session)
