"""A reauthentication at the identity provider is durable (A1-2): the aal it asks for and its request time are typed
columns of its pending sign-in (`auth.signin_pending.reauth`, `reauth_min_aal`, `reauth_requested_at`), so the
answer's checks read them from the database, never from the engine's process memory. A restart between the request
and a short answer still gives 403 `step_up_unavailable`, and hands out nothing.

Run against the real engine and PostgreSQL store."""
from __future__ import annotations

import datetime as dt
import time

from spoolwarden.enterprise.auth import pending as pending_mod
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.store import get as get_store
from test_enterprise_r12_sso_reauth import (  # noqa: F401  (env is a fixture)
    AC,
    _ctx,
    _Idp,
    _saml_response,
    _saml_start,
    env,
)


def _reset_engine_process_state() -> None:
    """What a restart of the kit server loses: every table the sign-in engine keeps in this process (its store-state
    note excepted, which is no sign-in state)."""
    for name, value in list(vars(signin).items()):
        if name.startswith("_") and name.isupper() and name != "_STORE_STATE" and isinstance(value, dict):
            value.clear()


def _pending(ref: str):
    with get_store("service").write.task("signin") as tx:
        return pending_mod.get(tx, ref)


def _assert_short_answer(out) -> None:
    assert (out.state, out.error_code, out.http_status) == ("REFUSED", "step_up_unavailable", 403), out
    assert out.session_token == "" and out.session is None and out.principal is None, out


def test_a1_2_the_reauthentication_is_stored_on_its_pending_sign_in(env, monkeypatch):
    """Before: the pending row had no such columns; the request lived only in the engine's process memory."""
    idp = _Idp(monkeypatch, sub="sub-a1-durable-row")
    t0 = dt.datetime.now(dt.timezone.utc)
    out, _ = idp.start(reauth_aal=2)
    pend = _pending(out.pending_ref)
    assert pend is not None and pend.reauth is True and pend.reauth_min_aal == 2, pend
    assert abs((pend.reauth_requested_at - t0).total_seconds()) < 60, (pend.reauth_requested_at, t0)
    fresh, _ = idp.start(reauth_aal=1)
    pend = _pending(fresh.pending_ref)
    assert pend.reauth is True and pend.reauth_min_aal == 1, pend
    plain, _ = idp.start()
    pend = _pending(plain.pending_ref)
    assert pend.reauth is False and pend.reauth_min_aal is None and pend.reauth_requested_at is None, pend


def test_a1_2_an_oidc_reauthentication_outlives_a_restart(env, monkeypatch):
    """Before: with the engine's process state reset between the request and the answer, a short (aal 1) answer to a
    reauthentication asking for aal 2 was taken as an ordinary sign-in and handed out a session."""
    idp = _Idp(monkeypatch, sub="sub-a1-durable")
    out, _ = idp.start(reauth_aal=2)
    _reset_engine_process_state()
    short = idp.answer(out, amr=["pwd"], auth_time=int(time.time()))
    _assert_short_answer(short)


def test_a1_2_a_saml_reauthentication_outlives_a_restart(env):
    """Before: as for OIDC, the SAML answer after a reset was an ordinary sign-in and handed out a session."""
    again = _saml_start(reauth_aal=2)
    _reset_engine_process_state()
    resp = _saml_response(again.challenge.data["request_id"], name_id="saml-a1-durable",
                          acr=AC + "PasswordProtectedTransport")
    short = signin.continue_step(again.pending_ref, "saml", {"saml_response": resp}, _ctx())
    _assert_short_answer(short)


def test_a1_2_an_answer_older_than_the_stored_request_is_refused_after_a_restart(env, monkeypatch):
    """The request time is read from the row: after a reset an answer signed in before the request (less the skew)
    is still refused, a fresh one accepted."""
    idp = _Idp(monkeypatch, sub="sub-a1-durable-time")
    out, _ = idp.start(reauth_aal=1)
    _reset_engine_process_state()
    late = idp.answer(out, amr=["pwd"], auth_time=int(time.time()) - 3600)
    assert late.state == "REFUSED" and late.session_token == "", late
    out, _ = idp.start(reauth_aal=1)
    _reset_engine_process_state()
    ok = idp.answer(out, amr=["pwd"], auth_time=int(time.time()))
    assert ok.state == "COMPLETE" and ok.session_token, ok
