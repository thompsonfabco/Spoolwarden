"""A drain can be ended, on the command line and through the Hub page, and only when nothing is left open."""
from __future__ import annotations

import json
from uuid import uuid4

import enterprise_seal
import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import cli, config, helper as setup_helper, setup_code
from spoolwarden.cli import context
from spoolwarden.enterprise import policy, rbac, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store import handles
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.helper import ops_system
from spoolwarden.plugins.print_management import admission_anchor, service
from test_enterprise_c2_c_login import ORIGIN, _setup_client
from test_enterprise_c3_fixes import _make_page_and_client, _signed_in
from test_print_management_admission_anchor import host  # noqa: F401
from test_print_management_feature import _cfg
from test_setup_page import CODE
from test_w00_drain_authority import _persisted


@pytest.fixture
def drained(host, pg_store, pg_role_conn, monkeypatch, tmp_path):  # noqa: F811
    """The owner connection of a Hub whose open intake `print-management drain` has closed."""
    owner = pg_role_conn("sw_owner", autocommit=True)
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("SPOOLWARDEN_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(config, "_audit_module_off", lambda cfg: None)
    config.save(dict(_cfg(), **NATIVE))
    with owner.transaction(), owner.cursor() as cur:
        admission_anchor.prepare(cur)
        admission_anchor.open_intake(cur)
    assert cli.main(["print-management", "drain"]) == 0
    return owner


def _draining():
    return config.load_raw()["print_management"]["draining"]


def _intake(owner):
    return owner.execute("SELECT admission_open FROM production.control").fetchone()[0]


def _command(capsys, *args):
    capsys.readouterr()
    code = cli.main(["print-management", *args])
    seen = capsys.readouterr()
    return code, seen.out + seen.err


def test_every_draining_message_names_the_word_and_the_word_ends_it(drained, capsys):
    code, text = _command(capsys, "status")
    assert code == 0 and json.loads(text)["end_drain"] == service.END_DRAIN_COMMAND
    code, text = _command(capsys, "admission-anchor", "--open-intake")
    assert code == 1 and service.END_DRAIN_COMMAND in text and not _intake(drained)
    code, text = _command(capsys, "drain")
    assert code == 0 and service.END_DRAIN_COMMAND in text

    code, text = _command(capsys, "end-drain")
    assert code == 0 and "intake stays closed" in text
    assert not _draining() and not _intake(drained)          # ending never opens intake
    assert config.print_management_activation() == service.policy_record(config.load())
    assert "end_drain" not in json.loads(_command(capsys, "status")[1])
    assert _command(capsys, "end-drain") == (0, "Print management is not draining.\n")
    assert _command(capsys, "admission-anchor", "--open-intake")[0] == 0 and _intake(drained)


@pytest.mark.parametrize("left", ["work", "intake"])
def test_the_drain_stays_while_something_is_left(drained, capsys, left):
    if left == "work":
        drained.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision) "
                        "VALUES ('fixture','owner',0,1)")
        drained.execute("INSERT INTO production.work_guard VALUES (%s,'fixture','active')", (uuid4(),))
    else:
        drained.execute("UPDATE production.control SET admission_open=true")
    before = _persisted()
    code, text = _command(capsys, "end-drain")
    assert code == 1 and "cannot be ended yet" in text and _persisted() == before


def test_a_recovery_hold_can_be_cleared_while_draining_and_then_the_drain_ends(drained, capsys):
    drained.execute("UPDATE production.control SET recovery_hold=true")
    code, text = _command(capsys, "end-drain")
    assert code == 1 and "recovery hold" in text and _draining()
    assert _command(capsys, "admission-anchor", "--clear-recovery-hold", "--evidence", "checked")[0] == 0
    assert _command(capsys, "end-drain")[0] == 0 and not _draining()


def test_a_switched_off_module_keeps_its_drain_until_it_is_on_again(drained, capsys):
    on = config.load()
    off = {**on, "modules": {**on["modules"], "print_management": False}}
    config.save(off)
    code, text = _command(capsys, "end-drain")
    assert code == 1 and "switched off" in text and _draining()
    config.save(on)
    assert _draining() and _command(capsys, "end-drain")[0] == 0 and not _draining()


