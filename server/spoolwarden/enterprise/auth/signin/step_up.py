"""Step-up authentication challenge/verification and per-function assurance floor evaluation."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from .. import helper_client, pending as pending_mod, policy_eval, registry
from ..helper_client import HelperRefused
from ..types import Assurance, Challenge, ClientContext, FactorError, Kind, Principal
from . import factor_dispatch as _fd
from . import lockout as _lockout
from .factor_dispatch import (
    SignInOutcome,
    _emit_tx_event,
    _event_surface,
    _format_options,
    _holds_credential,
)
from .lockout import (
    _clear_admin_delay,
    _ip_in_allowlist,
    _record_admin_delay,
    _refund_attempt,
    _reserve_attempt,
)

_ADMIN_PERM_PREFIXES = ("enterprise.", "system.")
# Writes to these functions use the same admin assurance floor as enterprise and system settings.
_ADMIN_PERM_EXACT = frozenset({"devices.paired", "production.gateway.manage", "production.circuits.manage", "production.rules.publish"})
# the functions whose reads of other accounts' rows are manager-level and whose writes change another account (the
# manifest's manager scopes, policy.function.manager_scope)
_MANAGER_SCOPE_FNS = frozenset({"enterprise.users"})

REAUTHENTICATE_AT_IDP = "reauthenticate_at_idp"  # the step-up option of an SSO session: sign in again at the IdP
STEP_UP_MAX_AAL = 2  # the highest assurance level any step-up answer raises a session to (a factor or an IdP re-sign-in)


def step_up_begin(
    principal: Principal,
    provider_id: str,
    client: ClientContext,
) -> Challenge:
    """Start a step-up authentication challenge for an existing user session."""
    registry.ensure_builtins_loaded()
    if principal.type != "user" or not principal.session_id:
        raise FactorError("user session required for step-up", code="forbidden", http_status=403)
    try:
        provider = registry.get(provider_id)
    except KeyError:
        raise FactorError(
            f"unknown provider: {provider_id}",
            code="provider_unknown",
            http_status=400,
        ) from None
    # assurance on a session rises only through the root helper: a factor verified in the kit cannot step up
    if provider.verifier != "helper":
        raise FactorError("provider not applicable", code="factor_not_applicable", http_status=400)

    if int(principal.assurance.aal) >= 2 and provider.kind == Kind.KNOWLEDGE:
        raise FactorError(
            "knowledge factor cannot refresh an AAL-2 session",
            code="factor_not_applicable",
            http_status=400,
        )

    pol = _fd._load_policy()
    st = _fd._store()

    with st.write.task("signin") as tx:
        found = _fd._lookup_account(tx, user_id=principal.id)
        if found is None:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        account, _sf = found
        if not account.active:
            raise FactorError("account unavailable", code="forbidden", http_status=403)
        if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
            raise FactorError("admin IP denied", code="admin_ip_denied", http_status=403)
        if not provider.applicable(account, pol, client):
            raise FactorError("provider not applicable", code="factor_not_applicable", http_status=400)
        if provider.credential_type is not None and provider.credential_type not in account.credential_types:
            raise FactorError("factor not enrolled", code="factor_not_applicable", http_status=400)
        try:
            pend = pending_mod.create(
                tx,
                user_id=account.id,
                client=client,
                first_method=principal.auth_method or "local",
                amr=principal.assurance.amr,
                phishing_resistant=principal.assurance.phishing_resistant,
            )
        except pending_mod.PendingCapFull as exc:
            raise FactorError(
                "too many sign-ins are in progress; try again in a few minutes",
                code="pending_limit",
                http_status=429,
            ) from exc
    ch = provider.begin(pend, account, pol, client)
    ch_data = dict(ch.data or {})
    ch_data["pending_ref"] = pend.ref
    return Challenge(
        provider_id=ch.provider_id,
        input_kind=ch.input_kind,
        data=ch_data,
        expires_at=ch.expires_at or pend.expires_at,
    )


def step_up_verify(
    principal: Principal,
    provider_id: str,
    proof: dict[str, Any],
    client: ClientContext,
) -> SignInOutcome:
    """Verify a step-up factor proof and raise session assurance upward."""
    registry.ensure_builtins_loaded()
    if principal.type != "user" or not principal.session_id:
        return SignInOutcome(state="REFUSED", error_code="forbidden", http_status=403)
    try:
        provider = registry.get(provider_id)
    except KeyError:
        return SignInOutcome(state="REFUSED", error_code="provider_unknown", http_status=400)
    # assurance on a session rises only through the root helper: a factor verified in the kit cannot step up
    if provider.verifier != "helper":
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

    if int(principal.assurance.aal) >= 2 and provider.kind == Kind.KNOWLEDGE:
        return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)

    store_unavail = _fd._lost_store_excs()
    try:
        pol = _fd._load_policy()
        retry_after = _lockout._check_ip_rate_limit(client.client_ip, "step_up", pol)
        if retry_after > 0:
            return SignInOutcome(
                state="REFUSED",
                error_code="rate_limited",
                http_status=429,
                retry_after_s=retry_after,
            )

        proof_map = proof if isinstance(proof, dict) else {}
        raw_pref = str(proof_map.get("pending_ref") or "").strip()
        if provider.ui.challenge_first and not raw_pref:
            return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)

        st = _fd._store()
        with st.write.task("signin") as tx:
            found = _fd._lookup_account(tx, user_id=principal.id)
            if found is None:
                return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            account, _sf = found
            if not account.active:
                return SignInOutcome(state="REFUSED", error_code="account_disabled", http_status=401)
            if account.admin_class and not _ip_in_allowlist(client.client_ip, pol):
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "user", "id": principal.id, "name": principal.username},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": "admin_ip_denied",
                    },
                )
                return SignInOutcome(state="REFUSED", error_code="admin_ip_denied", http_status=403)
            if not provider.applicable(account, pol, client) or not _holds_credential(provider, account):
                return SignInOutcome(state="REFUSED", error_code="factor_not_applicable", http_status=400)
            if raw_pref:
                pend = pending_mod.get(tx, raw_pref)
                if pend is None or (pend.user_id and pend.user_id != principal.id):
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
                if pend.fails >= pending_mod.MAX_PENDING_FAILS:
                    pending_mod.take(tx, raw_pref)
                    return SignInOutcome(state="REFUSED", error_code="too_many_attempts", http_status=401)
            allowed, reservation, admin_delay_s, delay_key = _lockout._reserve_attempt(
                tx,
                account=account,
                username=account.username,
                client=client,
                pol=pol,
            )
            if not allowed:
                return SignInOutcome(
                    state="REFUSED",
                    error_code="account_locked",
                    http_status=429,
                    retry_after_s=admin_delay_s,
                )

        def _record_step_up_failure(reason_str: str) -> None:
            with st.write.task("signin") as tx:
                _record_admin_delay(tx, delay_key, admin_delay_s)
                if raw_pref:
                    fails = pending_mod.record_fail(tx, raw_pref)
                    if fails is not None and fails >= pending_mod.MAX_PENDING_FAILS:
                        pending_mod.take(tx, raw_pref)
                _emit_tx_event(
                    tx,
                    provider.events.fail_kind,
                    {"type": "hub", "id": account.username},
                    {"type": "user", "id": principal.id, "name": principal.username},
                    {
                        "username": account.username,
                        "provider": provider.id,
                        "ip": client.client_ip,
                        "surface": _event_surface(client),
                        "reason": reason_str,
                    },
                )

        declared = frozenset(getattr(provider.ui, "fields", ()) or ()) - {"enterprise_session", "pending_ref"}
        clean_proof = {k: v for k, v in proof_map.items() if k in declared}
        try:
            reply = helper_client.call(
                "enterprise_factor_step_up",
                {
                    "provider": provider.id,
                    "proof": clean_proof,
                    "pending_ref": raw_pref,
                    "client_ip": client.client_ip,
                },
                client=client.client_ip,
                enterprise_session=str(proof_map.get("enterprise_session") or ""),
            )
        except HelperRefused as exc:
            if exc.never_reached:    # nothing was checked
                with st.write.task("signin") as tx:
                    _refund_attempt(tx, reservation, clear_key=False)
                return helper_client.map_refusal_to_outcome(exc)
            _record_step_up_failure(exc.code or "step_up_failed")
            return helper_client.map_refusal_to_outcome(exc)
        except store_unavail:
            raise
        except Exception:  # noqa: BLE001
            _record_step_up_failure("step_up_failed")
            return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

        new_amr = tuple(str(x) for x in (reply.get("amr") or principal.assurance.amr))
        raw_aal = max(int(principal.assurance.aal), int(reply.get("aal") or 2))
        new_aal: Literal[1, 2, 3] = 3 if raw_aal >= 3 else (2 if raw_aal == 2 else 1)
        new_phr = bool(principal.assurance.phishing_resistant or reply.get("phishing_resistant"))
        raw_at = reply.get("auth_time")
        new_auth_time = (
            datetime.fromtimestamp(float(raw_at), tz=timezone.utc)
            if isinstance(raw_at, (int, float))
            else datetime.now(timezone.utc)
        )
        new_sealed = bool(reply.get("sealed", principal.sealed))

        with st.write.task("signin") as tx:
            if raw_pref:
                consumed = pending_mod.take(tx, raw_pref)
                if consumed is None:
                    return SignInOutcome(state="REFUSED", error_code="invalid_pending_ref", http_status=401)
            _refund_attempt(tx, reservation, clear_key=True)
            _clear_admin_delay(tx, account.id, client)
            _emit_tx_event(
                tx,
                "auth.step_up",
                {"type": "user", "id": principal.id, "name": principal.username},
                {"type": "user", "id": principal.id, "name": principal.username},
                {
                    "provider": provider.id,
                    "aal": str(new_aal),
                    "amr": " ".join(new_amr),
                    "ip": client.client_ip,
                    "surface": _event_surface(client),
                },
            )

        updated = Principal(
            type=principal.type,
            id=principal.id,
            username=principal.username,
            role_id=principal.role_id,
            admin_class=principal.admin_class,
            assurance=Assurance(
                amr=new_amr,
                aal=new_aal,
                phishing_resistant=new_phr,
                auth_time=new_auth_time,
                idp_acr=principal.assurance.idp_acr,
                idp_amr=principal.assurance.idp_amr,
            ),
            session_id=principal.session_id,
            source=principal.source,
            auth_method=principal.auth_method,
            restrictions=principal.restrictions,
            sealed=new_sealed,
            permissions=dict(principal.permissions),
        )
        return SignInOutcome(state="COMPLETE", principal=updated, http_status=200)
    except store_unavail as exc:
        return _fd._store_refusal(exc)


def _session_step_up_kind(method: str) -> tuple[bool, bool]:
    """(reauthenticate at the identity provider, directory password) for a non-local session signed in with the
    registered provider `method`."""
    registry.ensure_builtins_loaded()
    try:
        prov = registry.get(method)
    except KeyError:
        return False, False
    if prov.kind == Kind.FEDERATED:
        return True, False
    return False, prov.verifier == "kit" and "first" in prov.roles


def _step_up_floors(fn_key: str, level: int) -> list[str]:
    """The assurance floors (policy_eval.FLOORS) a request for `fn_key` at `level` is measured against."""
    floors: list[str] = []
    if (fn_key in _ADMIN_PERM_EXACT or fn_key.startswith(_ADMIN_PERM_PREFIXES)) and int(level) >= 2:
        floors.append("admin_function")
    if fn_key == "enterprise.audit" and int(level) >= 1:
        floors.append("auditor")
    return floors


def _key_step_up(fn_key: str, level: int, policy: dict[str, Any]) -> dict[str, Any] | None:
    """A service-account key's answer: None while it meets every floor of the request, else `step_up_unavailable`."""
    floors = _step_up_floors(fn_key, level)
    who = {"kind": "service_account"}
    short = [floor for floor in floors if not policy_eval.floor_ok(who, floor, policy)]
    if not short:
        return None
    return {
        "error": "step_up_unavailable",
        "required_aal": max(policy_eval.floor_aal(floor, policy) for floor in short),
        "max_age_s": 0,
        "pending_ref": "",
        "options": [],
    }


