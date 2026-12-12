"""Server wave 2, auth group: switching the Enterprise module off gives no SIEM notice from the page, before the helper
has authorised the change (RTA-X0022)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from spoolwarden import config
from spoolwarden.enterprise import siem
from spoolwarden.setup_page import Refused, SetupPage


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


def _switch_off(page, monkeypatch):
    notices = []   # the notices the page gave itself
    monkeypatch.setattr(config, "load", lambda: {"modules": {"enterprise": True, "server": True}})
    monkeypatch.setattr(siem, "notice_module_change", lambda before, after: notices.append((before, after)))
    body = {"name": "enterprise", "on": False, "code": "123456"}
    try:
        asyncio.run(SetupPage.module(page, SimpleNamespace(), body))
    except Refused:
        pass
    return notices


def test_a_refused_disable_gives_no_notice(monkeypatch):
    page = _Page(Refused(403, "setup code is wrong"))
    assert _switch_off(page, monkeypatch) == []
    assert page.helper_calls and page.helper_calls[0]["op"] == "module"


def test_an_accepted_disable_gives_no_notice_from_the_page(monkeypatch):
    """The helper's save gives the one notice (config._audit_module_off); the page adds none."""
    page = _Page({"changed": True, "notes": []})
    assert _switch_off(page, monkeypatch) == []
