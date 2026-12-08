"""RG-003 (A-99), engine half: the RelayState a SAML sign-in sends to the IdP is opaque, never the pending reference,
so a captured ACS POST (SAMLResponse and RelayState) completes no sign-in from another browser. The reviewer's proof
(test_saml_acs_post_completes_in_another_browser) printed COMPLETE with a token for the attacker; it must be REFUSED.

Run against the real engine and PostgreSQL store, with an IdP response signed locally."""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from spoolwarden.enterprise import saml_auth
from spoolwarden.enterprise.auth import signin
from test_enterprise_rc1_federation import (  # noqa: F401  (env is a fixture)
    _ctx,
    _saml_response,
    env,
)


def _relay_sent(out) -> str:
    q = parse_qs(urlsplit(out.challenge.data["redirect_url"]).query)
    return q["RelayState"][0]


def test_rg003_relay_state_sent_to_the_idp_is_not_the_pending_reference(env):
    out = signin.begin("saml", {}, _ctx("198.51.100.7"))
    assert out.state == "CHALLENGE", out
    relay = _relay_sent(out)
    assert relay != out.pending_ref
    assert out.pending_ref not in relay
    assert relay == saml_auth.relay_state_for(out.pending_ref)


def test_rg003_saml_acs_post_completes_in_another_browser(env):
    """A's proof: the victim begins, the IdP answers its request, and the attacker continues with the RelayState
    the IdP posted back. It completed with a token; now it is refused, and the victim's own sign-in still works."""
    victim = signin.begin("saml", {}, _ctx("198.51.100.7"))
    assert victim.state == "CHALLENGE", victim
    relay = _relay_sent(victim)
    captured = _saml_response(victim.challenge.data["request_id"], name_id="saml-rg003-victim")

    stolen = signin.continue_step(relay, "saml", {"saml_response": captured, "relay_state": relay},
                                  _ctx("203.0.113.66"))
    assert stolen.state == "REFUSED", stolen
    assert not stolen.session_token and stolen.session is None, stolen

    own = signin.continue_step(victim.pending_ref, "saml", {"saml_response": captured, "relay_state": relay},
                               _ctx("198.51.100.7"))
    assert own.state == "COMPLETE", own
    assert own.session["auth_method"] == "saml"
