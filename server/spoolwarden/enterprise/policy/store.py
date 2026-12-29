"""PostgreSQL persistence, network LKG tracking, and root-owned file I/O for enterprise policy."""
from __future__ import annotations

import copy
import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from ... import safe_fs
from . import break_glass as _break_glass
from .schema_table import (
    DEFAULTS,
    TOGGLE_KEYS,
    PolicyError,
    _extract_pg_rows,
    _normalize_policy,
    _parse_xml,
    _render_xml,
)


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _read_nofollow(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    """Read a remaining root-owned file (TLS certs, root switches) without following links."""
    try:
        return safe_fs.read_bytes(path, max_bytes=max_bytes)
    except FileNotFoundError:
        return b""


def _write_atomic(dest: Path, data: bytes, mode: int = 0o600) -> None:
    """Delegate atomic writes of remaining root-owned files (TLS `certs.py`, root switches) to `pairing._write_atomic`.
    The file and its folder get what perms.TABLE names for them (the settings folder keeps its setgid bit: F-075)."""
    from ... import pairing, perms

    safe_fs.makedirs(dest.parent)
    fixing = perms.supported() and safe_fs.supported()
    if fixing and perms.lookup(perms.key_of(dest.parent)) is not None:
        try:  # the folder first: the file is never left in a folder more open than its entry
            perms.fix(dest.parent)
        except OSError:
            pass
    pairing._write_atomic(dest, data, mode)
    if fixing:
        key = perms.key_of(dest)
        if perms.lookup(key) is not None:
            try:
                perms.fix(dest, key)
            except OSError:
                pass


def network_policy(*, tx: Any = None) -> dict:
    """The network controls in force: {"mtls_enabled", "admin_allowlist", "trusted_proxies"}. From the current policy;
    while the store is unavailable, from the last known network policy (store/network_lkg.fallback)."""
    from ..store import network_lkg
    from ..store.errors import StoreUnavailable

    try:
        pol = load_policy(tx=tx, apply_break_glass=False)
    except StoreUnavailable:
        return network_lkg.fallback()
    return network_lkg.from_policy(pol)


_network_generation = 0  # counts this process's policy saves: a reader caching the network controls rereads


def network_generation() -> int:
    """How many policy saves this process made (setup_page's trusted-proxy cache rereads when it changes)."""
    return _network_generation


def remember_network_policy(pol: dict) -> None:
    """Root, after a policy save: write its network controls to network-lkg.xml for an outage. A failure is logged
    and leaves the previous file; the policy save itself stands."""
    from ..store import network_lkg

    global _network_generation
    _network_generation += 1
    try:
        network_lkg.write(pol)
    except OSError as exc:
        logging.getLogger("spoolwarden.enterprise.policy").warning(
            "could not write the last known network policy: %s", exc
        )


def public_policy(*, read: Any = None, apply_break_glass: bool = True) -> Any:
    """Pre-sign-in policy read via `ctx.public_policy()` (version, toggles_on, admins_local_only, active_admin_exists)."""
    from .. import store
    from ..store import break_glass
    from ..store.errors import StoreUnavailable
    from ..store.repos import policy as policy_repo
    from ..store.types import PublicPolicyRow

    try:
        if read is None:
            proc = "helper" if _is_root() else "service"
            read = store.get(proc).read
        row = policy_repo.public_policy(read)
    except StoreUnavailable:
        if apply_break_glass and break_glass.is_active():
            overlaid = _break_glass._outage_toggles()
            return PublicPolicyRow(
                version=0,
                toggles_on=frozenset(k for k, on in overlaid.items() if on),
                admins_local_only=bool(overlaid.get("admins_local_only", False)),
                active_admin_exists=True,
            )
        raise
    if not apply_break_glass:
        return row
    base_toggles = {k: (k in row.toggles_on) for k in TOGGLE_KEYS}
    base_toggles["admins_local_only"] = bool(row.admins_local_only)
    overlaid = _break_glass._apply_break_glass_toggles(base_toggles)
    return PublicPolicyRow(
        version=row.version,
        toggles_on=frozenset(k for k, on in overlaid.items() if on),
        admins_local_only=bool(overlaid.get("admins_local_only", row.admins_local_only)),
        active_admin_exists=bool(row.active_admin_exists),
    )


def load_policy(*, tx: Any = None, apply_break_glass: bool = True, allow_empty: bool = False) -> dict:
    """Load the latest enterprise policy version from PostgreSQL (`policy.document`)."""
    from .. import store
    from ..store.errors import StoreUnavailable
    from ..store.repos import policy as policy_repo

    if tx is not None:
        rec = policy_repo.current(tx)
    else:
        if _is_root():
            with store.get("helper").read.helper() as rtx:
                rec = policy_repo.current(rtx)
        else:
            from ... import moved_store
            with moved_store.task_read(store.get("service"), "status") as rtx:
                rec = policy_repo.current(rtx)

    if rec is None or not rec.document.strip():
        if not allow_empty:
            raise StoreUnavailable("policy document missing", reason="policy_missing")
        pol = copy.deepcopy(DEFAULTS)
    else:
        pol = _parse_xml(rec.document)
        pol["toggles"]["admins_local_only"] = bool(rec.admins_local_only)
    if apply_break_glass:
        pol["toggles"] = _break_glass._apply_break_glass_toggles(pol["toggles"])
    return pol


def policy_history(*, limit: int = 50, tx: Any = None) -> list[Any]:
    """Return recent append-only `PolicyDocumentRecord` versions from PostgreSQL."""
    from .. import store
    from ..store.repos import policy as policy_repo

    if tx is not None:
        return policy_repo.history(tx, limit=limit)
    if _is_root():
        with store.get("helper").read.helper() as rtx:
            return policy_repo.history(rtx, limit=limit)
    with store.get("service").read.task("status") as rtx:
        return policy_repo.history(rtx, limit=limit)


def save_policy(
    data: dict,
    *,
    actor_type: str = "cli",
    actor_id: str = "",
    actor_name: str = "",
    reason: str = "policy_update",
    tx: Any = None,
) -> dict:
    """Normalize and append a new enterprise policy version in one PostgreSQL transaction
    (`policy.document` + `source_setting` + `group_rule` + `device_role`).

    `data` must come from `load_policy(apply_break_glass=False)`: while break-glass is on, a policy that turns
    multi-user login or RBAC off where the stored one has it on is refused (it is the overlay, not a choice).
    Without `tx` the last known network policy (network-lkg.xml) is written once the save is committed; with `tx` the
    caller writes it with `remember_network_policy` after its own commit, never before (a rollback must not leave a
    network policy that was never saved)."""
    from .. import store
    from ..store import break_glass
    from ..store.errors import ConstraintViolation
    from ..store.repos import policy as policy_repo
    from .evaluator import phishing_resistant_toggle_problem, root_op_window_problem

    phr_problem = phishing_resistant_toggle_problem(data) or root_op_window_problem(data)
    if phr_problem:
        raise PolicyError(phr_problem)
    pol = _normalize_policy(data)
    doc_bytes = _render_xml(pol)
    doc_text = doc_bytes.decode("utf-8")
    doc_sha = hashlib.sha256(doc_bytes).digest()
    typed_cols, source_settings, group_rules, device_roles = _extract_pg_rows(pol)

    def _run(wtx: Any) -> dict:
        policy_repo.lock_saves(wtx)     # RTA-X0009: before the stored version is read below and appended to
        if break_glass.is_active():
            stored = policy_repo.current(wtx)
            stored_on = set(stored.toggles_on) if stored is not None else set()
            # Why: break-glass overlays multiuser_login/rbac off at read time; saving that overlay back would
            # permanently disable them even after break-glass ends.
            overlaid = [
                k for k in _break_glass.BREAK_GLASS_OVERLAY_KEYS
                if k in stored_on and not pol["toggles"].get(k)
            ]
            if overlaid:
                raise PolicyError(
                    f"break-glass is on, and this save would store its overlay ({', '.join(overlaid)} off) as the "
                    "policy; nothing was saved"
                )
        try:
            policy_repo.append_version(
                wtx,
                document=doc_text,
                document_sha256=doc_sha,
                typed_cols=typed_cols,
                source_settings=source_settings,
                group_rules=group_rules,
                device_roles=device_roles,  # type: ignore[arg-type]
                actor_type=actor_type,  # type: ignore[arg-type]
                actor_id=str(actor_id or ""),
                actor_name=str(actor_name or ""),
                reason=str(reason or "")[:500],
            )
        except ConstraintViolation as exc:
            raise PolicyError(str(exc)) from exc
        return pol

    if tx is not None:
        return _run(tx)
    with store.get("helper").write.helper() as wtx:
        saved = _run(wtx)
    remember_network_policy(saved)
    return saved


def get_toggles(*, tx: Any = None, read: Any = None, apply_break_glass: bool = True) -> dict[str, bool]:
    """Return the current boolean feature toggles (uses `ctx.public_policy()` when `tx is None`, through `read` when a
    process gives its own read handle)."""
    from ..store import break_glass
    from ..store.errors import StoreUnavailable

    if tx is not None:
        try:
            pol = load_policy(tx=tx, apply_break_glass=apply_break_glass)
            return {key: bool(pol["toggles"].get(key, DEFAULTS["toggles"][key])) for key in TOGGLE_KEYS}
        except StoreUnavailable:
            if apply_break_glass and break_glass.is_active():
                return _break_glass._outage_toggles()
            raise
    try:
        pub = public_policy(read=read, apply_break_glass=apply_break_glass)
    except StoreUnavailable:
        if apply_break_glass and break_glass.is_active():
            return _break_glass._outage_toggles()
        raise
    out = {key: (key in pub.toggles_on) for key in TOGGLE_KEYS}
    out["admins_local_only"] = bool(pub.admins_local_only)
    return out