def test_the_hub_page_ends_the_drain(drained, monkeypatch):
    starts = []
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", lambda **kw: starts.append(kw))
    monkeypatch.setattr(ops_system, "_emit_settings_changed", lambda **kw: None)
    setup_code.write(CODE)
    with _setup_client() as client:
        def end():
            return client.post("/setup/api/print-management/end-drain", headers=ORIGIN, json={"code": CODE})

        drained.execute("UPDATE production.control SET admission_open=true")
        refused = end()
        assert refused.status_code == 409 and refused.json()["code"] == "print_end_drain_pending" and _draining()
        with monkeypatch.context() as outage:
            def offline(self):
                raise StoreUnavailable("offline")

            outage.setattr(handles.ReadHandle, "production_drain_clear", offline)
            unknown = end()
            assert unknown.status_code == 409 and unknown.json()["code"] == "print_end_drain_unknown"
        drained.execute("UPDATE production.control SET admission_open=false")
        done = end()
        assert done.status_code == 200 and done.json()["changed"] and not _draining() and not _intake(drained)
        assert end().json()["changed"] is False and not starts


def test_an_observing_hub_clears_its_hold_and_ends_its_drain(drained, capsys):
    config.save(dict(config.load(), print_management={"profile": "observe_only", "draining": True}))
    drained.execute("UPDATE production.control SET recovery_hold=true")
    code, text = _command(capsys, "end-drain")
    assert code == 1 and "--clear-recovery-hold" in text and _draining()
    assert _command(capsys, "admission-anchor", "--clear-recovery-hold", "--evidence", "checked")[0] == 0
    code, text = _command(capsys, "end-drain")
    assert code == 0 and "only observes" in text and "--open-intake" not in text
    assert not _draining() and not _intake(drained)


@pytest.mark.parametrize("answer, words", [("pending", "cannot be ended yet"), ("unknown", "could not be asked")])
def test_a_refusal_inside_the_save_keeps_its_explanation(drained, monkeypatch, capsys, answer, words):
    asked = []  # one entry per question to the database: the first is the check, the second the save's

    def clear_once(self):
        asked.append(True)
        if len(asked) == 1:
            return True
        if answer == "unknown":
            raise StoreUnavailable("offline")
        return False

    monkeypatch.setattr(handles.ReadHandle, "production_drain_clear", clear_once)
    before = _persisted()
    code, text = _command(capsys, "end-drain")
    assert len(asked) == 2 and code == 1 and words in text and _persisted() == before


@pytest.mark.parametrize("right, status", [("system.features", 200), ("system.settings", 403)])
def test_the_page_route_asks_for_the_features_right(drained, monkeypatch, right, status):
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system, "_emit_settings_changed", lambda **kw: None)
    monkeypatch.setattr(sessions, "_RATE_LIMIT_BUCKETS", {})
    enterprise_seal.fast_scrypt(monkeypatch)
    setup_code.write(CODE)
    rules = policy.load_policy()
    rules["toggles"].update(multiuser_login=True, rbac=True, local_accounts=True, mfa_require_all_local=False,
                            setup_code_fallback=False)
    policy.save_policy(rules)
    rbac.create_role("drainer", "Drainer", sections={},
                     functions={right: rbac.RW, "production.jobs.view": rbac.RO})
    user = users.create_user("drainer", "drainer", password="correct horse battery staple 7")
    enterprise_seal.enrol_totp(user["id"])
    helper_client.set_transport(setup_helper.handle)
    try:
        _, client = _make_page_and_client()
        _signed_in(client, user, mfa_satisfied=True, seal=True)
        reply = client.post("/setup/api/print-management/end-drain", headers=ORIGIN, json={"code": CODE})
    finally:
        helper_client.set_transport(None)
    assert reply.status_code == status, reply.text
    assert _draining() is (status != 200)
