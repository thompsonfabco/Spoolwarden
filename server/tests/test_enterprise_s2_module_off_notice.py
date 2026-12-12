"""Server wave 2, auth group: switching the Enterprise module off gives one SIEM notice, from the page after the helper
accepted and saved the change, never before and never for a refused one (RTA-X0022). The helper has no network."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from spoolwarden import config
from spoolwarden.enterprise import siem
from spoolwarden.setup_page import Refused, SetupPage

STATE = {"module": True, "policy": {"toggles": {"siem_forwarding": True}, "siem": {"syslog_host": "203.0.113.20"}}}   # before the change
AFTER_OFF = {"module": False, "policy": {}}   # the audit state once the switch-off is saved


class _Page:
    """The part of the page `module` uses; the helper answers as the test says."""

    def __init__(self, answer):
        self.answer = answer   # a reply dict, or an exception the helper raises
        self.helper_calls = []

    async def _helper(self, req):
        self.helper_calls.append(req)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def audit(self, *_a, **_k):
        return None


def _switch(page, monkeypatch, *, saved, name="enterprise", on=False):
    """Run the page's module call; `saved`: the audit state after the helper (the module off means the save went in).
    Returns the notices that were given (the real notice function decides)."""
    from spoolwarden.enterprise.siem import pump
    monkeypatch.setattr(siem, "audit_state", lambda cfg=None: STATE)                              # taken before
    monkeypatch.setattr(pump, "audit_state", lambda cfg=None: AFTER_OFF if saved else STATE)      # read by the notice
    given = []   # (setting, target) of each notice
    monkeypatch.setattr(pump, "notice", lambda setting, state, changes, **kw: given.append((setting, kw["to"])) or {})
    try:
        asyncio.run(SetupPage.module(page, SimpleNamespace(), {"name": name, "on": on, "code": "123456"}))
    except Refused:
        pass
    return given


def test_a_refused_disable_gives_no_notice(monkeypatch):
    page = _Page(Refused(403, "setup code is wrong"))
    assert _switch(page, monkeypatch, saved=False) == []
    assert page.helper_calls and page.helper_calls[0]["op"] == "module"


def test_an_unchanged_disable_gives_no_notice(monkeypatch):
    assert _switch(_Page({"changed": False, "notes": []}), monkeypatch, saved=False) == []


def test_an_accepted_disable_gives_one_notice_after_the_helper(monkeypatch):
    got = _switch(_Page({"changed": True, "notes": []}), monkeypatch, saved=True)
    assert got == [("enterprise_module", {"syslog_host": "203.0.113.20"})]


def test_a_saved_disable_whose_apply_job_fails_still_gives_one_notice(monkeypatch):
    """The helper saved the change, then answered 500 (code saved_not_applied) because the apply job did not start."""
    page = _Page(Refused(500, "saved, but the apply did not start; run at the Hub: sudo spoolwarden features apply",
                         code="saved_not_applied"))
    got = _switch(page, monkeypatch, saved=True)
    assert got == [("enterprise_module", {"syslog_host": "203.0.113.20"})]


def test_any_other_error_gives_no_notice_even_if_the_module_reads_off(monkeypatch):
    """Another admin's call may have switched it off: an error of this call is not a save by this call."""
    for err in (Refused(500, "something else broke"), Refused(409, "busy", code="saved_not_applied"),
                Refused(500, "saved, but the apply did not start")):
        assert _switch(_Page(err), monkeypatch, saved=True) == [], err


def test_a_second_call_that_finds_the_module_off_gives_none(monkeypatch):
    assert _switch(_Page({"changed": False, "notes": []}), monkeypatch, saved=True) == []


def test_two_calls_one_after_the_other_give_one_notice_in_total(monkeypatch):
    first = _switch(_Page({"changed": True, "notes": []}), monkeypatch, saved=True)
    second = _switch(_Page({"changed": False, "notes": []}), monkeypatch, saved=True)
    assert len(first) + len(second) == 1


def test_the_helper_job_start_failure_carries_the_saved_code(monkeypatch):
    from spoolwarden.helper import _jobs
    from spoolwarden.helper.protocol import Refused as HelperRefused
    monkeypatch.setattr(_jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(_jobs, "_incomplete", lambda text: None)
    monkeypatch.setattr(_jobs.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stderr="no"))
    try:
        _jobs._start_apply(checked=True)
    except HelperRefused as e:
        assert e.status == 500 and e.extra["code"] == _jobs.SAVED_NOT_APPLIED
    else:
        raise AssertionError("no refusal")


def test_another_module_gives_no_notice(monkeypatch):
    assert _switch(_Page({"changed": True, "notes": []}), monkeypatch, saved=True, name="web") == []


def test_the_helper_marks_the_switch_off_so_its_save_gives_no_notice(monkeypatch):
    from spoolwarden.helper import ops_system
    seen = []   # the mark while config.save ran
    monkeypatch.setattr(config, "save", lambda cfg, **kw: seen.append(config.MODULE_NOTICE_BY_PAGE.get()))
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True, "server": True}})
    monkeypatch.setattr(ops_system, "_plan_error", lambda cfg: None, raising=False)
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", lambda **kw: None)
    monkeypatch.setattr(ops_system, "_emit_settings_changed", lambda **kw: None)
    from spoolwarden import cli
    monkeypatch.setattr(cli, "_apply_selection", lambda cfg, chosen, ask=None: None)
    ops_system._module({"name": "enterprise", "on": False})
    assert seen == [True] and config.MODULE_NOTICE_BY_PAGE.get() is False
