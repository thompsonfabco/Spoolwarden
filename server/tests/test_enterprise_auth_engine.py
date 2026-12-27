"""Proving tests for auth core types, registry, helper_client, pending, signin engine, and Invariant 3."""
from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import sys
import types as pytypes
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from spoolwarden.enterprise.auth import (
    helper_client,
    password_hash,
    pending as pending_mod,
    policy_eval,
    registry,
    restrictions,
    signin,
)
from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd, flow_begin as signin_fb
from spoolwarden.enterprise.auth.types import (
    AccountRef,
    Assurance,
    AuthenticatorProvider,
    Challenge,
    ClientContext,
    CredentialMeta,
    EnrolChallenge,
    EventSpec,
    FactorError,
    FactorResult,
    Kind,
    Principal,
    UiDescriptor,
)
from spoolwarden.enterprise.store import errors as real_store_errors
from spoolwarden.helper import tx as helper_tx

# Forbidden built-in provider ID literals under Invariant 3 (never allowed in core auth files).
_FORBIDDEN_PROVIDER_IDS = frozenset({"password", "totp", "recovery", "ldap", "saml", "oidc"})


@dataclass(frozen=True)
class _FakeUserRec:
    id: str
    username: str
    display_name: str
    email: str
    source: str
    issuer: str | None
    subject: str | None
    role_id: str
    admin_class: bool
    active: bool
    must_change_password: bool = False


@dataclass(frozen=True)
class _FakePendingRow:
    user_id: str | None
    client_kind: str
    client_type: str
    client_ip: str | None
    network: str
    pkce_challenge: str
    redirect_uri: str
    first_method: str | None
    amr: tuple[str, ...]
    phishing_resistant: bool
    satisfied: tuple[str, ...]
    fails: int
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class _FakeAttemptResult:
    reservation: UUID | None
    recent: int


@dataclass(frozen=True)
class _FakePkceResult:
    status: str
    session_id: str | None = None
    user_id: str | None = None
    auth_method: str | None = None
    amr: tuple[str, ...] = ()
    aal: int | None = None
    phishing_resistant: bool = False
    auth_time: datetime | None = None
    client_type: str = ""


@dataclass(frozen=True)
class _FakeUserRow:
    session_id: str
    user_id: str
    username: str
    source: str
    role_id: str
    role_admin_class: bool
    kind: str
    client_type: str
    auth_method: str
    amr: tuple[str, ...]
    aal: int
    phishing_resistant: bool
    auth_time: datetime
    expires_at: datetime
    abs_expires_at: datetime
    has_second_factor: bool
    sealed: bool
    restrictions: tuple[str, ...]
    policy_version: int = 1


@dataclass(frozen=True)
class _FakeUpsertResult:
    user_id: str
    created: bool
    role_id: str


class _FakeStoreUnavailable(RuntimeError):
    pass


class _FakePermissionDenied(RuntimeError):
    pass


class _FakeTx:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    def event(self, kind: str, subject: dict[str, str], actor: dict[str, str], data: dict[str, Any] | None = None, **_kw: Any) -> None:
        self._events.append({"kind": kind, "subject": subject, "actor": actor, "data": dict(data or {})})


