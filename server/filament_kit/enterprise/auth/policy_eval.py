"""Single factor-agnostic policy evaluation engine for authentication requirements."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from . import registry
from .restrictions import (
    RESTRICTION_CHANGE_PASSWORD,
    RESTRICTION_ENROL_FACTOR,
    RESTRICTION_ENROL_PHR,
)
from .types import (
    AccountRef,
    Assurance,
    AuthenticatorProvider,
    ClientContext,
    FactorResult,
    Kind,
)


@dataclass(frozen=True)
class FactorRequirement:
    """Factor requirements derived for a single account and client."""

    min_factors: int
    distinct_kinds: bool
    require_phishing_resistant: bool
    allow_enrolment_if_missing: bool


@dataclass(frozen=True)
class EvalOutcome:
    """Result of evaluating satisfied authentication factors against policy."""

    state: Literal["COMPLETE", "NEED", "RESTRICTED", "REFUSED"]
    assurance: Assurance | None
    needed_providers: tuple[str, ...]
    restrictions: tuple[str, ...]
    refusal_code: str = ""


FLOORS = ("none", "manager", "auditor", "admin", "manage", "admin_function")
_FLOOR_KEY = {"manager": "manager_min_aal", "auditor": "auditor_min_aal", "admin": "admin_min_aal",
              "manage": "admin_min_aal", "admin_function": "admin_min_aal"}


def _pick(obj: Any, *names: str) -> Any:
    """The first of `names` that `obj` (a mapping or an object) carries, else None."""
    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        elif getattr(obj, name, None) is not None:
            return getattr(obj, name)
    return None


def _floor_setting(policy: Any, key: str, section: str, flat: str, default: Any) -> Any:
    """A floor setting from the normalized policy (`policy[section][key]`), a flat dict or a typed policy row
    (`flat`), in that order; `default` when none carries it."""
    sect = _pick(policy, section)
    got = _pick(sect, key) if sect is not None else None
    if got is None:
        got = _pick(policy, flat)
    return default if got is None else got


def _min_aal(policy: Any, key: str) -> int:
    try:
        return int(_floor_setting(policy, key, "sessions", key, 1) or 1)
    except (TypeError, ValueError):
        return 3                                    # an unreadable floor is the highest (fail closed)


def _directory_method(method: str) -> bool:
    """Whether a session signed in with the registered provider `method` is a directory password's: a kit-verified
    first factor that is not federated (what `step_up.directory_exempt` exempts). An unknown provider is not."""
    if not method:
        return False
    registry.ensure_builtins_loaded()
    try:
        prov = registry.get(method)
    except KeyError:
        return False
    return prov.kind != Kind.FEDERATED and prov.verifier == "kit" and "first" in prov.roles


def floor_ok(principal: Any, floor: str, policy: Any, *, target_admin: bool = False) -> bool:
    """The one assurance-floor rule: whether `principal` meets `floor` under `policy`.

    `floor` is "none" (self and member reads and writes), "manager" (manager-level reads of other accounts' rows,
    `manager_min_aal`), "auditor" (`auditor_min_aal`), "admin" (administrator-level reads, `admin_min_aal`), "manage"
    (writes that change another account, which need RW on enterprise.users, an admin-class function: `admin_min_aal`
    whatever `target_admin` says) or "admin_function" (writes that need RW on an admin-class function, the helper's
    boundary ops and connector approval: `admin_min_aal`). An unknown floor is never met.

    Who is subject: a user by its session's aal, an LDAP session meeting every floor while `step_up.directory_exempt`
    is on; a service account is exempt while `step_up.service_accounts_exempt` is on (the default) and counts as aal 1
    otherwise; a device meets no floor above "none"; a setup-code context with administrator level meets every floor;
    a task is not subject. `principal` is a mapping or an object carrying `kind` (or `type`), `aal` (or
    `assurance.aal`), and `directory` (or `auth_method`: `_directory_method`), plus `admin_level` for a setup-code
    context."""
    if floor == "none":
        return True
    if floor not in FLOORS:
        return False
    kind = str(_pick(principal, "kind", "type") or "")
    if kind == "task":
        return True
    if kind == "setup_code_admin" or (kind == "setup_code" and _pick(principal, "admin_level") is True):
        return True
    if kind in ("service_account", "service"):
        if _floor_setting(policy, "service_accounts_exempt", "step_up", "step_up_service_accounts_exempt", True) \
                is not False:
            return True
        aal = 1
    elif kind == "user":
        directory = _pick(principal, "directory")
        if directory is None:
            directory = _directory_method(str(_pick(principal, "auth_method") or ""))
        if directory is True and _floor_setting(policy, "directory_exempt", "step_up", "step_up_directory_exempt",
                                           False) is True:
            return True
        raw = _pick(principal, "aal")
        if raw is None:
            raw = _pick(_pick(principal, "assurance"), "aal")
        try:
            aal = int(raw or 0)
        except (TypeError, ValueError):
            return False
    else:
        return False                                # a device, or anything unknown: never above "none"
    return aal >= floor_aal(floor, policy, target_admin=target_admin)


def floor_aal(floor: str, policy: Any, *, target_admin: bool = False) -> int:
    """The session aal `floor` asks of a user under `policy`: what a step-up challenge names as `required_aal`.
    1 for "none"; an unknown floor asks the highest level (fail closed). Whether a principal meets it is `floor_ok`'s
    alone."""
    if floor == "none":
        return 1
    if floor not in FLOORS:
        return 3
    return _min_aal(policy, _FLOOR_KEY[floor])


def _admins_local_only(policy: dict[str, Any]) -> bool:
    if not isinstance(policy, dict):
        return False
    if "admins_local_only" in policy:
        return bool(policy.get("admins_local_only"))
    toggles = policy.get("toggles")
    if isinstance(toggles, dict) and "admins_local_only" in toggles:
        return bool(toggles.get("admins_local_only"))
    security = policy.get("security")
    if isinstance(security, dict) and "admins_local_only" in security:
        return bool(security.get("admins_local_only"))
    return False


def _require_phishing_resistant(account: AccountRef, policy: dict[str, Any]) -> bool:
    if account.source != "local" or not isinstance(policy, dict):
        return False
    toggles = policy.get("toggles") if isinstance(policy.get("toggles"), dict) else {}
    req_all = bool(
        policy.get("require_phishing_resistant_all_local")
        or toggles.get("require_phishing_resistant_all_local")
    )
    if req_all:
        return True
    req_admins = bool(
        policy.get("require_phishing_resistant_admins")
        or toggles.get("require_phishing_resistant_admins")
    )
    return bool(account.admin_class and req_admins)


def _has_enrolled_second_factor(
    account: AccountRef,
    providers: tuple[AuthenticatorProvider, ...],
) -> bool:
    """True when `account` holds any active credential owned by a second-factor provider."""
    if account.source != "local" or not account.credential_types:
        return False
    if providers:
        for provider in providers:
            if (
                "second" in provider.roles
                and provider.credential_type is not None
                and provider.credential_type in account.credential_types
            ):
                return True
        return False
    # Fallback when called without providers registered: more than one active credential type.
    return len(account.credential_types) >= 2


def _build_assurance(
    account: AccountRef,
    satisfied_results: tuple[FactorResult, ...],
    single_combo_aal2: bool,
) -> Assurance | None:
    if not satisfied_results:
        return None
    amr_list: list[str] = []
    idp_amr_list: list[str] = []
    idp_acr = ""
    latest_auth_time: datetime | None = None
    kinds: set[Kind] = set()
    any_phr = False
    has_federated = account.source != "local"

    for res in satisfied_results:
        kinds.add(res.kind)
        if res.kind == Kind.FEDERATED:
            has_federated = True
        if res.phishing_resistant:
            any_phr = True
        for item in res.amr:
            if item and item not in amr_list:
                amr_list.append(item)
        for item in res.idp_amr:
            if item and item not in idp_amr_list:
                idp_amr_list.append(item)
        if res.idp_acr:
            idp_acr = res.idp_acr
        if res.auth_time is not None:
            ts = (
                res.auth_time.astimezone(timezone.utc)
                if res.auth_time.tzinfo is not None
                else res.auth_time.replace(tzinfo=timezone.utc)
            )
            if latest_auth_time is None or ts > latest_auth_time:
                latest_auth_time = ts

    auth_time = latest_auth_time or datetime.now(timezone.utc)
    if has_federated:
        # The database gives the session its assurance (policy.federated_aal: the identity provider's multi-factor amr,
        # or an acr the policy names in sso_mfa_contexts, makes it 2). aal here is the floor only.
        return Assurance(
            amr=tuple(amr_list),
            aal=1,
            phishing_resistant=False,
            auth_time=auth_time,
            idp_acr=idp_acr,
            idp_amr=tuple(idp_amr_list),
        )

    aal: Literal[1, 2, 3] = 2 if (len(kinds) >= 2 or single_combo_aal2) else 1
    return Assurance(
        amr=tuple(amr_list),
        aal=aal,
        phishing_resistant=any_phr,
        auth_time=auth_time,
        idp_acr=idp_acr,
        idp_amr=tuple(idp_amr_list),
    )


def requirements(
    account: AccountRef,
    policy: dict[str, Any],
    client: ClientContext,
    *,
    second_factor_required_flag: bool,
    registered_providers: tuple[AuthenticatorProvider, ...] | None = None,
) -> FactorRequirement:
    """Compute factor requirements using `second_factor_required_flag` from PostgreSQL."""
    del client
    if account.source != "local":
        # Non-local sources never require or offer local second factors.
        return FactorRequirement(
            min_factors=1,
            distinct_kinds=False,
            require_phishing_resistant=False,
            allow_enrolment_if_missing=False,
        )

    providers = (
        registered_providers
        if registered_providers is not None
        else registry.all_providers()
    )
    has_second = _has_enrolled_second_factor(account, providers)
    require_phr = _require_phishing_resistant(account, policy)
    need_second = bool(has_second or second_factor_required_flag or require_phr)
    return FactorRequirement(
        min_factors=2 if need_second else 1,
        distinct_kinds=need_second,
        require_phishing_resistant=require_phr,
        allow_enrolment_if_missing=bool(
            (second_factor_required_flag or require_phr) and not has_second
        ),
    )


def evaluate(
    account: AccountRef,
    satisfied_results: tuple[FactorResult, ...],
    policy: dict[str, Any],
    client: ClientContext,
    registered_providers: tuple[AuthenticatorProvider, ...],
    *,
    second_factor_required_flag: bool,
    password_expired: bool = False,
) -> EvalOutcome:
    """Evaluate satisfied factors for `account` against policy and registered providers."""
    if not account.active:
        return EvalOutcome(
            state="REFUSED",
            assurance=None,
            needed_providers=(),
            restrictions=(),
            refusal_code="account_disabled",
        )

    if _admins_local_only(policy) and account.source != "local" and account.admin_class:
        return EvalOutcome(
            state="REFUSED",
            assurance=None,
            needed_providers=(),
            restrictions=(),
            refusal_code="admins_local_only",
        )

    req = requirements(
        account,
        policy,
        client,
        second_factor_required_flag=second_factor_required_flag,
        registered_providers=registered_providers,
    )
    if account.source == "local":
        # a local account's factors count only when the root helper verified them (a kit-verified result, e.g. a
        # provider with no credential of its own, can never satisfy or raise a local sign-in)
        satisfied_results = tuple(res for res in satisfied_results if res.verified_by == "helper")

    by_id = {p.id: p for p in registered_providers}
    single_combo_aal2 = any(
        res.phishing_resistant
        and (prov := by_id.get(res.provider_id)) is not None
        and "first" in prov.roles
        and "second" in prov.roles
        for res in satisfied_results
    )
    assurance = _build_assurance(account, satisfied_results, single_combo_aal2)

    if not satisfied_results:
        first_ids = tuple(
            p.id
            for p in registered_providers
            if "first" in p.roles and p.applicable(account, policy, client)
        )
        if first_ids:
            return EvalOutcome(
                state="NEED",
                assurance=None,
                needed_providers=first_ids,
                restrictions=(),
            )
        return EvalOutcome(
            state="REFUSED",
            assurance=None,
            needed_providers=(),
            restrictions=(),
            refusal_code="factor_not_applicable",
        )

    if account.source != "local":
        return EvalOutcome(
            state="COMPLETE",
            assurance=assurance,
            needed_providers=(),
            restrictions=(),
        )

    satisfied_ids = {res.provider_id for res in satisfied_results}
    satisfied_kinds = {res.kind for res in satisfied_results}
    any_phr = any(res.phishing_resistant for res in satisfied_results)
    has_second = _has_enrolled_second_factor(account, registered_providers)

    if req.min_factors <= 1:
        factors_met = True
    elif single_combo_aal2:
        factors_met = True
    elif req.distinct_kinds:
        factors_met = len(satisfied_kinds) >= req.min_factors
    else:
        factors_met = len(satisfied_results) >= req.min_factors

    if not factors_met:
        enrolled_helpers = tuple(
            p
            for p in registered_providers
            if "second" in p.roles
            and p.id not in satisfied_ids
            and (not req.distinct_kinds or p.kind not in satisfied_kinds)
            and p.verifier == "helper"
            and (p.credential_type is None or p.credential_type in account.credential_types)
            and p.applicable(account, policy, client)
        )
        if req.require_phishing_resistant and not any_phr:
            phr_helpers = tuple(p for p in enrolled_helpers if p.phishing_resistant)
            if phr_helpers:
                return EvalOutcome(
                    state="NEED",
                    assurance=assurance,
                    needed_providers=tuple(p.id for p in phr_helpers),
                    restrictions=(),
                )
        if enrolled_helpers:
            return EvalOutcome(
                state="NEED",
                assurance=assurance,
                needed_providers=tuple(p.id for p in enrolled_helpers),
                restrictions=(),
            )
        if has_second or not req.allow_enrolment_if_missing:
            # Enrolled second factor exists (or enrolment is not allowed) yet none can run on this surface.
            return EvalOutcome(
                state="REFUSED",
                assurance=assurance,
                needed_providers=(),
                restrictions=(),
                refusal_code="factor_not_applicable",
            )

    restrictions: list[str] = []
    if account.must_change_password or password_expired:
        restrictions.append(RESTRICTION_CHANGE_PASSWORD)
    if not factors_met and req.allow_enrolment_if_missing:
        restrictions.append(RESTRICTION_ENROL_FACTOR)
    used_recovery = any(getattr(by_id.get(r.provider_id), "credential_type", None) == "recovery_codes" for r in satisfied_results)
    if req.require_phishing_resistant and not any_phr:
        has_enrolled_phr = any(
            p.phishing_resistant
            and p.credential_type is not None
            and p.credential_type in account.credential_types
            for p in registered_providers
        )
        if has_enrolled_phr and not used_recovery:
            phr_helpers = tuple(
                p
                for p in registered_providers
                if p.id not in satisfied_ids
                and p.verifier == "helper"
                and p.phishing_resistant
                and (p.credential_type is None or p.credential_type in account.credential_types)
                and p.applicable(account, policy, client)
            )
            if phr_helpers:
                return EvalOutcome(
                    state="NEED",
                    assurance=assurance,
                    needed_providers=tuple(p.id for p in phr_helpers),
                    restrictions=(),
                )
            return EvalOutcome(
                state="REFUSED",
                assurance=assurance,
                needed_providers=(),
                restrictions=(),
                refusal_code="factor_not_applicable",
            )
        restrictions.append(RESTRICTION_ENROL_PHR)

    if restrictions:
        return EvalOutcome(
            state="RESTRICTED",
            assurance=assurance,
            needed_providers=(),
            restrictions=tuple(restrictions),
        )

    return EvalOutcome(
        state="COMPLETE",
        assurance=assurance,
        needed_providers=(),
        restrictions=(),
    )
