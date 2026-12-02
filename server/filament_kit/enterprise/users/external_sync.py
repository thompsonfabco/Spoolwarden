"""Federated identity helpers, external user lookup/upsert, and LDAP issuer migration."""
from __future__ import annotations

from typing import Any

from .. import secrets_store
from ..policy import load_policy
from . import roles_binding as _roles_binding
from .roles_binding import (
    MAX_USERNAME_LEN,
    AuthError,
    UserError,
    _is_admin_role,
    _strip_ctrl,
    open_account_read,
)

VALID_SOURCES = frozenset({"local", "ldap", "saml", "oidc", "scim"})
_FEDERATED_SOURCES = ("saml", "oidc", "ldap")


def federated_external_id(issuer: str, subject: str) -> str:
    """Format `issuer|subject` for compatibility callers."""
    return f"{(issuer or '').strip()}|{(subject or '').strip()}"


def configured_issuer(source: str, pol: dict | None = None) -> str:
    """The issuer the policy names for a federated source: SAML idp_entity_id, OIDC issuer_url, LDAP `ldap:<host>`."""
    pol = pol if pol is not None else load_policy()
    if source == "saml":
        return str((pol.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((pol.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    if source == "ldap":
        from ..ldap_auth import server_identity

        return server_identity(pol.get("ldap") or {})
    return ""


def _split_issuer_subject(source: str, external_id: str, issuer: str | None, subject: str | None) -> tuple[str, str]:
    if issuer is not None or subject is not None:
        return str(issuer or "").strip(), str(subject or "").strip()
    raw = _strip_ctrl(external_id).strip()
    if not raw:
        return "", ""
    if "|" in raw:
        iss, subj = raw.split("|", 1)
        return iss.strip(), subj.strip()
    if source in _FEDERATED_SOURCES:
        return configured_issuer(source), raw
    return "", raw


def federated_subject(user: dict, issuer: str | None = None) -> str:
    """Return the identity-provider subject for `user` (from separate `subject` column or `issuer|subject`)."""
    subj = str(user.get("subject") or "").strip()
    if subj:
        return subj
    stored = str(user.get("external_id") or "")
    if user.get("source") not in _FEDERATED_SOURCES:
        return stored
    iss = issuer or str(user.get("issuer") or "")
    if iss and stored.startswith(f"{iss}|"):
        return stored[len(iss) + 1:]
    if "|" in stored:
        return stored.partition("|")[2]
    return stored


def external_id_matches(user: dict, source: str, external_id: str) -> bool:
    """Whether `user` matches `(source, external_id)` (`issuer|subject`)."""
    if user.get("source") != source:
        return False
    iss, subj = _split_issuer_subject(source, external_id, None, None)
    if user.get("issuer") is not None and user.get("subject") is not None:
        return str(user.get("issuer") or "") == iss and str(user.get("subject") or "") == subj
    return bool(external_id) and user.get("external_id") == federated_external_id(iss, subj)


def subject_matches(user: dict, subject: str, issuer: str | None = None) -> bool:
    """Whether `user` holds the identity-provider subject `subject`."""
    return bool(subject) and federated_subject(user, issuer) == subject


def ldap_dn(user: dict, server: str) -> str | None:
    """Return the DN to check for an LDAP account in directory `server`, `""` if no DN (SCIM id), or `None` if
    the account belongs to another directory."""
    user_issuer = str(user.get("issuer") or "").strip()
    user_subject = str(user.get("subject") or "").strip()
    if user_issuer or user_subject:
        if user_issuer and server and user_issuer != server:
            return None
        return user_subject if "=" in user_subject else ""
    stored = str(user.get("external_id") or "")
    if server and stored.startswith(f"{server}|"):
        subj = stored[len(server) + 1:]
        return subj if "=" in subj else ""
    return None


def find_external_user(
    source: str,
    external_id: str = "",
    *,
    issuer: str | None = None,
    subject: str | None = None,
    session_token: str = "",
    tx: Any = None,
) -> dict | None:
    """Look up a federated account by `(source, issuer, subject)` in PostgreSQL (kit server: as `get_user`)."""
    from ..store.repos import users as users_repo
    from .crud import _record_to_dict

    iss, subj = _split_issuer_subject(source, external_id, issuer, subject)
    if not subj:
        return None
    if tx is not None:
        rec = users_repo.get_by_federated(tx, source, iss, subj)
        return _record_to_dict(rec) if rec is not None else None
    with open_account_read(session_token, what="looking up a federated account") as rtx:
        rec = users_repo.get_by_federated(rtx, source, iss, subj)
        return _record_to_dict(rec) if rec is not None else None


def claim_ldap_accounts(old_host: str, *, tx: Any = None) -> list[dict]:
    """Re-key LDAP accounts from `old_host` to the currently configured directory issuer in PostgreSQL
    (`repos.users.claim_ldap_issuer`)."""
    from .. import store
    from ..ldap_auth import server_identity
    from ..store.repos import users as users_repo
    from .crud import _record_to_dict

    raw = (old_host or "").strip()
    old = server_identity({"url": raw if "://" in raw else f"ldap://{raw}"})
    new = configured_issuer("ldap")
    if not old:
        raise UserError("Name the old directory host")
    if not new:
        raise UserError("No LDAP server is configured")
    if old == new:
        raise UserError("The old host is the directory configured now")

    def _run(wtx: Any) -> list[dict]:
        claimed_ids = users_repo.claim_ldap_issuer(wtx, old, new)
        out: list[dict] = []
        for uid in claimed_ids:
            rec = users_repo.get_by_id(wtx, uid)
            if rec is not None:
                out.append(_record_to_dict(rec))
        return out

    if tx is not None:
        return _run(tx)
    _roles_binding._require_root("claiming LDAP accounts")
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def upsert_external_user(
    source: str,
    external_id: str,
    username: str,
    role: str = "",
    display_name: str = "",
    email: str = "",
    *,
    issuer: str | None = None,
    subject: str | None = None,
    groups: tuple[str, ...] | list[str] = (),
    tx: Any = None,
) -> dict:
    """Create or update a JIT-provisioned external (LDAP/SAML/OIDC) user via PostgreSQL `api.user_upsert_federated`."""
    from .. import store
    from ..store.errors import ConstraintViolation, PermissionDenied
    from ..store.repos import users as users_repo

    if source not in ("ldap", "saml", "oidc"):
        raise UserError(f"Invalid external source: {source!r}")
    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    if len(clean_user) > MAX_USERNAME_LEN:
        raise UserError(f"Username must be at most {MAX_USERNAME_LEN} characters")
    if role and _is_admin_role(role, tx=tx):
        raise UserError("SSO JIT cannot provision administrator accounts")
    iss, subj = _split_issuer_subject(source, external_id, issuer, subject)
    clean_display = _strip_ctrl(display_name)
    clean_email = _strip_ctrl(email)

    def _run(wtx: Any) -> dict:
        try:
            res = users_repo.upsert_federated(
                wtx,
                source=source,  # type: ignore[arg-type]
                issuer=iss,
                subject=subj,
                username=clean_user,
                display_name=clean_display,
                email=clean_email,
                groups=tuple(groups),
            )
        except PermissionDenied as exc:
            raise AuthError(str(exc), reason="disabled") from exc
        except ConstraintViolation as exc:
            raise UserError(str(exc)) from exc
        return {
            "id": res.user_id,
            "username": clean_user,
            "role": res.role_id,
            "display_name": clean_display,
            "email": clean_email,
            "source": source,
            "issuer": iss,
            "subject": subj,
            "external_id": federated_external_id(iss, subj),
            "active": True,
            "created": bool(res.created),
        }

    if tx is not None:
        return _run(tx)
    with store.get("service").write.task("signin") as wtx:
        return _run(wtx)


def directory_lookup_only(username: str, policy: dict | None = None) -> None:
    """With LDAP on, spend a directory search for `username` (timing filler only)."""
    from .. import ldap_auth

    pol = policy if policy is not None else load_policy()
    if not (pol.get("toggles") or {}).get("ldap_sso"):
        return
    try:
        bind_pw = secrets_store.get_config_secret("ldap_bind_pw") or ""
        ca_pem = secrets_store.get_config_secret("ca_bundle") or ""
    except Exception:  # noqa: BLE001 - timing filler only
        return
    ldap_auth.lookup_only(username, pol.get("ldap") or {}, bind_pw=bind_pw, ca_pem=ca_pem)