class _InMemoryHarness:
    """In-memory fake PostgreSQL store + repos matching CONTRACT.md §4.1–§4.2."""

    def __init__(self) -> None:
        self.users: dict[str, _FakeUserRec] = {}
        self.creds: dict[str, list[CredentialMeta]] = {}
        self.second_factor_required_map: dict[str, bool] = {}
        self.pending_rows: dict[bytes, _FakePendingRow] = {}
        self.attempts: dict[str, list[UUID]] = {}
        self.markers: dict[str, datetime] = {}
        self.events: list[dict[str, Any]] = []
        self.mint_calls: list[dict[str, Any]] = []
        self.revoked_sessions: list[str] = []
        self.revoked_user_calls: list[tuple[str, str | None]] = []
        self.touched_logins: list[str] = []
        self.dummy_verifies = 0
        self.validated_rows: dict[bytes, _FakeUserRow] = {}
        self.pkce_next_result: _FakePkceResult = _FakePkceResult(status="invalid")
        self.store_down = False
        self.policy: dict[str, Any] = {
            "toggles": {"multiuser_login": True, "local_accounts": True},
            "lock_max": 3,
            "lock_window_s": 600,
            "ip_rate_max": 20,
            "ip_rate_window_s": 300,
            "network": {"admin_allowlist": []},
        }

    def add_user(self, rec: _FakeUserRec, *, cred_types: tuple[str, ...] = ("dummy_first_cred",), sf_required: bool = False) -> None:
        self.users[rec.id] = rec
        now = datetime.now(timezone.utc)
        self.creds[rec.id] = [
            CredentialMeta(
                id=f"cr_{rec.id[-4:]}_{idx}",
                user_id=rec.id,
                type=ctype,
                state="active",
                name=ctype,
                created_at=now,
                changed_at=now,
                last_used_at=None,
                expires_at=None,
            )
            for idx, ctype in enumerate(cred_types)
        ]
        self.second_factor_required_map[rec.id] = sf_required

    @property
    def read(self) -> Any:
        harness = self

        class _Read:
            @contextlib.contextmanager
            def task(self, _name: str):
                if harness.store_down:
                    raise _FakeStoreUnavailable("db down")
                yield _FakeTx(harness.events)

            @contextlib.contextmanager
            def user(self, token_hash: bytes):
                if harness.store_down:
                    raise _FakeStoreUnavailable("db down")
                yield _FakeTx(harness.events), harness.validated_rows.get(token_hash)

        return _Read()

    @property
    def write(self) -> Any:
        harness = self

        class _Write:
            @contextlib.contextmanager
            def task(self, _name: str):
                if harness.store_down:
                    raise _FakeStoreUnavailable("db down")
                yield _FakeTx(harness.events)

        return _Write()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        harness = self
        monkeypatch.setattr(signin_fd, "_store", lambda: harness)
        monkeypatch.setattr(signin_fd, "_store_unavailable_exc", lambda: _FakeStoreUnavailable)
        monkeypatch.setattr(signin_fd, "_permission_denied_exc", lambda: _FakePermissionDenied)
        monkeypatch.setattr(signin_fd, "_load_policy", lambda: harness.policy)
        monkeypatch.setattr(signin_fd, "_effective_permissions", lambda role_id: {"enterprise.users": 2} if role_id == "administrator" else {"spools.inventory": 2})
        # counted, not silenced: a test can see the engine pay the equal-time verify where an account is unknown
        monkeypatch.setattr(password_hash, "dummy_verify", lambda _s="": setattr(harness, "dummy_verifies",
                                                                                   harness.dummy_verifies + 1))

        from spoolwarden.enterprise import sessions as ent_sessions

        ent_sessions.clear_rate_limits()

        def _fake_mint_session(**kwargs: Any) -> tuple[str, dict[str, Any]]:
            harness.mint_calls.append(kwargs)
            raw_tok = f"tok_{len(harness.mint_calls)}"
            acct: AccountRef = kwargs["account"]
            sess = {
                "id": f"ses_{len(harness.mint_calls):016x}",
                "user_id": acct.id,
                "username": acct.username,
                "source": acct.source,
                "role": acct.role_id,
                "role_admin_class": acct.admin_class,
                "kind": kwargs["kind"],
                "client_type": kwargs["client_type"],
                "auth_method": kwargs["auth_method"],
                "amr": list(kwargs["amr"]),
                "aal": int(kwargs["aal"]),
                "phishing_resistant": bool(kwargs["phishing_resistant"]),
                "auth_time": kwargs["auth_time"].timestamp(),
                "restrictions": [],
                "must_change_password": False,
                "mfa_enroll_required": False,
                "mfa_enrolled": bool(kwargs["aal"] >= 2),
                "mfa_satisfied": bool(kwargs["aal"] >= 2),
                "sealed": bool(kwargs["seal"]),
                "expires_at": (datetime.now(timezone.utc) + timedelta(hours=8)).timestamp(),
                "abs_expires_at": (datetime.now(timezone.utc) + timedelta(hours=24)).timestamp(),
                "policy_version": 1,
            }
            return raw_tok, sess

        monkeypatch.setattr(ent_sessions, "_mint_session", _fake_mint_session, raising=False)

        # Build fake store.repos modules in sys.modules
        store_pkg = pytypes.ModuleType("spoolwarden.enterprise.store")
        repos_pkg = pytypes.ModuleType("spoolwarden.enterprise.store.repos")
        errors_mod = pytypes.ModuleType("spoolwarden.enterprise.store.errors")
        errors_mod.StoreUnavailable = _FakeStoreUnavailable  # type: ignore[attr-defined]
        errors_mod.PermissionDenied = _FakePermissionDenied  # type: ignore[attr-defined]
        # the real cap-refusal type and translation: pending.create maps a database cap refusal through them
        errors_mod.ConstraintViolation = real_store_errors.ConstraintViolation  # type: ignore[attr-defined]
        errors_mod.translate_db_error = real_store_errors.translate_db_error  # type: ignore[attr-defined]
        # the real lost-transaction type and busy reading: a sign-in step catches the one and answers with the other
        errors_mod.TransactionConflict = real_store_errors.TransactionConflict  # type: ignore[attr-defined]
        errors_mod.busy_reason = real_store_errors.busy_reason  # type: ignore[attr-defined]
        errors_mod.rights_refused = real_store_errors.rights_refused  # type: ignore[attr-defined]

        users_repo = pytypes.ModuleType("spoolwarden.enterprise.store.repos.users")
        users_repo.get_by_id = lambda _tx, uid: harness.users.get(uid)  # type: ignore[attr-defined]
        users_repo.get_by_username = lambda _tx, uname: next(  # type: ignore[attr-defined]
            (u for u in harness.users.values() if u.username.lower() == uname.lower()), None
        )
        users_repo.touch_login = lambda _tx, uid: harness.touched_logins.append(uid)  # type: ignore[attr-defined]

        def _upsert_fed(_tx: Any, *, source: str, issuer: str, subject: str, username: str, display_name: str, email: str, groups: Any) -> _FakeUpsertResult:
            existing = next(
                (u for u in harness.users.values() if u.source == source and u.issuer == issuer and u.subject == subject),
                None,
            )
            if existing is not None:
                return _FakeUpsertResult(user_id=existing.id, created=False, role_id=existing.role_id)
            uid = f"usr_fed{len(harness.users):012x}"
            is_admin = "admins" in (groups or ())
            rec = _FakeUserRec(
                id=uid,
                username=username,
                display_name=display_name,
                email=email,
                source=source,
                issuer=issuer,
                subject=subject,
                role_id="administrator" if is_admin else "operator",
                admin_class=is_admin,
                active=True,
            )
            harness.add_user(rec, cred_types=())
            return _FakeUpsertResult(user_id=uid, created=True, role_id=rec.role_id)

        users_repo.upsert_federated = _upsert_fed  # type: ignore[attr-defined]

        creds_repo = pytypes.ModuleType("spoolwarden.enterprise.store.repos.credentials")
        creds_repo.list_meta = lambda _tx, uid, *, cred_type=None, state="active": [  # type: ignore[attr-defined]
            c for c in harness.creds.get(uid, []) if (cred_type is None or c.type == cred_type) and (state is None or c.state == state)
        ]
        creds_repo.second_factor_required = lambda _tx, uid: bool(harness.second_factor_required_map.get(uid, False))  # type: ignore[attr-defined]

        signin_repo = pytypes.ModuleType("spoolwarden.enterprise.store.repos.signin")

        def _pending_put(_tx: Any, **kw: Any) -> None:
            now = datetime.now(timezone.utc)
            harness.pending_rows[kw["ref_hash"]] = _FakePendingRow(
                user_id=kw["user_id"],
                client_kind=kw["client_kind"],
                client_type=kw["client_type"],
                client_ip=kw["client_ip"],
                network=kw["network"],
                pkce_challenge=kw["pkce_challenge"],
                redirect_uri=kw["redirect_uri"],
                first_method=kw["first_method"],
                amr=tuple(kw["amr"]),
                phishing_resistant=bool(kw["phishing_resistant"]),
                satisfied=tuple(kw["satisfied"]),
                fails=0,
                created_at=now,
                expires_at=now + timedelta(seconds=int(kw.get("ttl_s", 300))),
            )

        def _pending_add_satisfied(_tx: Any, ref_hash: bytes, *, user_id: str | None, provider_id: str, first_method: str | None, amr: tuple[str, ...], phishing_resistant: bool) -> bool:
            row = harness.pending_rows.get(ref_hash)
            if row is None:
                return False
            harness.pending_rows[ref_hash] = _FakePendingRow(
                user_id=user_id or row.user_id,
                client_kind=row.client_kind,
                client_type=row.client_type,
                client_ip=row.client_ip,
                network=row.network,
                pkce_challenge=row.pkce_challenge,
                redirect_uri=row.redirect_uri,
                first_method=row.first_method or first_method,
                amr=tuple(dict.fromkeys([*row.amr, *amr])),
                phishing_resistant=bool(row.phishing_resistant or phishing_resistant),
                satisfied=tuple(dict.fromkeys([*row.satisfied, provider_id])),
                fails=row.fails,
                created_at=row.created_at,
                expires_at=row.expires_at,
            )
            return True

        def _pending_fail(_tx: Any, ref_hash: bytes) -> int | None:
            row = harness.pending_rows.get(ref_hash)
            if row is None:
                return None
            new_fails = row.fails + 1
            harness.pending_rows[ref_hash] = _FakePendingRow(
                user_id=row.user_id,
                client_kind=row.client_kind,
                client_type=row.client_type,
                client_ip=row.client_ip,
                network=row.network,
                pkce_challenge=row.pkce_challenge,
                redirect_uri=row.redirect_uri,
                first_method=row.first_method,
                amr=row.amr,
                phishing_resistant=row.phishing_resistant,
                satisfied=row.satisfied,
                fails=new_fails,
                created_at=row.created_at,
                expires_at=row.expires_at,
            )
            return new_fails

        def _lookup_account(_tx: Any, *, user_id: str | None = None, username: str | None = None) -> dict[str, Any] | None:
            """`repos.signin.lookup_account` as production answers it (api.signin_account_lookup): exactly one key,
            and these eight fields only, so the engine meets the account the way production does."""
            if (user_id is None) == (username is None) or (user_id or username) == "":
                return None
            rec = harness.users.get(user_id) if user_id is not None else next(
                (u for u in harness.users.values() if u.username.lower() == str(username).lower()), None)
            if rec is None:
                return None
            return {
                "id": rec.id,
                "username": rec.username,
                "source": rec.source,
                "active": bool(rec.active),
                "role_id": rec.role_id,
                "admin_class": bool(rec.admin_class),
                "credential_types": frozenset(c.type for c in harness.creds.get(rec.id, []) if c.state == "active"),
                "second_factor_required": bool(harness.second_factor_required_map.get(rec.id, False)),
            }

        signin_repo.lookup_account = _lookup_account  # type: ignore[attr-defined]
        signin_repo.pending_put = _pending_put  # type: ignore[attr-defined]
        signin_repo.pending_get = lambda _tx, rh: harness.pending_rows.get(rh)  # type: ignore[attr-defined]
        signin_repo.pending_add_satisfied = _pending_add_satisfied  # type: ignore[attr-defined]
        signin_repo.pending_fail = _pending_fail  # type: ignore[attr-defined]
        signin_repo.pending_take = lambda _tx, rh: harness.pending_rows.pop(rh, None)  # type: ignore[attr-defined]

        lockout_repo = pytypes.ModuleType("spoolwarden.enterprise.store.repos.lockout")

        def _attempt_reserve(_tx: Any, key: str, _window_s: int, max_attempts: int) -> _FakeAttemptResult:
            lst = harness.attempts.setdefault(key, [])
            if len(lst) >= max_attempts:
                return _FakeAttemptResult(reservation=None, recent=len(lst))
            rid = uuid4()
            lst.append(rid)
            return _FakeAttemptResult(reservation=rid, recent=len(lst))

        def _attempt_refund(_tx: Any, rid: UUID, *, clear_key: bool = False) -> None:
            for k, lst in list(harness.attempts.items()):
                if rid in lst:
                    if clear_key:
                        harness.attempts[k] = []
                    else:
                        lst.remove(rid)
                    return

        def _marker_delete_prefix(_tx: Any, prefix: str) -> int:
            dead = [k for k in harness.markers if k.startswith(prefix)]
            for k in dead:
                del harness.markers[k]
            return len(dead)

        lockout_repo.attempt_reserve = _attempt_reserve  # type: ignore[attr-defined]
        lockout_repo.attempt_refund = _attempt_refund  # type: ignore[attr-defined]
        lockout_repo.marker_set = lambda _tx, k, until: harness.markers.__setitem__(k, until)  # type: ignore[attr-defined]
        lockout_repo.marker_live = lambda _tx, k: harness.markers.get(k)  # type: ignore[attr-defined]
        lockout_repo.db_now = lambda _tx: datetime.now(timezone.utc)  # type: ignore[attr-defined]
        lockout_repo.marker_delete_prefix = _marker_delete_prefix  # type: ignore[attr-defined]
        lockout_repo.signin_admin_delay_clear = (  # type: ignore[attr-defined]
            lambda _tx, uid, address: _marker_delete_prefix(_tx, f"adm_delay:{uid}:{address}|"))

        sessions_repo = pytypes.ModuleType("spoolwarden.enterprise.store.repos.sessions")
        sessions_repo.revoke = lambda _tx, sid: (harness.revoked_sessions.append(sid) or True)  # type: ignore[attr-defined]
        sessions_repo.revoke_user = lambda _tx, uid, *, except_session_id=None: (harness.revoked_user_calls.append((uid, except_session_id)) or 1)  # type: ignore[attr-defined]
        sessions_repo.pkce_exchange_federated = lambda _tx, **_kw: harness.pkce_next_result  # type: ignore[attr-defined]

        repos_pkg.users = users_repo  # type: ignore[attr-defined]
        repos_pkg.credentials = creds_repo  # type: ignore[attr-defined]
        repos_pkg.signin = signin_repo  # type: ignore[attr-defined]
        repos_pkg.lockout = lockout_repo  # type: ignore[attr-defined]
        repos_pkg.sessions = sessions_repo  # type: ignore[attr-defined]
        store_pkg.repos = repos_pkg  # type: ignore[attr-defined]
        store_pkg.errors = errors_mod  # type: ignore[attr-defined]

        for name, mod in (
            ("spoolwarden.enterprise.store", store_pkg),
            ("spoolwarden.enterprise.store.errors", errors_mod),
            ("spoolwarden.enterprise.store.repos", repos_pkg),
            ("spoolwarden.enterprise.store.repos.users", users_repo),
            ("spoolwarden.enterprise.store.repos.credentials", creds_repo),
            ("spoolwarden.enterprise.store.repos.signin", signin_repo),
            ("spoolwarden.enterprise.store.repos.lockout", lockout_repo),
            ("spoolwarden.enterprise.store.repos.sessions", sessions_repo),
        ):
            monkeypatch.setitem(sys.modules, name, mod)


