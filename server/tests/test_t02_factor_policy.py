"""AT02-AT04, interface 4: factor providers and the network rules of the Setup sign-in, against a real stored
Enterprise policy in PostgreSQL. Providers are registered in the real registry and reached through the Hub's generic
factor routes (`/auth/factor/begin`, `/auth/factor/verify`) and the helper; the network cases go through the Setup
page's own access check. Sign-in sources these cases depend on: enterprise/auth/registry.py,
enterprise/auth/providers/__init__.py, enterprise/auth/types.py, enterprise/auth/signin/{__init__,flow_begin,
flow_continue,factor_dispatch}.py, setup_page/app.py (`_lan`, `_effective_client_ip`), setup_page/proxy.py,
enterprise/lan.py, enterprise/policy/ (stored policy), helper/ops_enterprise_policy.py,
setup_console/enterprise/routes_policy.py."""
from __future__ import annotations

from datetime import datetime, timezone

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, helper as setup_helper, setup_code, setup_page
from spoolwarden.enterprise import policy, sessions, users
from spoolwarden.enterprise.auth import registry
from spoolwarden.enterprise.auth.providers import in_helper_context
from spoolwarden.enterprise.auth.types import FactorResult
from spoolwarden.helper import tx as helper_tx
from test_enterprise_dummy_provider import DUMMY_FIRST_SECRET, DummyFirstFactorProvider  # noqa: F401
from test_enterprise_dummy_provider import dummy_providers, env  # noqa: F401 - the fixtures

pytestmark = pytest.mark.datastore_legacy_split    # the stored policy needs the record the Enterprise tests get
BASE = "https://workshop-hub:8710"      # the Setup page's own origin
ORIGIN = {"Origin": BASE}              # what a browser sends with a POST
CODE = "24681357"                      # the setup code the policy route is given
PASSWORD = "Dummy-Strong-Pass-91!"     # the test user's password (never used by these cases)
HOME = "192.168.50.0/24"               # the home network range in the settings
PROXY = "10.9.0.0/24"                  # the trusted proxy range in the stored policy


def _hub(peer: str = "127.0.0.1") -> TestClient:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=(peer, 1234), base_url=BASE)


def _admin() -> TestClient:
    """The Setup page with the built-in administrator signed in, who may save policy."""
    hub = _hub()
    token, _ = enterprise_seal.mint_test_session(users.get_by_username("boss"), kind="browser", auth_method="local",
                                                 mfa_satisfied=True, seal=True)
    hub.cookies.set(sessions.SESSION_COOKIE, token)
    return hub


def _admitted(provider_id: str, assertion: str) -> bool:
    """One first-factor sign-in of the test user through the Hub's generic routes; True when the Hub signed it in."""
    hub = _hub()
    began = hub.post("/auth/factor/begin", headers=ORIGIN, json={"provider": provider_id, "username": "alice"})
    if began.status_code != 200:
        return False
    proof = {"username": "alice", "assertion": assertion}
    done = hub.post("/auth/factor/verify", headers=ORIGIN,
                    json={"pending_ref": began.json()["pending_ref"], "provider": provider_id, "proof": proof})
    return done.status_code == 200 and done.json().get("ok") is True and sessions.SESSION_COOKIE in hub.cookies


def _stored() -> dict:
    return policy.load_policy(apply_break_glass=False)


def _version(pg_store) -> int:
    with pg_store["helper"].read.helper() as rtx:
        return helper_tx._repos().policy.current(rtx).version


@pytest.fixture
def stored(env, pg_store):
    """The `env` of the dummy provider tests (multi-user sign-in on, stored in PostgreSQL) with no second factor owed,
    plus a user, the setup code and a home network range in the settings."""
    setup_code.write(CODE)
    pol = policy.load_policy()
    pol["toggles"]["mfa_enabled"] = False          # a first factor alone signs the user in
    policy.save_policy(pol)
    cfg = config.load()
    config.save({**cfg, "web": {**cfg.get("web", {}), "lan": [HOME]}})
    users.create_user("alice", "operator", password=PASSWORD)
    users.create_user("boss", "administrator", password=PASSWORD)    # a policy save needs an administrator to exist
    return pg_store


class _Admitting(DummyFirstFactorProvider):
    """Takes any proof as the right one, in the helper, under the id of the valid provider."""

    def verify(self, pending, account, proof, pol, client):
        if not in_helper_context():
            return super().verify(pending, account, proof, pol, client)
        return FactorResult(provider_id=self.id, kind=self.kind, amr=("hwk",), phishing_resistant=True,
                            verified_by="helper", auth_time=datetime.now(timezone.utc), account_id=account.id)


class _Raising(DummyFirstFactorProvider):
    """A registered provider whose proof check fails with an error."""
    id = "dummy_raising"      # its own id

    def verify(self, pending, account, proof, pol, client):
        if in_helper_context():
            raise RuntimeError("provider failed")
        return super().verify(pending, account, proof, pol, client)


class _RaisingApplicable(DummyFirstFactorProvider):
    """A registered provider whose applicability check fails with an error."""
    id = "dummy_raising_applicable"      # its own id

    def applicable(self, account, pol, client):
        raise RuntimeError("provider failed")


