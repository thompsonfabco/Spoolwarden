"""Shared test vectors for the one assurance-floor rule (consolidated ruling, W-04).

The SQL implementation (`ctx._floor_ok_p`) and the Python implementation (`policy_eval.floor_ok`) must both
give `expected` for every row. Each implementation's test loads this table and maps the row onto its own inputs.

Row fields:
- kind: "user", "service_account", "device", "setup_code_admin" (a setup-code context with admin_level), "task".
- aal: the session's assurance level (users; ignored for the other kinds).
- ldap: True when the user's session signed in through the LDAP directory provider.
- floor: which floor the operation is measured against:
    "none"            self and member reads and writes;
    "manager"         manager-level reads of other accounts' rows;
    "auditor"         auditor-level reads;
    "admin"           administrator-level reads (v_admin);
    "manage"          writes that change another account (may_manage): manager_min_aal, or admin_min_aal
                      when target_admin;
    "admin_function"  writes that need RW on an admin-class function, every helper op on the boundary
                      lists, connector approval: admin_min_aal.
- target_admin: the target account's role is admin-class (only read for floor "manage").
- policy: manager_min_aal, auditor_min_aal, admin_min_aal, directory_exempt (step_up.directory_exempt),
  sa_exempt (step_up.service_accounts_exempt, default True).
- expected: True when the floor is met.

Devices never reach manager, auditor or administrator level (RF-043); the rule treats any floor other than
"none" as not met for a device, so a caller that asks fails closed.
"""
from __future__ import annotations

_P = {"manager_min_aal": 1, "auditor_min_aal": 1, "admin_min_aal": 1, "directory_exempt": False, "sa_exempt": True}


def _p(**over):
    out = dict(_P)
    out.update(over)
    return out


VECTORS: list[dict] = [
    # no floor: everyone passes
    {"kind": "user", "aal": 1, "ldap": False, "floor": "none", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": True},
    {"kind": "device", "aal": 1, "ldap": False, "floor": "none", "target_admin": False, "policy": _p(), "expected": True},
    # user against each floor
    {"kind": "user", "aal": 1, "ldap": False, "floor": "manager", "target_admin": False, "policy": _p(manager_min_aal=2), "expected": False},
    {"kind": "user", "aal": 2, "ldap": False, "floor": "manager", "target_admin": False, "policy": _p(manager_min_aal=2), "expected": True},
    {"kind": "user", "aal": 1, "ldap": False, "floor": "auditor", "target_admin": False, "policy": _p(auditor_min_aal=2), "expected": False},
    {"kind": "user", "aal": 2, "ldap": False, "floor": "auditor", "target_admin": False, "policy": _p(auditor_min_aal=2), "expected": True},
    {"kind": "user", "aal": 2, "ldap": False, "floor": "admin", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": False},
    {"kind": "user", "aal": 3, "ldap": False, "floor": "admin", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": True},
    # writes on another account: the target's class picks the floor
    {"kind": "user", "aal": 2, "ldap": False, "floor": "manage", "target_admin": False, "policy": _p(manager_min_aal=2, admin_min_aal=3), "expected": True},
    {"kind": "user", "aal": 2, "ldap": False, "floor": "manage", "target_admin": True, "policy": _p(manager_min_aal=2, admin_min_aal=3), "expected": False},
    {"kind": "user", "aal": 3, "ldap": False, "floor": "manage", "target_admin": True, "policy": _p(manager_min_aal=2, admin_min_aal=3), "expected": True},
    # admin-class function writes and boundary ops: admin_min_aal, whatever the target
    {"kind": "user", "aal": 2, "ldap": False, "floor": "admin_function", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": False},
    {"kind": "user", "aal": 3, "ldap": False, "floor": "admin_function", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": True},
    # LDAP: the exemption meets every floor, the same in every layer; without it LDAP is aal 1
    {"kind": "user", "aal": 1, "ldap": True, "floor": "manage", "target_admin": True, "policy": _p(admin_min_aal=2, directory_exempt=True), "expected": True},
    {"kind": "user", "aal": 1, "ldap": True, "floor": "admin", "target_admin": False, "policy": _p(admin_min_aal=2, directory_exempt=True), "expected": True},
    {"kind": "user", "aal": 1, "ldap": True, "floor": "manager", "target_admin": False, "policy": _p(manager_min_aal=2, directory_exempt=False), "expected": False},
    # service accounts: exempt by default; with the switch off they count as aal 1
    {"kind": "service_account", "aal": 1, "ldap": False, "floor": "admin_function", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": True},
    {"kind": "service_account", "aal": 1, "ldap": False, "floor": "auditor", "target_admin": False, "policy": _p(auditor_min_aal=2, sa_exempt=False), "expected": False},
    {"kind": "service_account", "aal": 1, "ldap": False, "floor": "manager", "target_admin": False, "policy": _p(manager_min_aal=1, sa_exempt=False), "expected": True},
    # devices never reach the higher levels
    {"kind": "device", "aal": 1, "ldap": False, "floor": "manager", "target_admin": False, "policy": _p(), "expected": False},
    {"kind": "device", "aal": 1, "ldap": False, "floor": "auditor", "target_admin": False, "policy": _p(), "expected": False},
    # a setup-code context with admin_level meets every floor; tasks are not subject
    {"kind": "setup_code_admin", "aal": 1, "ldap": False, "floor": "admin_function", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": True},
    {"kind": "task", "aal": 1, "ldap": False, "floor": "admin", "target_admin": False, "policy": _p(admin_min_aal=3), "expected": True},
]