class _DummyProvider:
    """Test-only pluggable provider exercising the core engine with zero core edits."""

    def __init__(
        self,
        pid: str,
        *,
        kind: Kind,
        roles: frozenset[str],
        credential_type: str | None,
        verifier: str = "helper",
        expected_secret: str = "ok",
        phishing_resistant: bool = False,
        input_kind: str = "code",
        fields: tuple[str, ...] = ("secret",),
        amr: tuple[str, ...] = ("dum",),
    ) -> None:
        self.id = pid
        self.kind = kind
        self.roles = roles
        self.phishing_resistant = phishing_resistant
        self.verifier = verifier
        self.credential_type = credential_type
        self.expected_secret = expected_secret
        self.amr = amr
        self.events = EventSpec()
        self.ui = UiDescriptor(
            label_key=f"label_{pid}",
            prompt_key=f"prompt_{pid}",
            input_kind=input_kind,
            surfaces=frozenset({"hub", "api", "web_intake", "web_relay", "client_browser"}),
            fields=fields,
        )
        self.revoked_ids: list[str] = []

    def applicable(self, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> bool:
        return True

    def begin(self, pending: Any, account: AccountRef | None, policy: dict[str, Any], client: ClientContext) -> Challenge:
        return Challenge(provider_id=self.id, input_kind=self.ui.input_kind, data={"nonce": "n1"})

    def verify(self, pending: Any, account: AccountRef | None, proof: dict[str, Any], policy: dict[str, Any], client: ClientContext) -> FactorResult:
        if proof.get("secret") != self.expected_secret:
            raise FactorError("bad secret", code="invalid_credentials", reason="bad_secret", http_status=401)
        if self.kind == Kind.FEDERATED:
            return FactorResult(
                provider_id=self.id,
                kind=Kind.FEDERATED,
                amr=("fed",),
                phishing_resistant=False,
                verified_by="kit",
                external_issuer="https://idp.example.test",
                external_subject=str(proof.get("subject") or "fed-sub-1"),
                groups=tuple(proof.get("groups") or ()),
            )
        return FactorResult(
            provider_id=self.id,
            kind=self.kind,
            amr=self.amr,
            phishing_resistant=self.phishing_resistant,
            verified_by=self.verifier,  # type: ignore[arg-type]
            account_id=account.id if account is not None else None,
        )

    def enrol_begin(self, account: AccountRef, ctx: dict[str, Any], policy: dict[str, Any]) -> EnrolChallenge:
        return EnrolChallenge(provider_id=self.id, credential_id="cr_pending_1", data={"challenge": "enrol-1"})

    def enrol_finish(self, account: AccountRef, ctx: dict[str, Any], proof: dict[str, Any], policy: dict[str, Any]) -> CredentialMeta:
        now = datetime.now(timezone.utc)
        return CredentialMeta(
            id="cr_enrolled_1",
            user_id=account.id,
            type=self.credential_type or self.id,
            state="active",
            name="Dummy key",
            created_at=now,
            changed_at=now,
            last_used_at=None,
            expires_at=None,
        )

    def revoke(self, account: AccountRef, credential_id: str, policy: dict[str, Any]) -> None:
        self.revoked_ids.append(credential_id)


@pytest.fixture()
def isolated_registry():
    registry.reset_for_tests(mark_loaded=True)
    yield registry
    registry.reset_for_tests(mark_loaded=False)
    helper_client.set_transport(None)


def _client(kind: str = "browser", surface: str = "hub", ip: str = "192.0.2.50") -> ClientContext:
    return ClientContext(
        kind=kind,  # type: ignore[arg-type]
        surface=surface,  # type: ignore[arg-type]
        client_type="browser" if kind == "browser" else "android",
        client_ip=ip,
        user_agent="pytest-agent",
    )


def test_invariant_3_zero_provider_ids_in_core_auth_files():
    """AST guard: zero built-in provider ID string literals anywhere in enterprise/auth/*.py."""
    auth_dir = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "auth"
    py_files = sorted(auth_dir.glob("*.py")) + sorted((auth_dir / "signin").glob("*.py"))
    assert len(py_files) == 14
    hits: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in _FORBIDDEN_PROVIDER_IDS:
                    hits.append(f"{path.name}:{node.lineno}: {node.value!r}")
    assert hits == [], f"Invariant 3 violated — provider ID literals in core: {hits}"


def test_principal_constructors():
    now = datetime.now(timezone.utc)
    row = _FakeUserRow(
        session_id="ses_0123456789abcdef",
        user_id="usr_0123456789abcdef",
        username="alice",
        source="local",
        role_id="administrator",
        role_admin_class=True,
        kind="browser",
        client_type="browser",
        auth_method="local",
        amr=("pwd", "otp"),
        aal=2,
        phishing_resistant=False,
        auth_time=now,
        expires_at=now + timedelta(hours=8),
        abs_expires_at=now + timedelta(hours=24),
        has_second_factor=True,
        sealed=True,
        restrictions=(),
    )
    p_user = Principal.from_session(row, {"enterprise.users": 2})
    assert p_user.type == "user"
    assert p_user.session_id == "ses_0123456789abcdef"
    assert p_user.assurance.aal == 2
    assert p_user.sealed is True

    p_sa = Principal.from_service_account("sa_1", "administrator", {"enterprise.users": 2})
    assert p_sa.type == "service"
    assert p_sa.admin_class is True
    assert p_sa.assurance.amr == ("token",)

    p_dev = Principal.from_device("web_role", "device-web", {"spools.inventory": 2})
    assert p_dev.type == "device"
    assert p_dev.admin_class is False

    p_code = Principal.from_setup_code(True, {"system.settings": 2})
    assert p_code.type == "setup_code"
    assert p_code.admin_class is True
    assert p_code.assurance.amr == ("setup_code",)


def test_registry_lifecycle(isolated_registry):
    p1 = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred")
    assert isinstance(p1, AuthenticatorProvider)
    isolated_registry.register(p1)
    assert isolated_registry.get("dummy_first") is p1
    assert isolated_registry.all_providers() == (p1,)
    assert isolated_registry.available(None, {}, _client(), role="first") == (p1,)
    assert isolated_registry.available(None, {}, _client(), role="second") == ()
    isolated_registry.unregister("dummy_first")
    with pytest.raises(KeyError):
        isolated_registry.get("dummy_first")


def test_a_second_provider_under_a_registered_id_is_refused_and_the_first_stays(isolated_registry):
    first, second = (_DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}),
                                    credential_type="dummy_first_cred") for _ in range(2))
    isolated_registry.register(first)
    isolated_registry.register(first)          # the same provider again changes nothing
    with pytest.raises(ValueError, match="dummy_first"):
        isolated_registry.register(second)
    assert isolated_registry.all_providers() == (first,) and isolated_registry.get("dummy_first") is first
    isolated_registry.unregister("dummy_first")
    isolated_registry.register(second)         # the id is free again
    assert isolated_registry.get("dummy_first") is second


