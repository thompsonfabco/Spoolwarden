"""Enterprise API service accounts (`fka_` bearer tokens backed by PostgreSQL `identity.service_account`)."""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import logging
import secrets
from typing import Any

from . import rbac

log = logging.getLogger("filament_kit.enterprise.service_accounts")


def _is_root() -> bool:
    """Root (the setup helper, the CLI) is the only OS user `pg_ident` maps to the helper's database roles."""
    from .auth import helper_client

    return helper_client.root_process()


def _require_root(what: str) -> None:
    from .auth import helper_client

    helper_client.require_root(what)


class ServiceAccountError(ValueError):
    """Raised on invalid service account creation or management operations."""


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _strip_ctrl(val: str | None) -> str:
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _record_to_dict(rec: Any) -> dict:
    return {
        "id": rec.id,
        "name": rec.name,
        "role": rec.role_id,
        "active": bool(rec.active),
        "created_at": rec.created_at.isoformat(timespec="seconds") if rec.created_at else "",
        "expires_at": rec.expires_at.isoformat(timespec="seconds") if rec.expires_at else "",
        "last_used_at": rec.last_used_at.isoformat(timespec="seconds") if rec.last_used_at else "",
        "created_by": rec.created_by or "",
        "owner_id": rec.owner_id or "",
        "allowed_cidrs": list(rec.allowed_cidrs or ()),
        "disabled_reason": rec.disabled_reason or "",
    }


def create_service_account(
    name: str,
    role: str,
    *,
    expires_in_days: int = 90,
    allowed_cidrs: list[str] | None = None,
    created_by: str = "",
    owner_id: str = "",
    tx: Any = None,
) -> tuple[str, dict]:
    """Create a new service account in PostgreSQL and return `(raw_token, public_dict)`.

    `owner_id` is the id of the user who created it: deleting, deactivating, or demoting that user stops the key.
    """
    from . import store
    from .store.errors import ConstraintViolation
    from .store.repos import service_accounts as sa_repo

    clean_name = _strip_ctrl(name).strip()
    if not clean_name:
        raise ServiceAccountError("Service account name cannot be empty")

    clean_role = _strip_ctrl(role).strip()
    if not clean_role or rbac.get_role(clean_role, tx=tx) is None:
        raise ServiceAccountError(f"Unknown role: {role!r}")

    if isinstance(expires_in_days, bool) or not isinstance(expires_in_days, int) or not (1 <= expires_in_days <= 3650):
        raise ServiceAccountError("expires_in_days must be an integer between 1 and 3650")

    norm_cidrs: list[str] = []
    for raw_cidr in allowed_cidrs or []:
        text = str(raw_cidr or "").strip()
        if not text:
            continue
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ServiceAccountError(f"Invalid CIDR {raw_cidr!r}: {exc}") from exc
        norm_cidrs.append(str(net))

    raw_token = f"fka_{secrets.token_urlsafe(32)}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()
    expires_at = _now_utc() + dt.timedelta(days=expires_in_days)
    clean_owner = _strip_ctrl(owner_id).strip() or None
    clean_created_by = _strip_ctrl(created_by).strip() or ("cli" if clean_owner is None else "")

    def _run(wtx: Any) -> dict:
        try:
            rec = sa_repo.create_account(
                wtx,
                name=clean_name,
                token_hash=token_hash,
                role_id=clean_role,
                owner_id=clean_owner,
                created_by=clean_created_by,
                expires_at=expires_at,
                allowed_cidrs=tuple(norm_cidrs),
            )
        except ConstraintViolation as exc:
            raise ServiceAccountError(str(exc)) from exc
        return _record_to_dict(rec)

    if tx is not None:
        return raw_token, _run(tx)
    _require_root("creating a service account")    # the kit server: helper op enterprise_service_account_op
    with store.get("helper").write.helper() as wtx:
        return raw_token, _run(wtx)


def list_service_accounts(*, include_inactive: bool = True, session_token: str = "", tx: Any = None) -> list[dict]:
    """Return service accounts from PostgreSQL without token hashes. In the kit server only those the caller's
    session sees (`session_token`; RLS manager/admin, design 4.2); without one it fails closed."""
    from .store.repos import service_accounts as sa_repo
    from .users import open_account_read

    if tx is not None:
        rows = sa_repo.list_accounts(tx, include_inactive=include_inactive)
    else:
        with open_account_read(session_token, what="listing service accounts") as rtx:
            rows = sa_repo.list_accounts(rtx, include_inactive=include_inactive)
    return [_record_to_dict(r) for r in rows]