def step_up_requirement(
    fn_key: str,
    level: int,
    principal: Principal,
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    """Return a 403 `step_up_required` challenge dict if `principal` lacks required AAL or freshness, else None."""
    if not isinstance(policy, dict):
        return None
    if principal.type in ("service", "service_account"):
        return _key_step_up(fn_key, level, policy)
    if principal.type != "user":
        return None
    local = principal.source == "local"
    method = str(getattr(principal, "auth_method", "") or principal.source or "")
    reauth_at_idp, directory = _session_step_up_kind(method) if not local else (False, False)
    if directory:
        su_cfg = policy.get("step_up") if isinstance(policy.get("step_up"), dict) else {}
        if su_cfg.get("directory_exempt") is True:
            return None

    required_aal = 1
    max_age_s = 0

    step_up_cfg = policy.get("step_up") if isinstance(policy.get("step_up"), dict) else {}
    level_label = "RW" if int(level) >= 2 else ("RO" if int(level) == 1 else "NA")
    override = step_up_cfg.get(f"{fn_key}:{level_label}") or step_up_cfg.get(fn_key)
    if isinstance(override, dict):
        min_lvl = int(override.get("min_level", 0) or 0)
        if int(level) >= min_lvl:
            required_aal = max(required_aal, int(override.get("aal", 1) or 1))
            max_age_s = max(max_age_s, int(override.get("max_age_s", 0) or 0))
    override_aal = required_aal

    floors = _step_up_floors(fn_key, level)
    if "admin_function" in floors:
        admin_max_age = int(
            policy.get("admin_step_up_max_age_s")
            or step_up_cfg.get("admin_max_age_s")
            or 0
        )
        max_age_s = max(max_age_s, admin_max_age)
    if fn_key in _MANAGER_SCOPE_FNS and int(level) >= 1:
        sess_cfg = policy.get("sessions") if isinstance(policy.get("sessions"), dict) else {}
        manage_max_age = int(
            sess_cfg.get("manage_step_up_max_age_s")
            or policy.get("manage_step_up_max_age_s")
            or step_up_cfg.get("manage_max_age_s")
            or 0
        )
        max_age_s = max(max_age_s, manage_max_age)
    for floor in floors:
        required_aal = max(required_aal, policy_eval.floor_aal(floor, policy))

    if required_aal <= 1 and max_age_s <= 0:
        return None

    now = datetime.now(timezone.utc)
    auth_time = principal.assurance.auth_time
    if auth_time.tzinfo is None:
        auth_time = auth_time.replace(tzinfo=timezone.utc)
    who = {"kind": "user", "aal": int(principal.assurance.aal), "directory": directory}
    aal_ok = (
        int(principal.assurance.aal) >= override_aal
        and all(policy_eval.floor_ok(who, floor, policy) for floor in floors)
    )
    age_ok = max_age_s <= 0 or (now - auth_time).total_seconds() <= max_age_s
    if aal_ok and age_ok:
        return None
    if int(required_aal) > STEP_UP_MAX_AAL and int(principal.assurance.aal) < int(required_aal):
        # no factor on offer could raise this session to the level asked: say so, and offer nothing that cannot
        return {
            "error": "step_up_unavailable",
            "required_aal": int(required_aal),
            "max_age_s": int(max_age_s),
            "pending_ref": "",
            "options": [],
        }
    if not local:
        return {
            "error": "step_up_required" if reauth_at_idp else "step_up_unavailable",
            "required_aal": int(required_aal),
            "max_age_s": int(max_age_s),
            "pending_ref": "",
            "options": [REAUTHENTICATE_AT_IDP] if reauth_at_idp else [],
            **({"provider": method} if reauth_at_idp else {}),
        }

    registry.ensure_builtins_loaded()
    option_ids = tuple(
        p.id for p in registry.all_providers() if "second" in p.roles
    )
    return {
        "error": "step_up_required",
        "required_aal": int(required_aal),
        "max_age_s": int(max_age_s),
        "pending_ref": "",
        "options": list(_format_options(option_ids)),
    }


def step_up_body(step_up: dict[str, Any]) -> dict[str, Any]:
    """The 403 JSON every surface answers for a `step_up_requirement` refusal (Kit API, Hub page, phone web app)."""
    code = str(step_up.get("error") or "step_up_required")
    return {
        "error": code,
        "code": code,
        "required_aal": int(step_up.get("required_aal", 2)),
        "max_age_s": int(step_up.get("max_age_s", 0)),
        "pending_ref": str(step_up.get("pending_ref", "")),
        "options": list(step_up.get("options") or []),
        **({"provider": str(step_up["provider"])} if step_up.get("provider") else {}),
    }