def test_helper_client_transport_events_and_refusal_mapping(monkeypatch: pytest.MonkeyPatch):
    captured_reqs: list[dict[str, Any]] = []
    forwarded_events: list[dict[str, Any]] = []

    from spoolwarden import helper as setup_helper

    def _fake_store_reply_events(reply: dict[str, Any]) -> int:
        evs = reply.pop("events", [])
        forwarded_events.extend(evs)
        return len(evs)

    monkeypatch.setattr(helper_tx, "store_reply_events", _fake_store_reply_events)

    def _transport(req: dict[str, Any]) -> dict[str, Any]:
        captured_reqs.append(req)
        if req["op"] == "ok_with_events":
            return {"ok": True, "val": 42, "events": [{"kind": "cert.changed"}]}
        if req["op"] == "refused_429":
            return {"ok": False, "status": 429, "error": "slow down", "code": "rate_limited", "wait_s": 17}
        if req["op"] == "refused_503":
            return {"ok": False, "status": 503, "error": "db down", "code": "ent_db_unavailable"}
        raise OSError("socket gone")

    helper_client.set_transport(_transport)
    try:
        res = helper_client.call("ok_with_events", {"x": 1}, client="192.0.2.1", enterprise_session="ses_tok")
        assert res["val"] == 42
        assert captured_reqs[0]["op"] == "ok_with_events"
        assert captured_reqs[0]["client"] == "192.0.2.1"
        assert captured_reqs[0]["enterprise_session"] == "ses_tok"
        assert forwarded_events == [{"kind": "cert.changed"}]

        with pytest.raises(helper_client.HelperRefused) as exc_429:
            helper_client.call("refused_429")
        out_429 = helper_client.map_refusal_to_outcome(exc_429.value)
        assert (out_429.state, out_429.http_status, out_429.error_code, out_429.retry_after_s) == (
            "REFUSED", 429, "rate_limited", 17
        )

        with pytest.raises(helper_client.HelperRefused) as exc_503:
            helper_client.call("refused_503")
        out_503 = helper_client.map_refusal_to_outcome(exc_503.value)
        assert (out_503.http_status, out_503.error_code) == (503, "ent_db_unavailable")

        with pytest.raises(helper_client.HelperRefused) as exc_sock:
            helper_client.call("socket_err")
        assert (exc_sock.value.status, exc_sock.value.code) == (503, "helper_unavailable")
    finally:
        helper_client.set_transport(None)


