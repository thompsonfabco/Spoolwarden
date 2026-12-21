"""Bring a damaged Enterprise policy back to a known state: `sudo spoolwarden enterprise policy repair`.

The policy table is append-only, so a repair never edits a version: it writes a NEW whole document, as every save
does. That document is the newest earlier version that still reads, or, when none does, the
defaults with the admin IP allow-list on. The allow-list is never left off by the repair itself: the defaults take
the list from `--allow-list`, else from the last known network policy (`network-lkg.xml`), and without either the
repair stops with nothing changed. The toggles of the damaged row (typed columns, which a damaged document text does
not touch, and which the database enforces meanwhile) stay in force on both paths: a restored version keeps its
settings except the toggles, so a repair never turns any toggle (sign-in included) off or on by itself.
"""
from __future__ import annotations

import copy
import ipaddress
import re
from dataclasses import dataclass
from typing import Any

from .schema_table import DEFAULTS, TOGGLE_KEYS, PolicyError, _parse_xml

HISTORY_LIMIT = 200  # how many versions back the repair looks for one that still reads
MAX_VERSION_TRIES = 5  # how many readable versions it tries to save before it falls back to the defaults


class NoAllowList(PolicyError):
    """The defaults need an admin IP allow-list and none is known."""


@dataclass(frozen=True)
class Plan:
    """One whole document the repair can write."""

    source: str  # "version" (an earlier version as it was) or "defaults"
    version: int | None  # the earlier version restored; None for the defaults
    policy: dict  # the document, as `save_policy` takes it


@dataclass(frozen=True)
class Outcome:
    """What a repair did."""

    state: str  # "readable" (nothing to repair, nothing changed) or "repaired"
    source: str = ""  # "version" or "defaults" when repaired
    version: int | None = None  # the earlier version restored, when `source` is "version"
    allowlist: tuple[str, ...] = ()  # the admin IP allow-list the new document holds


def readable(rec: Any) -> bool:
    """Does this stored version hold a document that parses (None and blank do not)?"""
    if rec is None or not str(rec.document).strip():
        return False
    try:
        _parse_xml(rec.document)
    except PolicyError:
        return False
    return True


def parse_allowlist(text: str | None) -> list[str]:
    """The CIDR ranges of `--allow-list` (comma or space separated), refused when one is not a range or matches every
    address (that would be the allow-list off)."""
    out: list[str] = []
    for part in re.split(r"[,\s]+", text or ""):
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError as exc:
            raise PolicyError(f"{part!r} is not an IP range (use CIDR, for example 192.168.1.0/24)") from exc
        if net.prefixlen == 0:
            raise PolicyError(f"{part} matches every address, which would turn the admin IP allow-list off")
        out.append(str(net))
    return out


def _in_force(pol: dict, damaged: Any) -> dict:
    """`pol` with the toggles of the damaged row, the ones in force, in place of its own."""
    if damaged is not None:
        on = set(damaged.toggles_on)
        pol["toggles"].update({key: key in on for key in TOGGLE_KEYS})
        pol["toggles"]["admins_local_only"] = bool(damaged.admins_local_only)
    return pol


def _restored(rec: Any, damaged: Any) -> dict:
    """An earlier version as `save_policy` takes it: its settings, with the toggles in force kept (not its own)."""
    pol = _parse_xml(rec.document)
    if damaged is None:
        pol["toggles"]["admins_local_only"] = bool(rec.admins_local_only)
    return _in_force(pol, damaged)


def _defaults(damaged: Any, allowlist: list[str], lkg: dict | None) -> Plan:
    """The defaults, with the sign-in toggles of the damaged row, the allow-list on and the last known proxies."""
    listed = list(allowlist) or list((lkg or {}).get("admin_allowlist") or [])
    if not listed:
        raise NoAllowList("no admin IP allow-list is known to put in the defaults")
    pol = _in_force(copy.deepcopy(DEFAULTS), damaged)
    if damaged is None and lkg and lkg.get("mtls_enabled"):     # a row's own switch is the one in force
        pol["toggles"]["mtls_enabled"] = True
    pol["network"]["admin_allowlist"] = listed
    if lkg and lkg.get("trusted_proxies"):
        pol["network"]["trusted_proxies"] = list(lkg["trusted_proxies"])
    return Plan("defaults", None, pol)


def plans(current: Any, history: list[Any], allowlist: list[str], lkg: dict | None) -> list[Plan]:
    """The documents to try, best first: the newest earlier versions that read, then the defaults (left out, with
    `NoAllowList` raised after the versions, when no allow-list is known)."""
    out = [Plan("version", rec.version, _restored(rec, current)) for rec in history
           if (current is None or rec.version != current.version) and readable(rec)][:MAX_VERSION_TRIES]
    try:
        out.append(_defaults(current, allowlist, lkg))
    except NoAllowList:
        if not out:
            raise
    return out


def run(*, allowlist: list[str], actor: dict[str, str]) -> Outcome:
    """Repair the stored policy (root: the helper's role). Each document is tried in its own transaction, so one the
    store refuses leaves nothing behind. Raises `NoAllowList` when no version can be restored and no allow-list is
    known for the defaults, `PolicyError` when the store refused every document."""
    from .. import store
    from ..auth import helper_client
    from ..store import network_lkg
    from ..store.errors import ConstraintViolation
    from ..store.repos import policy as policy_repo
    from .store import remember_network_policy, save_policy

    helper_client.require_root("repairing the Enterprise policy")       # the helper's role is root's only
    helper = store.get("helper")
    with helper.write.helper() as tx:
        policy_repo.lock_saves(tx)
        current = policy_repo.current(tx)
        if readable(current):
            return Outcome("readable")
        tries = plans(current, policy_repo.history(tx, limit=HISTORY_LIMIT), allowlist, network_lkg.read())
    refused: list[str] = []     # why the store refused each document tried
    for plan in tries:
        what = f"version {plan.version}" if plan.source == "version" else "defaults"
        try:
            with helper.write.helper() as tx:
                policy_repo.lock_saves(tx)
                if readable(policy_repo.current(tx)):      # repaired meanwhile
                    return Outcome("readable")
                saved = save_policy(plan.policy, tx=tx, actor_type="cli", actor_id=actor.get("id", ""),
                                    actor_name=actor.get("name", ""), reason=f"policy repair: {what}")
                tx.event("enterprise.policy_changed", {"type": "hub", "id": "enterprise", "name": "Enterprise"}, actor,
                         {"setting": "policy", "state": "repaired", "changes": f"restored from {what}"},
                         has_state_change=True)
        except (PolicyError, ConstraintViolation) as exc:
            refused.append(f"{what}: {exc}")
            continue
        remember_network_policy(saved)      # committed: the last known network policy follows
        return Outcome("repaired", plan.source, plan.version, tuple(saved["network"]["admin_allowlist"]))
    if any(plan.source == "defaults" for plan in tries):
        raise PolicyError("the store refused every document tried (" + "; ".join(refused) + ")")
    raise NoAllowList("no earlier version can be restored and no admin IP allow-list is known")