def revoke_service_account(sa_id: str, *, tx: Any = None) -> bool:
    """Deactivate a service account by id in PostgreSQL; return True if found."""
    clean_id = (sa_id or "").strip()
    if not clean_id:
        return False
    from . import store
    from .store.repos import service_accounts as sa_repo

    if tx is not None:
        return sa_repo.revoke_account(tx, clean_id)
    _require_root("revoking a service account")
    with store.get("helper").write.helper() as wtx:
        return sa_repo.revoke_account(wtx, clean_id)


def disable_owned_by(user_id: str, username: str = "", *, tx: Any = None) -> list[str]:
    """Disable every active service account owned by `user_id` (or created by `username` without an owner_id)."""
    clean_id = (user_id or "").strip()
    clean_name = (username or "").strip().lower()
    if not clean_id:
        return []
    from .. import event_sink
    from . import store
    from .store.repos import service_accounts as sa_repo

    accounts = list_service_accounts(include_inactive=False, tx=tx)
    owned = [
        acc
        for acc in accounts
        if acc.get("active")
        and (
            acc.get("owner_id") == clean_id
            or (not acc.get("owner_id") and clean_name and (acc.get("created_by") or "").strip().lower() == clean_name)
        )
    ]
    if not owned:
        return []

    disabled_ids: list[str] = []
    try:
        if tx is not None:
            for acc in owned:
                sa_repo.disable(tx, acc["id"], "owner_removed")
                disabled_ids.append(acc["id"])
        elif _is_root():
            # root holds only the helper's roles (pg_ident): it revokes directly
            with store.get("helper").write.helper() as wtx:
                for acc in owned:
                    sa_repo.revoke_account(wtx, acc["id"])
                    disabled_ids.append(acc["id"])
        else:
            with store.get("service").write.task("maintenance") as wtx:
                for acc in owned:
                    sa_repo.disable(wtx, acc["id"], "owner_removed")
                    disabled_ids.append(acc["id"])
    except Exception as exc:  # noqa: BLE001 - emit disable_failed if store write fails
        log.error("Could not record the disable of service accounts owned by %s: %s", clean_id, exc)
        for acc in owned:
            event_sink.emit(
                "enterprise.service_account_changed",
                {"type": "hub", "id": acc["id"]},
                {"target": acc["id"], "action": "disable_failed", "role": acc.get("role", "")},
            )
        return []

    for acc in owned:
        event_sink.emit(
            "enterprise.service_account_changed",
            {"type": "hub", "id": acc["id"]},
            {"target": acc["id"], "action": "disabled_owner_removed", "role": acc.get("role", "")},
        )
    return sorted(disabled_ids)


def _normalize_client_ip(client_ip: str) -> str | None:
    text = str(client_ip or "").strip()
    if not text:
        return None
    try:
        addr = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def verify_token(raw_token: str, *, client_ip: str = "") -> dict | None:
    """Verify a raw `fka_` token via PostgreSQL `ctx.begin_service_account` (enforcing active, non-null expiry,
    CIDR allow-list, active owner, and owner role subset per R5-02), record last use, and return identity."""
    if not isinstance(raw_token, str) or not raw_token.startswith("fka_"):
        return None
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).digest()
    norm_ip = _normalize_client_ip(client_ip)
    if client_ip and norm_ip is None:
        return None
    query_ip = norm_ip or "0.0.0.0"

    from . import store
    from .store.repos import service_accounts as sa_repo

    st = store.get("service")
    with st.read.service_account(token_hash, query_ip, consistency="fresh") as (_rtx, row):
        if row is None:
            return None
        sa_id = row.service_account_id
        role_id = row.role_id

    if st.write is not None:
        try:
            with st.write.task("signin") as wtx:
                sa_repo.note_use(wtx, sa_id, norm_ip)
        except Exception:  # noqa: BLE001 - best-effort usage timestamp
            pass

    return {
        "id": sa_id,
        "name": sa_id,
        "role": role_id,
        "type": "service",
    }