def test_signin_two_factor_browser_seals_and_client_does_not(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    h = _InMemoryHarness()
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000001",
            username="alice",
            display_name="Alice",
            email="alice@example.test",
            source="local",
            issuer=None,
            subject=None,
            role_id="operator",
            admin_class=False,
            active=True,
        ),
        cred_types=("dummy_first_cred", "dummy_second_cred"),
    )
    h.install(monkeypatch)

    p1 = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred", expected_secret="pw1", amr=("pwd",))
    p2 = _DummyProvider("dummy_second", kind=Kind.POSSESSION, roles=frozenset({"second"}), credential_type="dummy_second_cred", expected_secret="123456", amr=("otp",))
    isolated_registry.register(p1)
    isolated_registry.register(p2)

    # Browser 2FA flow -> sealed=True, aal=2
    step1 = signin.begin("dummy_first", {"username": "alice", "secret": "pw1"}, _client("browser", "hub"))
    assert step1.state == "NEED"
    assert step1.pending_ref.startswith(pending_mod.PENDING_PREFIX)
    assert len(step1.options) == 1
    assert step1.options[0]["provider_id"] == "dummy_second"

    step2 = signin.continue_step(step1.pending_ref, "dummy_second", {"secret": "123456"}, _client("browser", "hub"))
    assert step2.state == "COMPLETE"
    assert step2.session_token == "tok_1"
    assert step2.session is not None
    assert step2.session["aal"] == 2
    assert step2.session["sealed"] is True
    assert h.mint_calls[-1]["seal"] is True
    assert h.mint_calls[-1]["auth_method"] == "local"

    # Replaying the consumed pending_ref must fail.
    replay = signin.continue_step(step1.pending_ref, "dummy_second", {"secret": "123456"}, _client("browser", "hub"))
    assert replay.state == "REFUSED"
    assert replay.error_code == "invalid_pending_ref"

    # Client 2FA flow -> aal=2, seal=False (browser-only seals!)
    c1 = signin.begin("dummy_first", {"username": "alice", "secret": "pw1"}, _client("client", "api"))
    assert c1.state == "NEED"
    c2 = signin.continue_step(c1.pending_ref, "dummy_second", {"secret": "123456"}, _client("client", "api"))
    assert c2.state == "COMPLETE"
    assert h.mint_calls[-1]["seal"] is False
    assert c2.session["sealed"] is False


