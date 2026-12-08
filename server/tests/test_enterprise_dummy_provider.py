"""Invariant 9 proof: adding new first-factor and second-factor providers touches zero core files.

Defines two test-only `AuthenticatorProvider` implementations (`dummy_first` and `dummy_second`),
registers them at runtime through `enterprise.auth.registry`, and proves they work end-to-end across:
- provider discovery (`registry.all_providers()`, `registry.available()`)
- `policy_eval.evaluate()` (1-factor -> NEED -> 2-factor -> COMPLETE at AAL 2, `phishing_resistant=True`)
- `enterprise.auth.signin` (`begin`, `continue_step`)
- Kit API generic factor routes (`/api/auth/factors`, `/api/auth/factor/begin`, `/api/auth/factor/verify`)
- Hub Setup Console generic factor routes (`/auth/factors`, `/auth/factor/begin`, `/auth/factor/verify`)
Plus a static core-file-list guard confirming zero mentions of dummy provider IDs and zero core changes.
Both dummies are helper-verified (`verifier="helper"`): the kit forwards the proof through `enterprise_factor_verify`
and the root helper runs the provider's own `verify`, the only way a factor counts for a local account.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import api, config, pairing, helper as setup_helper, setup_page
from spoolwarden.enterprise import policy, sessions, users
from spoolwarden.enterprise.auth import helper_client, policy_eval, registry, signin
from spoolwarden.enterprise.auth.pending import PendingSignIn
from spoolwarden.enterprise.auth.providers import in_helper_context
from spoolwarden.enterprise.auth.types import (
    AccountRef,
    AuthenticatorProvider,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    EventSpec,
    FactorResult,
    Kind,
    UiDescriptor,
)
from spoolwarden.inventory_client import InventoryClient

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "spoolwarden"
CORE_FILES = (
    "enterprise/auth/__init__.py",
    "enterprise/auth/helper_client.py",
    "enterprise/auth/password_hash.py",
    "enterprise/auth/pending.py",
    "enterprise/auth/policy_eval.py",
    "enterprise/auth/registry.py",
    "enterprise/auth/restrictions.py",
    *tuple(p.relative_to(PKG).as_posix() for p in sorted((PKG / "enterprise" / "auth" / "signin").rglob("*.py"))),
    "enterprise/auth/types.py",
    *(f"helper/{p.name}" for p in sorted((PKG / "helper").glob("*.py"))),
)

DUMMY_FIRST_SECRET = "dummy-first-assertion-ok"
DUMMY_SECOND_SECRET = "dummy-second-assertion-ok"


def _verify_through_helper(
    prov: Any,
    pending: PendingSignIn,
    account: AccountRef | None,
    proof: dict[str, Any],
    client: ClientContext,
) -> FactorResult:
    """The kit side of a helper-verified dummy, as providers/totp.py does it: only the provider's own proof fields go
    to `enterprise_factor_verify`; the helper runs the provider's `verify` as root and answers the account."""
    fields: dict[str, Any] = {
        "pending_ref": pending.ref,
        "provider": prov.id,
        "proof": {k: proof[k] for k in prov.ui.fields if k in proof},
        "client_ip": client.client_ip,
    }
    username = str(proof.get("username") or "").strip()
    if username:
        fields["username"] = username
    if account is not None and account.id:
        fields["user_id"] = account.id
    reply = helper_client.call("enterprise_factor_verify", fields, client=client.client_ip)
    if not reply.get("verified"):
        raise helper_client.HelperRefused(401, "invalid credentials", code="invalid_credentials")
    return FactorResult(
        provider_id=prov.id,
        kind=prov.kind,
        amr=tuple(reply.get("amr") or ()),
        phishing_resistant=bool(reply.get("phishing_resistant", False)),
        credential_id=reply.get("credential_id") or None,
        verified_by="helper",
        auth_time=datetime.now(timezone.utc),
        account_id=reply.get("user_id") or (account.id if account is not None else None),
    )