class _NoVerify:
    """Everything of a provider but the proof check."""
    id = "dummy_no_verify"              # its own id
    kind = DummyFirstFactorProvider.kind                # the first factor's kind
    roles = DummyFirstFactorProvider.roles              # a first factor
    phishing_resistant = True                           # as the dummy
    verifier = "helper"                                 # the root helper checks the proof
    credential_type = None                              # no credential of its own
    events = DummyFirstFactorProvider.events            # the dummy's audit kinds
    ui = DummyFirstFactorProvider.ui                    # the dummy's form

    def applicable(self, account, pol, client):
        return True

    def begin(self, pending, account, pol, client):
        return DummyFirstFactorProvider().begin(pending, account, pol, client)


def _register(provider) -> None:
    """Register `provider`; a registry that refuses it (a wrong type, a duplicate) is as good as one that ignores it."""
    try:
        registry.register(provider)
    except (TypeError, ValueError):
        pass


def test_the_valid_provider_admits_only_its_proof(stored, dummy_providers):
    assert not _admitted("dummy_first", "wrong-assertion")
    assert _admitted("dummy_first", DUMMY_FIRST_SECRET)


def test_a_duplicate_provider_id_never_admits_and_the_valid_provider_still_works(stored, dummy_providers):
    original = registry.get("dummy_first")
    _register(_Admitting())
    try:
        assert not _admitted("dummy_first", "wrong-assertion")
        assert _admitted("dummy_first", DUMMY_FIRST_SECRET)
        assert registry.get("dummy_first") is original
    finally:
        registry.register(original)


@pytest.mark.parametrize("bad", [object(), "dummy_first", {"id": "dummy_dict"}, _NoVerify(), _Raising(),
                                 _RaisingApplicable()],
                         ids=["object", "string", "dict", "no_verify", "raising", "raising_applicable"])
def test_a_malformed_provider_never_admits_and_the_valid_provider_still_works(stored, dummy_providers, bad):
    _register(bad)
    try:
        if hasattr(bad, "id") and not isinstance(bad, (str, dict)):
            assert not _admitted(bad.id, DUMMY_FIRST_SECRET)
        assert _admitted("dummy_first", DUMMY_FIRST_SECRET)
        assert not _admitted("dummy_first", "wrong-assertion")
    finally:
        if hasattr(bad, "id") and not isinstance(bad, (str, dict)) and bad.id != "dummy_first":
            registry.unregister(bad.id)


def test_a_disabled_provider_never_admits_until_the_stored_policy_enables_it(stored, dummy_providers):
    assert _admitted("dummy_first", DUMMY_FIRST_SECRET)
    current = _stored()
    off = {**current, "toggles": {**current["toggles"], "local_accounts": False}}
    policy.save_policy(off)
    assert not _stored()["toggles"]["local_accounts"]
    assert not _admitted("dummy_first", DUMMY_FIRST_SECRET)
    policy.save_policy(current)
    assert _admitted("dummy_first", DUMMY_FIRST_SECRET)


def _home(peer: str, forwarded: str = "") -> bool:
    """Whether the Setup page lets this peer in as on the home network (and the header, if any, was honoured)."""
    hub = _hub(peer)
    response = hub.get("/setup/api/auth/me", headers={"X-Forwarded-For": forwarded} if forwarded else {})
    assert response.status_code in (200, 403), response.text
    return response.status_code == 200


def _set_proxies(proxies: list[str]) -> None:
    """The stored policy's trusted proxies, written through the real policy route as the Setup page does."""
    response = _admin().post("/setup/api/enterprise/toggles", headers=ORIGIN,
                             json={"code": CODE, "network": {"trusted_proxies": proxies}})
    assert response.status_code == 200, response.text
    assert _stored()["network"]["trusted_proxies"] == proxies


def test_trusted_proxy_and_home_network_follow_the_stored_policy(stored):
    assert _home("192.168.50.7") and not _home("203.0.113.9")
    assert not _home("203.0.113.9", "192.168.50.7")        # nobody is a proxy yet: the header counts for nothing
    assert not _home("10.9.0.5", "192.168.50.7")
    _set_proxies([PROXY])
    assert _home("10.9.0.5", "192.168.50.7")               # the proxy names a home client
    assert not _home("10.9.0.5", "203.0.113.9")            # the proxy names an outside client
    assert not _home("10.9.0.5")                           # no header: the proxy's own address is not home
    assert not _home("203.0.113.9", "192.168.50.7")        # the same header from a peer that is not a proxy
    assert _home("192.168.50.7")
    _set_proxies([])
    assert not _home("10.9.0.5", "192.168.50.7")           # the policy withdrew it
    assert _home("192.168.50.7") and not _home("203.0.113.9")


def test_an_unknown_switch_is_refused_and_nothing_is_stored(stored):
    before, version = _stored(), _version(stored)
    seen = []
    for body in ({"toggles": {"no_such_switch": True}}, {"policy": {"toggles": {"no_such_switch": True}}}):
        response = _admin().post("/setup/api/enterprise/toggles", headers=ORIGIN, json={"code": CODE, **body})
        seen.append((response.status_code, _version(stored) - version))    # the answer, and the versions stored so far
        assert _stored() == before and "no_such_switch" not in _stored()["toggles"]
    assert seen == [(400, 0), (400, 0)]