def test_signin_challenge_then_continue_and_lockout_controls(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    h = _InMemoryHarness()
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000002",
            username="bob",
            display_name="Bob",
            email="bob@example.test",
            source="local",
            issuer=None,
            subject=None,
            role_id="operator",
            admin_class=False,
            active=True,
        ),
        cred_types=("dummy_first_cred",),
    )
    h.install(monkeypatch)
    p1 = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred", expected_secret="good")
    isolated_registry.register(p1)

    # Init-only returns CHALLENGE with pending_ref
    ch = signin.begin("dummy_first", {"init_only": True}, _client())
    assert ch.state == "CHALLENGE"
    assert ch.challenge is not None
    assert ch.challenge.data == {"nonce": "n1"}

    # Non-admin lockout after lock_max=3 wrong attempts
    for _ in range(3):
        bad = signin.begin("dummy_first", {"username": "bob", "secret": "wrong"}, _client())
        assert bad.state == "REFUSED"
        assert bad.http_status == 401
        assert bad.error_code == "invalid_credentials"

    # 4th attempt (even with right secret) is locked out with enumeration-safe 401
    locked = signin.begin("dummy_first", {"username": "bob", "secret": "good"}, _client())
    assert locked.state == "REFUSED"
    assert locked.http_status == 401
    assert any(ev["data"].get("reason") == "locked" for ev in h.events)


def test_admin_delay_never_hard_locks_and_admins_local_only(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    h = _InMemoryHarness()
    h.policy["admins_local_only"] = True
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000003",
            username="rootadmin",
            display_name="Admin",
            email="admin@example.test",
            source="local",
            issuer=None,
            subject=None,
            role_id="administrator",
            admin_class=True,
            active=True,
        ),
        cred_types=("dummy_first_cred",),
    )
    h.install(monkeypatch)

    p1 = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred", expected_secret="good")
    pfed = _DummyProvider("dummy_fed", kind=Kind.FEDERATED, roles=frozenset({"first"}), credential_type=None, verifier="kit", expected_secret="fed_ok")
    isolated_registry.register(p1)
    isolated_registry.register(pfed)

    # Exceed lock_max=3 for admin: delay marker is set rather than permanent hard lock
    for _ in range(4):
        bad = signin.begin("dummy_first", {"username": "rootadmin", "secret": "bad"}, _client())
        assert bad.state == "REFUSED"
    assert any(k.startswith("adm_delay:usr_0000000000000003:") for k in h.markers)

    # Clearing expired delay allows admin to succeed
    h.markers.clear()
    ok = signin.begin("dummy_first", {"username": "rootadmin", "secret": "good"}, _client())
    assert ok.state == "COMPLETE"

    # Federated admin sign-in refused under admins_local_only
    fed_out = signin.begin(
        "dummy_fed",
        {"username": "extadmin", "secret": "fed_ok", "subject": "sub-admin", "groups": ["admins"]},
        _client(),
    )
    assert fed_out.state == "REFUSED"
    assert fed_out.http_status == 403
    assert fed_out.error_code == "admins_local_only"


