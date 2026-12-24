"""A stopped move and a busy database are told the same on the web pages, the command line and the console menu."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.responses import JSONResponse
from test_w01_t06_3 import posix_only
from test_w01_t09_1 import rec  # noqa: F401 - rec is a fixture
from test_w01_t09_1_pages import CONSOLE_OPEN, TEXTS, _drive
from test_w01_t09_1_pages import answers, app, client, env, helper, hub, hub_app  # noqa: F401 - the setup page's fixtures

from spoolwarden import cli, datastore_mode as dm, datastore_status as ds, output, readiness, status
from spoolwarden.api import middleware
from spoolwarden.apply import executor
from spoolwarden.cli import cmd_datastore, config_menu
from spoolwarden.enterprise.store.errors import StoreBusy

PG = dict(cutover_id="a" * 32)    # the record of a Hub on PostgreSQL
WAIT = dm.ACTIONS["migrating"]      # what only a move that really runs is told
WAYS = {                            # how the move stopped -> the action id of the way on
    "plain": ds.STOPPED, "abandon": f"{ds.STOPPED}.abandon", "resume": f"{ds.STOPPED}.resume"}


def _stop(rec, way: str) -> str:
    """A move that stopped this way; gives the action that ends it."""
    if way == "resume":
        rec(dm.ENTERPRISE_PG, **PG)
        ds.publish("activate", run="a" * 8)
    else:
        rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
        ds.publish("abandoning" if way == "abandon" else "import", run="a" * 8)
    return ds.ACTIONS[WAYS[way]]


def _refused() -> dm.DatastoreRefused:
    return dm.DatastoreRefused("migrating", "a store", mode=dm.MIGRATING)


def _row_value(monkeypatch) -> str:
    """The console menu's row of a setting that the database mode refuses."""
    menu = object.__new__(config_menu._ConfigMenu)
    menu.staged = {}

    def refuse(_item):
        raise _refused()

    monkeypatch.setattr(menu, "is_set", refuse, raising=False)
    return menu.row_value(SimpleNamespace(kind="secret", id="apikey"))


def _told(monkeypatch, capsys) -> dict[str, str]:
    """What each place of the command line and the console menu says of one refusal."""
    output.reset()
    cli._datastore_error(_refused())
    return {"command": " ".join(capsys.readouterr().err.split()), "menu": _row_value(monkeypatch),
            "status row": status._refusal_row(_refused(), "a.key").fix}


@posix_only
@pytest.mark.parametrize("way", sorted(WAYS))
def test_a_stopped_move_names_the_command_that_ends_it(rec, monkeypatch, capsys, way):
    action = _stop(rec, way)
    said = _told(monkeypatch, capsys)
    for place, text in said.items():
        assert action in text and WAIT not in text, place
    assert ds.REASONS[ds.STOPPED] in said["command"] and ds.REASONS[ds.STOPPED] in said["menu"]


@posix_only
@pytest.mark.parametrize("way", sorted(WAYS))
@pytest.mark.parametrize("argv", [["status"], ["status", "--json"], ["config", "show"], ["config", "show", "--json"]])
def test_no_command_says_wait_of_a_stopped_move(rec, monkeypatch, capsys, way, argv):
    _stop(rec, way)
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    cli.main(argv)
    out, err = capsys.readouterr()
    assert WAIT not in " ".join((out + err).split())


@posix_only
def test_a_move_that_runs_still_says_wait(rec, monkeypatch, capsys):
    rec(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
    with ds.running():
        ds.publish("import", run="a" * 8)
        for place, text in _told(monkeypatch, capsys).items():
            assert WAIT in text and "datastore migrate" not in text, place


BUSY = "answered 503 pool_exhausted"                    # the Hub's answer while every connection is taken
SILENT = "does not answer (TimeoutError)"               # no answer at all


@posix_only
@pytest.mark.parametrize("ready, info, busy", [
    ("", BUSY, True), (SILENT, BUSY, True), (SILENT, SILENT, False), ("", "", False)])
def test_datastore_show_tells_busy_from_silent(rec, monkeypatch, capsys, ready, info, busy):
    rec(dm.ENTERPRISE_PG, **PG)
    monkeypatch.setattr(executor, "https_local_refusal",
                        lambda url, **_kw: f"{url} {said}" if (said := ready if url.endswith("ready") else info) else "")
    code = cmd_datastore._handle_show(SimpleNamespace())
    out = capsys.readouterr().out
    assert ("busy: Enterprise database is busy. Try again.\nfix: try again in a moment" in out) == busy
    assert (ds.REASONS[ds.UNANSWERED] in out) == (ready == SILENT and not busy)
    assert code == (1 if busy or ready else 0)


def _status_answer(monkeypatch, sign_in) -> dict:
    """The status route's answer around a sign-in of the test's own, with a readiness check that gets through."""
    monkeypatch.setattr(readiness, "probe", lambda: {"ready": True})
    monkeypatch.setattr(middleware, "_status_lookups", ds.Lookups())
    reply = asyncio.run(middleware._status_answer(SimpleNamespace(state=SimpleNamespace()), sign_in))
    return json.loads(reply.body)


@posix_only
def test_the_status_route_says_that_the_database_is_busy(rec, monkeypatch):
    rec(dm.ENTERPRISE_PG, **PG)

    async def answered(_request):
        return middleware._db_busy_response("pool_exhausted")

    async def raised(_request):
        raise StoreBusy()

    async def down(_request):
        return JSONResponse({"error": "ent_db_unavailable"}, status_code=503)

    for sign_in in (answered, raised):
        assert _status_answer(monkeypatch, sign_in)["busy"] is True
    assert "busy" not in _status_answer(monkeypatch, down)


@posix_only
def test_the_panel_says_busy_try_again(answers, hub, tmp_path):
    well = answers["enterprise_ok"]
    cases = {"home": answers["home"], "busy": {**well, "busy": True}, "unanswered": answers["hub_unanswered"]}
    cases["busy_unanswered"] = {**cases["unanswered"], "busy": True}
    script = """
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const real = window.fetch; let body = null;
window.fetch = async (url, init) => (String(url).includes("datastore-status")
  ? new Response(JSON.stringify(body), { headers: { "Content-Type": "application/json" } }) : real(url, init));
const CASES = __CASES__;
body = CASES.home;
__OPEN__
let panel = null;
for (let i = 0; i < 300 && !(panel && panel.dataset.state !== "loading"); i++) { await wait(30); panel = document.querySelector("section.datastore"); }
const out = {};
for (const [name, said] of Object.entries(CASES)) { body = said; await panel.refresh(); out[name] = panel.innerText.replace(/\\s+/g, " "); }
return out;
""".replace("__CASES__", json.dumps(cases)).replace("__OPEN__", CONSOLE_OPEN)
    page = _drive(hub, tmp_path, script, 1280, "light", "busy")
    for name in ("busy", "busy_unanswered"):
        assert TEXTS["ent_db_busy"] in page[name] and "all well" not in page[name], name
        assert "try again in a moment" in page[name].lower() and "sudo " not in page[name], name
    assert TEXTS["datastore_status_reason_hub_unanswered"] in page["unanswered"]
    assert TEXTS["ent_db_busy"] not in page["unanswered"]