class DummyFirstFactorProvider:
    """Test-only first-factor possession provider (phishing-resistant, helper-verified)."""

    id = "dummy_first"
    kind = Kind.POSSESSION
    roles = frozenset({"first"})
    phishing_resistant = True
    verifier = "helper"
    credential_type = None
    events = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.login_failed",
        enrol_kind="auth.factor_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset({"bad_dummy_first"}),
    )
    ui = UiDescriptor(
        label_key="ent_auth_provider_password_label",
        prompt_key="ent_auth_provider_password_prompt",
        input_kind="custom",
        surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
        fields=("username", "assertion"),
        # it answers a nonce first: a begin that names only the account is a start, not a proof to verify
        challenge_first=True,
    )

    def applicable(self, account: AccountRef | None, pol: dict[str, Any], client: ClientContext) -> bool:
        return bool(pol.get("toggles", {}).get("local_accounts", True))

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        pol: dict[str, Any],
        client: ClientContext,
    ) -> Challenge:
        return Challenge(
            provider_id=self.id,
            input_kind=self.ui.input_kind,
            data={"nonce": secrets.token_hex(16)},
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=120),
        )

    def verify(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        proof: dict[str, Any],
        pol: dict[str, Any],
        client: ClientContext,
    ) -> FactorResult:
        if not in_helper_context():
            return _verify_through_helper(self, pending, account, proof, client)
        # as root: the helper resolved the account the kit named
        if account is None or not account.active or proof.get("assertion") != DUMMY_FIRST_SECRET:
            raise ValueError("bad_dummy_first")
        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=("hwk",),
            phishing_resistant=True,
            credential_id=None,
            verified_by="helper",
            auth_time=datetime.now(timezone.utc),
            account_id=account.id,
        )

    def enrol_begin(self, account: AccountRef, ctx: dict[str, Any], pol: dict[str, Any]) -> EnrolChallenge:
        return EnrolChallenge(provider_id=self.id, credential_id=None, data={"nonce": "enrol-1"})

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        pol: dict[str, Any],
    ) -> CredentialMeta:
        now = datetime.now(timezone.utc)
        return CredentialMeta(
            id="cr_dummyfirst000001",
            user_id=account.id,
            type="dummy_first",
            state="active",
            name="Dummy First",
            created_at=now,
            changed_at=now,
            last_used_at=None,
            expires_at=None,
        )

    def revoke(self, account: AccountRef, credential_id: str, pol: dict[str, Any]) -> None:
        return None


class DummySecondFactorProvider:
    """Test-only second-factor inherence provider (phishing-resistant, helper-verified)."""

    id = "dummy_second"
    kind = Kind.INHERENCE
    roles = frozenset({"second"})
    phishing_resistant = True
    verifier = "helper"
    credential_type = None
    events = EventSpec(
        login_kind="auth.login",
        fail_kind="auth.mfa_failed",
        enrol_kind="auth.factor_enrolled",
        revoke_kind="auth.factor_revoked",
        fail_reasons=frozenset({"bad_dummy_second"}),
    )
    ui = UiDescriptor(
        label_key="ent_auth_provider_totp_label",
        prompt_key="ent_auth_provider_totp_prompt",
        input_kind="custom",
        surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
        fields=("biometric_token",),
    )

    def applicable(self, account: AccountRef | None, pol: dict[str, Any], client: ClientContext) -> bool:
        if account is None:
            return False
        return account.source == "local"

    def begin(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        pol: dict[str, Any],
        client: ClientContext,
    ) -> Challenge:
        return Challenge(
            provider_id=self.id,
            input_kind=self.ui.input_kind,
            data={"prompt": "touch-dummy-sensor"},
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=120),
        )

    def verify(
        self,
        pending: PendingSignIn,
        account: AccountRef | None,
        proof: dict[str, Any],
        pol: dict[str, Any],
        client: ClientContext,
    ) -> FactorResult:
        if not in_helper_context():
            return _verify_through_helper(self, pending, account, proof, client)
        if account is None or proof.get("biometric_token") != DUMMY_SECOND_SECRET:
            raise ValueError("bad_dummy_second")
        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=("bio",),
            phishing_resistant=True,
            credential_id=None,
            verified_by="helper",
            auth_time=datetime.now(timezone.utc),
            account_id=account.id,
        )

    def enrol_begin(self, account: AccountRef, ctx: dict[str, Any], pol: dict[str, Any]) -> EnrolChallenge:
        return EnrolChallenge(provider_id=self.id, credential_id=None, data={"challenge": "bio-1"})

    def enrol_finish(
        self,
        account: AccountRef,
        ctx: dict[str, Any],
        proof: dict[str, Any],
        pol: dict[str, Any],
    ) -> CredentialMeta:
        now = datetime.now(timezone.utc)
        return CredentialMeta(
            id="cr_dummysecond0001",
            user_id=account.id,
            type="dummy_second",
            state="active",
            name="Dummy Second",
            created_at=now,
            changed_at=now,
            last_used_at=None,
            expires_at=None,
        )

    def revoke(self, account: AccountRef, credential_id: str, pol: dict[str, Any]) -> None:
        return None


