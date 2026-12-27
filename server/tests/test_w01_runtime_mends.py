"""Small faults the runs on installed Hubs found: what a refusal, the watcher and a PC's output say."""
from __future__ import annotations

import asyncio
import copy
import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import modules, watch
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.plugins.print_management import service


def test_a_refusal_for_open_work_names_the_next_step(monkeypatch):
    before = {"modules": {"server": True, "enterprise": True, "print_management": True},
              "print_management": {"draining": True}}
    after = copy.deepcopy(before)
    after["modules"]["print_management"] = False
    monkeypatch.setattr(service, "_store_reader", lambda: type("R", (), {"production_drain_clear": lambda self: False})())
    with pytest.raises(modules.DrainError) as refused:
        service.validate_transition(before, after)
    assert "under Production" in str(refused.value) and "sudo spoolwarden print-management drain" in str(refused.value)


def test_the_watcher_says_once_that_the_database_is_away(caplog):
    def away():
        raise StoreUnavailable("no database", reason="unreachable")
    paused: dict = {}
    with caplog.at_level("INFO", logger=watch.log.name):
        assert watch._attempt(paused, "production ingest", away) is None
        assert watch._attempt(paused, "production ingest", away) is None
        assert watch._attempt(paused, "production ingest", lambda: 7) == 7
    said = [r.getMessage() for r in caplog.records]
    assert said == ["watcher: production ingest paused (unreachable): the database cannot be reached",
                    "watcher: production ingest resumed"]
    assert not any(r.exc_info for r in caplog.records)


@pytest.mark.parametrize("cookies, accept, banner, hint", [
    ({"spoolwarden_lang": "de"}, "en", "Die Enterprise-Datenbank", "Root-Terminal"),
    ({}, "ru-RU,ru;q=0.9", "База данных", "терминал"),
    ({}, "en-US", "Enterprise database is unavailable.", "root terminal"),
])
def test_an_outage_page_speaks_the_browsers_language(monkeypatch, cookies, accept, banner, hint):
    from types import SimpleNamespace

    from spoolwarden import enterprise
    from spoolwarden.setup_page import auth_gate

    monkeypatch.setattr(enterprise, "auth_enabled", lambda: True)
    request = SimpleNamespace(cookies=cookies, headers={"accept-language": accept})
    said = auth_gate.db_unavailable_page_text(None, request)
    assert banner in said and hint in said and "enterprise create-admin <username>" in said and "{command}" not in said


def test_an_outage_page_comes_back_by_itself():
    from types import SimpleNamespace

    from spoolwarden.setup_page import auth_gate

    request = SimpleNamespace(cookies={}, headers={"accept": "text/html"}, url=SimpleNamespace(query=""))
    page = auth_gate.db_unavailable_reply(request, page=True)
    assert page.status_code == 503 and b"http-equiv=refresh content='15;url=?'" in page.body


STATIC = Path(__file__).resolve().parents[1] / "spoolwarden" / "web" / "static"  # the phone web app's scripts
SAID = r"""
const SW = { HubError: class extends Error {}, t: (k) => k };
const entDbBannerText = (m) => "away: " + m;
%s
%s
const e = Object.assign(new SW.HubError("x"), { status: 503, data: { error: "ent_db_unavailable" }, text: () => "down" });
console.log(said(e).text(""));
"""  # SAID: node script around the alerts panel's wording of an outage


def test_the_alerts_panel_words_an_outage_without_calling_itself(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    core = (STATIC / "app-core.js").read_text(encoding="utf-8")
    says = re.sub(r"^export ", "", core[core.index("export function reauthAtIdp(e) {"):core.index("export function ssoErrorNotice()")], flags=re.M)
    said = re.search(r"^  const said = .*$", (STATIC / "printers.js").read_text(encoding="utf-8"), re.M).group(0)
    (tmp_path / "said.js").write_text(SAID % (says, said), encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "said.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0 and run.stdout.strip() == "away: down", run.stderr[-500:]


@pytest.mark.parametrize("route", ["events_route", "mjpeg"])
def test_the_phones_live_streams_end_with_the_sign_in(monkeypatch, route):
    from types import SimpleNamespace

    from spoolwarden.bridge import camera
    from spoolwarden.web import printers_app

    signed_in = [True]

    async def connected():
        return False

    class Endless(io.RawIOBase):
        def readable(self):
            return True

        def read(self, size=-1):
            return b"picture"

    kit = SimpleNamespace(raw=lambda path: (200, "multipart", Endless()))
    pa = printers_app.PrintersApp(SimpleNamespace(_session_user=lambda request: {"id": "u"} if signed_in[0] else None), kit)
    pa.poll = 0.01
    monkeypatch.setattr(pa, "snapshot", lambda serial: {})
    monkeypatch.setattr(pa, "_serial", lambda request: "P1")
    monkeypatch.setattr(camera, "STILL_SECONDS", 0.05)
    request = SimpleNamespace(state=SimpleNamespace(user={"id": "u"}), is_disconnected=connected)

    async def run():
        body = (await getattr(pa, route)(request)).body_iterator

        async def read():
            async for _ in body:
                signed_in[0] = False
                await asyncio.sleep(0.01)
        await asyncio.wait_for(read(), 5)
    asyncio.run(run())


@pytest.mark.parametrize("route", ["events_route", "mjpeg"])
def test_the_phones_live_streams_outlast_a_check_nothing_answers(monkeypatch, route):
    from types import SimpleNamespace

    from spoolwarden.bridge import camera
    from spoolwarden.web import printers_app

    away = StoreUnavailable("no database", reason="unreachable")
    answers = [away, away, away, {"id": "u"}, None]  # what each check finds: the database away, back, then signed out
    asked = []

    def session_user(request):
        asked.append(1)
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def connected():
        return False

    class Endless(io.RawIOBase):
        def readable(self):
            return True

        def read(self, size=-1):
            return b"picture"

    kit = SimpleNamespace(raw=lambda path: (200, "multipart", Endless()))
    pa = printers_app.PrintersApp(SimpleNamespace(_session_user=session_user), kit)
    pa.poll = 0.01
    monkeypatch.setattr(pa, "snapshot", lambda serial: {})
    monkeypatch.setattr(pa, "_serial", lambda request: "P1")
    monkeypatch.setattr(camera, "STILL_SECONDS", 0.05)
    request = SimpleNamespace(state=SimpleNamespace(user={"id": "u"}), is_disconnected=connected)

    async def run():
        body = (await getattr(pa, route)(request)).body_iterator

        async def read():
            async for _ in body:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(read(), 5)
    asyncio.run(run())
    assert len(asked) == len(answers)