def test_store_unavailable_maps_to_503_never_401(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    h = _InMemoryHarness()
    h.store_down = True
    h.install(monkeypatch)
    p1 = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred")
    isolated_registry.register(p1)

    out = signin.begin("dummy_first", {"username": "alice", "secret": "ok"}, _client())
    assert out.state == "REFUSED"
    assert out.http_status == 503
    assert out.error_code == "ent_db_unavailable"


def test_pkce_exchange_helper_required_and_real_first_factor(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    h = _InMemoryHarness()
    h.install(monkeypatch)
    h.pkce_next_result = _FakePkceResult(status="helper_required")

    raw_helper_tok = "helper_pkce_session_token"
    tok_hash = hashlib.sha256(raw_helper_tok.encode("utf-8")).digest()
    now = datetime.now(timezone.utc)
    h.validated_rows[tok_hash] = _FakeUserRow(
        session_id="ses_pkce0000000001",
        user_id="usr_0000000000000001",
        username="alice",
        source="local",
        role_id="operator",
        role_admin_class=False,
        kind="client",
        client_type="android",
        auth_method="local",
        amr=("pwd", "otp"),
        aal=2,
        phishing_resistant=False,
        auth_time=now,
        expires_at=now + timedelta(days=30),
        abs_expires_at=now + timedelta(days=90),
        has_second_factor=True,
        sealed=False,
        restrictions=(),
    )

    helper_calls: list[dict[str, Any]] = []
    helper_client.set_transport(
        lambda req: (helper_calls.append(req) or {"ok": True, "token": raw_helper_tok, "session_id": "ses_pkce0000000001"})
    )
    try:
        out = signin.exchange_pkce("raw-pkce-code", "a" * 43, "spoolwarden://auth/callback", _client("client", "pkce"))
    finally:
        helper_client.set_transport(None)

    assert out.state == "COMPLETE"
    assert out.session_token == raw_helper_tok
    assert out.session is not None
    assert out.session["auth_method"] == "local"  # real first-factor method, never "pkce"
    assert helper_calls[0]["op"] == "enterprise_pkce_exchange"


def test_enrol_revoke_and_step_up_flows(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    h = _InMemoryHarness()
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000009",
            username="carol",
            display_name="Carol",
            email="carol@example.test",
            source="local",
            issuer=None,
            subject=None,
            role_id="administrator",
            admin_class=True,
            active=True,
        ),
        cred_types=("dummy_first_cred", "dummy_second_cred"),
        sf_required=True,
    )
    h.install(monkeypatch)

    p2 = _DummyProvider(
        "dummy_second",
        kind=Kind.POSSESSION,
        roles=frozenset({"second"}),
        credential_type="dummy_second_cred",
        verifier="helper",
        expected_secret="654321",
        amr=("otp",),
    )
    isolated_registry.register(p2)
    # step-up raises assurance only through the root helper: a kit-verified factor is refused
    p_kit = _DummyProvider(
        "dummy_kit_second",
        kind=Kind.POSSESSION,
        roles=frozenset({"second"}),
        credential_type="dummy_second_cred",
        verifier="kit",
        expected_secret="654321",
        amr=("otp",),
    )
    isolated_registry.register(p_kit)
    step_up_reqs: list[dict[str, Any]] = []

    def _helper(req: dict[str, Any]) -> dict[str, Any]:
        step_up_reqs.append(req)
        if req["op"] != "enterprise_factor_step_up":
            return {"ok": False, "status": 400, "error": "unexpected op"}
        if (req.get("proof") or {}).get("secret") != "654321":
            return {"ok": False, "status": 401, "error": "invalid", "code": "invalid_credentials"}
        return {"ok": True, "session_id": "ses_carol000000001", "aal": 2, "amr": ["pwd", "otp"],
                "phishing_resistant": False, "auth_time": datetime.now(timezone.utc).timestamp(), "sealed": True}

    helper_client.set_transport(_helper)

    now = datetime.now(timezone.utc)
    principal = Principal(
        type="user",
        id="usr_0000000000000009",
        username="carol",
        role_id="administrator",
        admin_class=True,
        assurance=Assurance(amr=("pwd",), aal=1, phishing_resistant=False, auth_time=now - timedelta(minutes=30)),
        session_id="ses_carol000000001",
        source="local",
        auth_method="local",
        permissions={"enterprise.users": 2},
    )

    # Enrol begin & finish
    ch = signin.enrol_begin(principal, "dummy_second", {}, _client())
    assert ch.provider_id == "dummy_second"
    meta = signin.enrol_finish(principal, "dummy_second", {"code": "654321"}, _client())
    assert meta.id == "cr_enrolled_1"
    # a helper-verified credential is written by the root helper, which ends the other sessions in that same
    # transaction; the kit ends them itself only for a factor it verifies
    assert h.revoked_user_calls == []
    signin.enrol_finish(principal, "dummy_kit_second", {"code": "654321"}, _client())
    assert ("usr_0000000000000009", "ses_carol000000001") in h.revoked_user_calls

    # Non-local principal refused local second-factor enrolment
    fed_principal = Principal(
        type="user",
        id="usr_fed1",
        username="ext",
        role_id="operator",
        admin_class=False,
        assurance=Assurance(amr=("fed",), aal=1, phishing_resistant=False, auth_time=now),
        session_id="ses_fed1",
        source="external",
    )
    with pytest.raises(FactorError) as exc_nonlocal:
        signin.enrol_begin(fed_principal, "dummy_second", {}, _client())
    assert exc_nonlocal.value.http_status == 403

    # Removing last required second factor by self returns 409 last_factor_required
    second_cred_id = next(c.id for c in h.creds["usr_0000000000000009"] if c.type == "dummy_second_cred")
    with pytest.raises(FactorError) as exc_last:
        signin.revoke_credential(principal, "usr_0000000000000009", second_cred_id, {}, _client())
    assert (exc_last.value.http_status, exc_last.value.code) == (409, "last_factor_required")

    # Step-up requirement triggers when admin_min_aal=2 and principal is aal=1
    req = signin.step_up_requirement("enterprise.users", 2, principal, {"admin_min_aal": 2, "admin_step_up_max_age_s": 900})
    assert req is not None
    assert req["error"] == "step_up_required"
    assert req["required_aal"] == 2
    assert req["options"][0]["provider_id"] == "dummy_second"

    # A kit-verified factor cannot step up: refused before any helper call or attempt reservation
    kit_su = signin.step_up_verify(principal, "dummy_kit_second", {"secret": "654321"}, _client())
    assert (kit_su.state, kit_su.error_code, kit_su.http_status) == ("REFUSED", "factor_not_applicable", 400)
    assert kit_su.principal is None
    with pytest.raises(FactorError) as exc_kit_begin:
        signin.step_up_begin(principal, "dummy_kit_second", _client())
    assert exc_kit_begin.value.code == "factor_not_applicable"
    assert step_up_reqs == []

    # Step-up verify through the helper raises AAL to 2 and refreshes auth_time
    su = signin.step_up_verify(
        principal, "dummy_second", {"secret": "654321", "jwks_override": {"keys": []}, "_in_helper": True}, _client()
    )
    assert su.state == "COMPLETE"
    assert su.principal is not None
    assert su.principal.assurance.aal == 2
    assert [r["op"] for r in step_up_reqs] == ["enterprise_factor_step_up"]
    # The helper receives only the fields the provider declares
    assert step_up_reqs[0]["proof"] == {"secret": "654321"}
    assert signin.step_up_requirement("enterprise.users", 2, su.principal, {"admin_min_aal": 2, "admin_step_up_max_age_s": 900}) is None


def test_begin_identify_picks_the_knowledge_provider_from_the_account(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    """/api/auth/login names no provider; the engine picks one from the registry by the account: a
    helper-verified knowledge provider for a local account, a kit-verified one for a directory account or an unknown
    name, and the unknown-name choice when nothing applies to the account (no known name told apart)."""
    h = _InMemoryHarness()
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000011", username="loc", display_name="Loc", email="loc@example.test",
            source="local", issuer=None, subject=None, role_id="operator", admin_class=False, active=True,
        ),
    )
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000012", username="dir", display_name="Dir", email="dir@example.test",
            source="ldap", issuer="ldap:dir.example.test", subject="uid=dir", role_id="operator",
            admin_class=False, active=True,
        ),
        cred_types=(),
    )
    h.install(monkeypatch)

    class _DirProvider(_DummyProvider):
        directory_on = True

        def applicable(self, account, policy, client):
            return self.directory_on and (account is None or account.source != "local")

    local_kn = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred")
    dir_kn = _DirProvider("dummy_dir", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type=None, verifier="kit")
    second = _DummyProvider("dummy_second", kind=Kind.POSSESSION, roles=frozenset({"second"}), credential_type="dummy_second_cred")
    for prov in (local_kn, dir_kn, second):
        isolated_registry.register(prov)

    picked: list[str] = []
    monkeypatch.setattr(signin_fb, "begin", lambda pid, proof, client, **kw: picked.append(pid) or signin.SignInOutcome(state="REFUSED"))

    for name in ("loc", "dir", "nobody"):
        signin.begin_identify({"username": name, "password": "x"}, _client("client", "api"))
    assert picked == ["dummy_first", "dummy_dir", "dummy_dir"]

    # the directory is off: a directory account and an unknown name both go to the helper-verified provider
    picked.clear()
    _DirProvider.directory_on = False
    for name in ("dir", "nobody", "loc"):
        signin.begin_identify({"username": name, "password": "x"}, _client("client", "api"))
    assert picked == ["dummy_first", "dummy_first", "dummy_first"]


