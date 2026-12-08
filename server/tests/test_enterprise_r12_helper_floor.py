"""The one assurance-floor rule in Python (`policy_eval.floor_ok`) against the shared vectors, the policy layouts it
reads, and the helper's recent-proof window list for the update jobs (no database)."""
from __future__ import annotations

import ast
from pathlib import Path

import floor_vectors
import pytest

from spoolwarden import helper
from spoolwarden.enterprise.auth import policy_eval
from spoolwarden.helper import _access_floors, tx as helper_tx


def _principal(row: dict) -> dict:
    return {"kind": row["kind"], "aal": row["aal"], "directory": row["ldap"]}


def _policy(p: dict) -> dict:
    """A row's policy as the normalized document carries it (sessions and step_up sections)."""
    return {
        "sessions": {k: p[k] for k in ("manager_min_aal", "auditor_min_aal", "admin_min_aal")},
        "step_up": {"directory_exempt": p["directory_exempt"], "service_accounts_exempt": p["sa_exempt"]},
    }


def _flat(p: dict) -> dict:
    """The same policy as the typed policy row names it (flat keys)."""
    return {
        "manager_min_aal": p["manager_min_aal"], "auditor_min_aal": p["auditor_min_aal"],
        "admin_min_aal": p["admin_min_aal"], "step_up_directory_exempt": p["directory_exempt"],
        "step_up_service_accounts_exempt": p["sa_exempt"],
    }


@pytest.mark.parametrize("row", floor_vectors.VECTORS, ids=lambda r: f"{r['kind']}-{r['floor']}-{r['expected']}")
def test_w04_floor_ok_gives_every_shared_vector(row):
    for pol in (_policy(row["policy"]), _flat(row["policy"])):
        got = policy_eval.floor_ok(_principal(row), row["floor"], pol, target_admin=row["target_admin"])
        assert got is row["expected"], (row, pol)


def test_w04_service_accounts_are_exempt_when_the_policy_does_not_name_the_switch():
    pol = {"sessions": {"admin_min_aal": 3}, "step_up": {"directory_exempt": False}}
    assert policy_eval.floor_ok({"kind": "service_account", "aal": 1}, "admin_function", pol) is True
    pol["step_up"]["service_accounts_exempt"] = False
    assert policy_eval.floor_ok({"kind": "service_account", "aal": 1}, "admin_function", pol) is False


def test_w04_an_unknown_floor_or_kind_and_a_plain_setup_code_fail_closed():
    pol = {"sessions": {"admin_min_aal": 1, "manager_min_aal": 1}}
    assert policy_eval.floor_ok({"kind": "user", "aal": 3}, "everything", pol) is False
    assert policy_eval.floor_ok({"kind": "robot", "aal": 3}, "manager", pol) is False
    assert policy_eval.floor_ok({"kind": "setup_code", "aal": 1}, "manager", pol) is False
    assert policy_eval.floor_ok({"kind": "setup_code", "admin_level": True}, "admin_function", pol) is True


def test_w04_a_session_principal_is_read_by_its_auth_method():
    pol = {"sessions": {"admin_min_aal": 2}, "step_up": {"directory_exempt": True}}
    assert policy_eval.floor_ok({"kind": "user", "aal": 1, "auth_method": "ldap"}, "admin", pol) is True
    assert policy_eval.floor_ok({"kind": "user", "aal": 1, "auth_method": "oidc"}, "admin", pol) is False


def test_w04_the_helper_has_no_floor_comparison_of_its_own():
    """Static: in spoolwarden/helper/*.py no comparison reads a policy floor (`*_min_aal`, a `floor` or the
    caller's aal); the floors are `policy_eval.floor_ok`'s."""
    offenders = []
    attrs: set[str] = set()
    for path in sorted(Path(helper.__file__).parent.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                attrs.add(node.attr)
            if not isinstance(node, ast.Compare):
                continue
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            consts = {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            if {"caller_aal", "floor"} & names or any("min_aal" in c for c in consts):
                offenders.append((path.name, node.lineno))
    assert offenders == [], offenders
    assert "floor_ok" in attrs


@pytest.mark.parametrize("name", ["update", "rollback"])
def test_w05_the_update_jobs_are_in_the_recent_proof_window(name):
    assert _access_floors._needs_fresh_proof("job", {"name": name}) is True


@pytest.mark.parametrize("op, req", [
    ("setting", {}), ("general", {}), ("general_group", {}), ("report_open", {}),
    ("job", {"name": "report"}), ("job", {"name": "backup"}), ("job", {"name": "library_update"}),
])
def test_w05_settings_other_jobs_and_report_download_stay_outside_the_window(op, req):
    assert _access_floors._needs_fresh_proof(op, dict(req)) is False


def test_w14_the_builtin_administrator_docstring_names_the_design_section():
    doc = helper_tx._is_builtin_administrator.__doc__ or ""
    assert "boundary operations listed in the design, section 8.6" in " ".join(doc.split())
