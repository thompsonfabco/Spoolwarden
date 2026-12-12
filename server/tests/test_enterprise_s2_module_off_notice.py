"""Server wave 2, auth group: switching the Enterprise module off gives one SIEM notice, from the page after the helper
accepted and saved the change, never before and never for a refused one (RTA-X0022). The helper has no network."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from spoolwarden import config
from spoolwarden.enterprise import siem
from spoolwarden.setup_page import Refused, SetupPage

STATE = {"module": True, "policy": {"siem": {"syslog_host": "203.0.113.20"}}}   # the audit state before the change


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


def _switch(page, monkeypatch, name="enterprise", on=False):
    notices = []   # the states the page handed to the notice
    monkeypatch.setattr(siem, "audit_state", lambda cfg=None: STATE)
    monkeypatch.setattr(siem, "notice_module_switched_off", lambda before: notices.append(before))
    try:
        asyncio.run(SetupPage.module(page, SimpleNamespace(), {"name": name, "on": on, "code": "123456"}))
    except Refused:
        pass
    return notices


def test_a_refused_disable_gives_no_notice(monkeypatch):
    page = _Page(Refused(403, "setup code is wrong"))
    assert _switch(page, monkeypatch) == []
    assert page.helper_calls and page.helper_calls[0]["op"] == "module"


def test_an_unchanged_disable_gives_no_notice(monkeypatch):
    assert _switch(_Page({"changed": False, "notes": []}), monkeypatch) == []


def test_an_accepted_disable_gives_one_notice_after_the_helper(monkeypatch):
    assert _switch(_Page({"changed": True, "notes": []}), monkeypatch) == [STATE]


def test_another_module_gives_no_notice(monkeypatch):
    assert _switch(_Page({"changed": True, "notes": []}), monkeypatch, name="web") == []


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