def test_continue_step_resolves_a_proof_named_account_before_reserving_and_verifying(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    """A sign-in begun without a proof (no account yet) and continued with a username must count on the
    account's own lockout key and run the administrator allow-list before the factor is verified."""
    h = _InMemoryHarness()
    h.policy["network"] = {"admin_allowlist": ["10.0.0.0/8"]}
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000021", username="plain", display_name="Plain", email="plain@example.test",
            source="local", issuer=None, subject=None, role_id="operator", admin_class=False, active=True,
        ),
    )
    h.add_user(
        _FakeUserRec(
            id="usr_0000000000000022", username="boss", display_name="Boss", email="boss@example.test",
            source="local", issuer=None, subject=None, role_id="administrator", admin_class=True, active=True,
        ),
    )
    h.install(monkeypatch)
    p1 = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}), credential_type="dummy_first_cred", expected_secret="good")
    isolated_registry.register(p1)
    verified: list[str] = []
    real_verify = p1.verify

    def _counting_verify(pending, account, proof, policy, client):
        verified.append(str(proof.get("username")))
        return real_verify(pending, account, proof, policy, client)

    p1.verify = _counting_verify  # type: ignore[method-assign]

    # an ordinary account: the attempt counts on acct:<id>, never only on the name
    ch = signin.begin("dummy_first", {"init_only": True}, _client())
    assert ch.state == "CHALLENGE"
    bad = signin.continue_step(ch.pending_ref, "dummy_first", {"username": "plain", "secret": "bad"}, _client())
    assert bad.state == "REFUSED"
    assert h.attempts.get("acct:usr_0000000000000021"), h.attempts

    # an administrator outside the allow-list: refused before the factor is verified, as a wrong secret is: the
    # pending sign-in is kept, so the next try answers as any name's would
    ch2 = signin.begin("dummy_first", {"init_only": True}, _client(ip="192.0.2.50"))
    out = signin.continue_step(ch2.pending_ref, "dummy_first", {"username": "boss", "secret": "good"}, _client(ip="192.0.2.50"))
    assert (out.state, out.error_code, out.http_status) == ("REFUSED", "invalid_credentials", 401)
    assert "boss" not in verified
    again = signin.continue_step(ch2.pending_ref, "dummy_first", {"username": "boss", "secret": "good"}, _client(ip="192.0.2.50"))
    assert again.error_code == "invalid_credentials"
    assert "boss" not in verified


def _lookup_account_return_keys(tree: ast.AST) -> set[str]:
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "lookup_account")
    return {k.value for node in ast.walk(fn) if isinstance(node, ast.Dict) for k in node.keys if isinstance(k, ast.Constant)}


def test_the_harness_meets_an_account_as_production_does(monkeypatch: pytest.MonkeyPatch):
    """The engine reads an account only through `repos.signin.lookup_account`; this harness answers it with exactly
    the fields the production repository returns, and signin.py keeps no test-only path that loads more."""
    repo_src = Path(signin.__file__).resolve().parents[2] / "store" / "repos" / "signin.py"
    production = _lookup_account_return_keys(ast.parse(repo_src.read_text(encoding="utf-8")))
    assert production == {"id", "username", "source", "active", "role_id", "admin_class", "credential_types",
                          "second_factor_required"}, production
    h = _InMemoryHarness()
    h.add_user(_FakeUserRec(id="usr_0000000000000031", username="carol", display_name="Carol",
                            email="carol@example.test", source="local", issuer=None, subject=None,
                            role_id="operator", admin_class=False, active=True, must_change_password=True))
    h.install(monkeypatch)
    repo = sys.modules["spoolwarden.enterprise.store.repos.signin"]
    got = repo.lookup_account(None, username="CAROL")
    assert set(got) == production and got["id"] == "usr_0000000000000031"
    assert repo.lookup_account(None, user_id="usr_0000000000000031", username="carol") is None   # one key only
    signin_dir = Path(signin.__file__).resolve().parent
    lookup = next(
        n
        for p in sorted(signin_dir.rglob("*.py"))
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
        if isinstance(n, ast.FunctionDef) and n.name == "_lookup_account_with_creds"
    )
    called = {n.func.attr for n in ast.walk(lookup) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "lookup_account" in called and not called & {"get_by_id", "get_by_username"}, called


def test_a_disabled_account_pays_the_equal_time_verify(isolated_registry, monkeypatch: pytest.MonkeyPatch):
    """A disabled account found by its name is refused as a wrong password is, after the same work: the verifier
    runs once with no account, as for a name nobody holds (its own dummy work, in the helper for a local password),
    and the engine adds no kit-side verify of its own that an unknown name would not pay. The harness counts both."""
    h = _InMemoryHarness()
    h.add_user(_FakeUserRec(id="usr_0000000000000032", username="dora", display_name="Dora",
                            email="dora@example.test", source="local", issuer=None, subject=None,
                            role_id="operator", admin_class=False, active=False),
               cred_types=("dummy_first_cred",))
    h.install(monkeypatch)
    prov = _DummyProvider("dummy_first", kind=Kind.KNOWLEDGE, roles=frozenset({"first"}),
                          credential_type="dummy_first_cred", expected_secret="good")
    isolated_registry.register(prov)
    verified: list[object] = []
    real_verify = prov.verify
    monkeypatch.setattr(prov, "verify", lambda pending, account, *a: verified.append(account) or real_verify(
        pending, account, *a))
    out = signin.begin("dummy_first", {"username": "dora", "secret": "good"}, _client())
    assert (out.state, out.error_code, out.http_status) == ("REFUSED", "invalid_credentials", 401)
    disabled_work = (list(verified), h.dummy_verifies)
    verified.clear()
    h.dummy_verifies = 0
    unknown = signin.begin("dummy_first", {"username": "nobody", "secret": "good"}, _client())
    assert (unknown.state, unknown.error_code, unknown.http_status) == ("REFUSED", "invalid_credentials", 401)
    assert disabled_work == ([None], 0) == (list(verified), h.dummy_verifies)
    assert h.mint_calls == []