@pytest.fixture
def dummy_providers():
    registry.ensure_builtins_loaded()
    p1 = DummyFirstFactorProvider()
    p2 = DummySecondFactorProvider()
    assert isinstance(p1, AuthenticatorProvider)
    assert isinstance(p2, AuthenticatorProvider)
    registry.register(p1)
    registry.register(p2)
    try:
        yield p1, p2
    finally:
        registry.unregister(p1.id)
        registry.unregister(p2.id)


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    pol = policy.load_policy()
    pol["toggles"].update({
        "multiuser_login": True,
        "rbac": True,
        "local_accounts": True,
        "mfa_enabled": True,
    })
    policy.save_policy(pol)
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


def test_core_file_list_guard_has_zero_dummy_provider_references():
    """Invariant 9 guard: core auth modules must exist and contain zero references to test-only providers."""
    for rel in CORE_FILES:
        path = PKG / rel
        assert path.is_file(), f"missing core auth module: {rel}"
        text = path.read_text(encoding="utf-8")
        assert "dummy_first" not in text, f"{rel} must not mention dummy_first"
        assert "dummy_second" not in text, f"{rel} must not mention dummy_second"


def test_dummy_providers_register_and_pass_policy_eval(dummy_providers):
    p1, p2 = dummy_providers
    ids = {p.id for p in registry.all_providers()}
    assert {p1.id, p2.id} <= ids

    acct = AccountRef(
        id="usr_dummy00000000001",
        username="duser",
        display_name="Dummy User",
        email="d@example.test",
        source="local",
        issuer=None,
        subject=None,
        role_id="operator",
        active=True,
        must_change_password=False,
        admin_class=False,
        credential_types=frozenset({"password", "totp"}),
    )
    pol = {"toggles": {"multiuser_login": True, "local_accounts": True, "mfa_enabled": True, "mfa_require_all_local": True}}
    ctx = ClientContext(kind="browser", surface="hub", client_type="hub", client_ip="127.0.0.1")

    avail_first = {p.id for p in registry.available(acct, pol, ctx, role="first")}
    avail_second = {p.id for p in registry.available(acct, pol, ctx, role="second")}
    assert p1.id in avail_first
    assert p2.id in avail_second

    r1 = FactorResult(
        provider_id=p1.id,
        kind=p1.kind,
        amr=("hwk",),
        phishing_resistant=True,
        verified_by="helper",
        auth_time=datetime.now(timezone.utc),
        account_id=acct.id,
    )
    out1 = policy_eval.evaluate(
        acct,
        (r1,),
        pol,
        ctx,
        registry.all_providers(),
        second_factor_required_flag=True,
    )
    assert out1.state == "NEED"
    assert p2.id in out1.needed_providers

    r2 = FactorResult(
        provider_id=p2.id,
        kind=p2.kind,
        amr=("bio",),
        phishing_resistant=True,
        verified_by="helper",
        auth_time=datetime.now(timezone.utc),
        account_id=acct.id,
    )
    out2 = policy_eval.evaluate(
        acct,
        (r1, r2),
        pol,
        ctx,
        registry.all_providers(),
        second_factor_required_flag=True,
    )
    assert out2.state == "COMPLETE"
    assert out2.assurance is not None
    assert out2.assurance.aal == 2
    assert out2.assurance.phishing_resistant is True
    assert set(out2.assurance.amr) >= {"hwk", "bio"}


