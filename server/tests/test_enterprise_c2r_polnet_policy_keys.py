"""Storable step-up settings and the delegated key lifetime cap (RG-018, service_accounts.delegated_max_days).

- RG-018: `sessions.manage_step_up_max_age_s`, `step_up.admin_max_age_s` and the per-function step-up entries
  ("<function>[:RW|:RO]" -> aal, max_age_s, min_level) survive normalization, the XML document and the database, so
  `signin.step_up_requirement` applies them. A per-function key that names no function is refused, never dropped.
- `service_accounts.delegated_max_days` (1..3650, default 90) goes through every policy layer: the normalized policy,
  the XML document, the typed column `policy.document.service_accounts_delegated_max_days` and the flat key.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from spoolwarden import config, pairing
from spoolwarden.enterprise import policy, rbac
from spoolwarden.enterprise.auth import policy_eval, signin
from spoolwarden.enterprise.auth.types import Assurance
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import policy as policy_repo


def _user(age_s: int, aal: int = 2):
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_s)
    return SimpleNamespace(type="user", source="local", auth_method="local",
                           assurance=Assurance(amr=("pwd", "otp"), aal=aal, phishing_resistant=False, auth_time=at))


def _stored(data: dict) -> dict:
    """What a save keeps: normalized, rendered to the XML document and read back."""
    return policy._parse_xml(policy._render_xml(policy._normalize_policy(data)))


STEP_UP = {
    "sessions": {"manage_step_up_max_age_s": 60},
    "step_up": {"admin_max_age_s": 120, "spools.inventory:RW": {"aal": 2, "max_age_s": 0, "min_level": 2},
                "printers.control": {"aal": 1, "max_age_s": 300}},
}


# ---------------------------------------------------------------- RG-018


def test_rg018_the_settings_survive_the_document():
    """Before: `_normalize_policy` kept only known keys, so none of these could be stored."""
    pol = _stored(STEP_UP)
    assert pol["sessions"]["manage_step_up_max_age_s"] == 60
    assert pol["step_up"]["admin_max_age_s"] == 120
    assert pol["step_up"]["spools.inventory:RW"] == {"aal": 2, "max_age_s": 0, "min_level": 2}
    assert pol["step_up"]["printers.control"] == {"aal": 1, "max_age_s": 300, "min_level": 0}
    assert pol["step_up"]["directory_exempt"] is False and pol["step_up"]["service_accounts_exempt"] is True


def test_rg018_stored_freshness_and_per_function_step_up_apply():
    """Before: the stored policy carried none of them, so step_up_requirement never asked for freshness."""
    pol = _stored(STEP_UP)
    got = signin.step_up_requirement("enterprise.users", 2, _user(3600), pol)          # manage freshness
    assert got is not None and got["error"] == "step_up_required" and got["max_age_s"] == 120, got
    got = signin.step_up_requirement("enterprise.users", 1, _user(3600), pol)          # a manager-level read
    assert got is not None and got["max_age_s"] == 60, got
    got = signin.step_up_requirement("system.settings", 2, _user(3600), pol)           # an admin-class write
    assert got is not None and got["max_age_s"] == 120, got
    assert signin.step_up_requirement("system.settings", 2, _user(30), pol) is None
    got = signin.step_up_requirement("spools.inventory", 2, _user(10, aal=1), pol)     # per function, RW
    assert got is not None and got["required_aal"] == 2, got
    assert signin.step_up_requirement("spools.inventory", 1, _user(10, aal=1), pol) is None
    got = signin.step_up_requirement("printers.control", 1, _user(3600, aal=1), pol)   # per function, any level
    assert got is not None and got["max_age_s"] == 300, got
    assert signin.step_up_requirement("spools.storage", 2, _user(3600, aal=1), pol) is None


def test_rg018_the_defaults_change_nothing():
    pol = _stored({})
    assert pol["sessions"]["manage_step_up_max_age_s"] == 0 and pol["step_up"]["admin_max_age_s"] == 0
    assert signin.step_up_requirement("enterprise.users", 2, _user(86400, aal=1), pol) is None


@pytest.mark.parametrize("key", ["spools", "nosuch.function", "spools.inventory:NA", "spools.inventory:rw", "x"])
def test_rg018_a_key_that_names_no_function_is_refused(key):
    """Before: an unknown key was dropped without a word, so a step-up asked for silently did not apply."""
    with pytest.raises(policy.PolicyError, match="names no function"):
        policy._normalize_policy({"step_up": {key: {"aal": 2}}})


def test_rg018_values_are_bounded_and_none_removes_an_entry():
    with pytest.raises(policy.PolicyError, match="object"):
        policy._normalize_policy({"step_up": {"spools.inventory": 2}})
    pol = policy._normalize_policy({
        "sessions": {"manage_step_up_max_age_s": 10 ** 9},
        "step_up": {"admin_max_age_s": -5, "spools.inventory": {"aal": 9, "max_age_s": -1, "min_level": 7}},
    })
    assert pol["sessions"]["manage_step_up_max_age_s"] == policy.ROOT_OP_MAX_AGE_LIMIT_S
    assert pol["step_up"]["admin_max_age_s"] == 0
    assert pol["step_up"]["spools.inventory"] == {"aal": 3, "max_age_s": 0, "min_level": 2}
    merged = {**pol, "step_up": {**pol["step_up"], "spools.inventory": None}}
    assert "spools.inventory" not in policy._normalize_policy(merged)["step_up"]
    too_many = {f"{fn}{lvl}": {"aal": 2} for fn in sorted(rbac.ALL_FUNCTIONS) for lvl in ("", ":RW", ":RO")}
    assert len(too_many) > policy.MAX_STEP_UP_FUNCTIONS
    with pytest.raises(policy.PolicyError, match="more than"):
        policy._normalize_policy({"step_up": too_many})


# ---------------------------------------------------------------- service_accounts.delegated_max_days


def test_delegated_max_days_default_bounds_and_document():
    assert policy._normalize_policy({})["service_accounts"]["delegated_max_days"] == 90
    assert _stored({"service_accounts": {"delegated_max_days": 30}})["service_accounts"]["delegated_max_days"] == 30
    assert _stored({"service_accounts": {"delegated_max_days": 0}})["service_accounts"]["delegated_max_days"] == 1
    assert _stored({"service_accounts": {"delegated_max_days": 99999}})["service_accounts"]["delegated_max_days"] == 3650
    assert _stored({"service_accounts": {"delegated_max_days": "x"}})["service_accounts"]["delegated_max_days"] == 90
    typed, *_rest = policy._extract_pg_rows(policy._normalize_policy({"service_accounts": {"delegated_max_days": 45}}))
    assert typed["service_accounts_delegated_max_days"] == 45


# ---------------------------------------------------------------- through the database


@pytest.fixture
def pg_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    return tmp_path


def _current():
    with get_store("helper").read.helper() as tx:
        return policy_repo.current(tx)


def test_rg018_and_delegated_cap_round_trip_through_the_database(pg_env):
    """Before: a save dropped the step-up keys, and there was no delegated cap column or key."""
    assert _current().service_accounts_delegated_max_days == 90
    pol = policy.load_policy(apply_break_glass=False)
    pol["sessions"]["manage_step_up_max_age_s"] = 60
    pol["step_up"].update(STEP_UP["step_up"])
    pol["service_accounts"] = {"delegated_max_days": 30}
    policy.save_policy(pol)
    rec = _current()
    assert rec.service_accounts_delegated_max_days == 30
    assert policy_eval._floor_setting(rec, "delegated_max_days", "service_accounts",
                                      "service_accounts_delegated_max_days", 90) == 30
    loaded = policy.load_policy()
    assert loaded["service_accounts"]["delegated_max_days"] == 30
    assert loaded["sessions"]["manage_step_up_max_age_s"] == 60
    assert loaded["step_up"]["spools.inventory:RW"]["aal"] == 2
    got = signin.step_up_requirement("enterprise.users", 1, _user(3600), loaded)
    assert got is not None and got["max_age_s"] == 60


def test_delegated_cap_column_refuses_out_of_range_rows(pg_env):
    import hashlib

    from spoolwarden.enterprise.store.errors import ConstraintViolation
    typed, settings, rules, roles = policy._extract_pg_rows(policy._normalize_policy({}))
    typed["service_accounts_delegated_max_days"] = 3651
    doc = policy._render_xml(policy._normalize_policy({}))
    with pytest.raises(ConstraintViolation):
        with get_store("helper").write.helper() as tx:
            policy_repo.append_version(tx, document=doc.decode("utf-8"), document_sha256=hashlib.sha256(doc).digest(),
                                       typed_cols=typed, source_settings=settings, group_rules=rules,
                                       device_roles=roles, actor_type="cli", actor_id="", actor_name="", reason="t")
    assert _current().service_accounts_delegated_max_days == 90