def test_dummy_providers_work_across_signin_hub_and_kit_api_surfaces(env, dummy_providers, spoolman_url):
    p1, p2 = dummy_providers
    u = users.create_user("dummy_alice", "operator", password="Dummy-Strong-Pass-91!")
    # Enrol a second factor so policy requires 2 factors for this account
    enterprise_seal.enrol_totp(u["id"])

    # 1. Direct signin engine: password -> dummy_second (two distinct kinds, AAL 2)
    ctx = ClientContext(kind="browser", surface="hub", client_type="hub", client_ip="127.0.0.1")
    s1 = signin.begin("password", {"username": "dummy_alice", "password": "Dummy-Strong-Pass-91!"}, ctx)
    assert s1.state == "NEED" and s1.pending_ref
    option_ids = {opt.get("provider_id") or opt.get("id") for opt in s1.options}
    assert p2.id in option_ids

    s_bad = signin.continue_step(s1.pending_ref, p2.id, {"biometric_token": "wrong"}, ctx)
    assert s_bad.state == "REFUSED"

    s2 = signin.continue_step(s1.pending_ref, p2.id, {"biometric_token": DUMMY_SECOND_SECRET}, ctx)
    assert s2.state == "COMPLETE", s2
    assert s2.session_token and s2.session is not None
    assert s2.session["aal"] >= 2

    # 2. Hub SetupPage generic factor routes discover and execute dummy providers with zero surface edits
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    hub = TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )
    origin = {"Origin": "https://workshop-hub:8710"}
    # the factor list belongs to a signed-in caller: anonymous asks are refused, the signed-in one sees the providers
    assert hub.get("/auth/factors").status_code == 401

    r_hub_begin = hub.post("/auth/factor/begin", headers=origin, json={"provider": p1.id, "username": "dummy_alice"})
    assert r_hub_begin.status_code == 200
    hub_pending = r_hub_begin.json()["pending_ref"]
    r_hub_v1 = hub.post(
        "/auth/factor/verify",
        headers=origin,
        json={"pending_ref": hub_pending, "provider": p1.id, "proof": {"username": "dummy_alice", "assertion": DUMMY_FIRST_SECRET}},
    )
    assert r_hub_v1.status_code == 200
    assert r_hub_v1.json().get("state") in ("NEED", "COMPLETE")
    if r_hub_v1.json().get("state") == "NEED":
        r_hub_v2 = hub.post(
            "/auth/factor/verify",
            headers=origin,
            json={"pending_ref": hub_pending, "provider": p2.id, "proof": {"biometric_token": DUMMY_SECOND_SECRET}},
        )
        assert r_hub_v2.status_code == 200
        # a finished sign-in answers with the Hub's sign-in reply (`ok` and the signed-in user, as /auth/login does)
        done = r_hub_v2.json()
        assert done.get("ok") is True and done["user"]["id"] == u["id"] and done["user"]["aal"] >= 2, done
        assert sessions.SESSION_COOKIE in hub.cookies
    assert sessions.SESSION_COOKIE in hub.cookies
    r_hub_list = hub.get("/auth/factors")
    assert r_hub_list.status_code == 200
    hub_ids = {item.get("id") or item.get("provider_id") for item in r_hub_list.json().get("providers", [])}
    assert p1.id in hub_ids

    # 3. Kit API generic factor routes discover and execute dummy providers with zero surface edits
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    kit = TestClient(api.create_app(sm=sm), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    assert kit.get("/api/auth/factors").status_code == 401

    r_api_begin = kit.post("/api/auth/factor/begin", json={"provider": p1.id, "username": "dummy_alice"})
    assert r_api_begin.status_code == 200
    api_pending = r_api_begin.json()["pending_ref"]
    r_api_v1 = kit.post(
        "/api/auth/factor/verify",
        json={"pending_ref": api_pending, "provider": p1.id, "proof": {"username": "dummy_alice", "assertion": DUMMY_FIRST_SECRET}},
    )
    assert r_api_v1.status_code == 200
    if r_api_v1.json().get("state") == "NEED":
        r_api_v2 = kit.post(
            "/api/auth/factor/verify",
            json={"pending_ref": api_pending, "provider": p2.id, "proof": {"biometric_token": DUMMY_SECOND_SECRET}},
        )
        assert r_api_v2.status_code == 200
        assert r_api_v2.json().get("token")
    api_token = (r_api_v2 if r_api_v1.json().get("state") == "NEED" else r_api_v1).json().get("token")
    assert api_token
    r_api_list = kit.get("/api/auth/factors", headers={"Authorization": f"Bearer {api_token}"})
    assert r_api_list.status_code == 200
    api_ids = {item.get("id") or item.get("provider_id") for item in r_api_list.json().get("providers", [])}
    assert p1.id in api_ids
