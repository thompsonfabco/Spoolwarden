"""An open Tag Reader detail follows the newest read of the Hub, in whatever order the replies arrive, and a stored
last-seen time that cannot be read shows as unknown."""

import pytest
from starlette.responses import JSONResponse

from spoolwarden import reader_tokens
from spoolwarden.setup_console import device_tab

from test_hub_device_tab import DEVICES_PRELUDE, _drive
from test_hub_page_audit import HttpsOrigin, hub_app, hub_change  # noqa: F401
from test_setup_page import env, helper, manager  # noqa: F401

# The page helpers every script here starts with: the reader's row, its open dialog, and what both show
READER = DEVICES_PRELUDE + """
unlock();
const row = () => $$(".coll--paired .coll__item").find(i => text($(".devices__name", i)) === "Tag Reader for Workshop X1");
const listed = () => row() && !$('[aria-busy=true]:not(button)');
const ready = () => dlg() && $("form.group", dlg())?.elements.scan_cooldown_ms;
const facts = () => $$("dl.kv", dlg())[0].innerText;
const sample = () => {
  const update = $('[data-action="device-ota"]', dlg());
  return [row().innerText.includes("Out of date"), dlg().innerText.includes("Out of date"), !!update?.getClientRects().length];
};
const seen = () => text($('[data-col="last_seen"]', row()));
await until(listed, "initial reader list");
"""

# One detail request is held, before the Hub reads it or before the page gets the reply, while the list is read
HELD_DETAIL = READER + """
const get = window.fetch;
let release;
const held = new Promise(resolve => { release = resolve; });
let waiting = false;
window.fetch = async (u, o) => {
  if (!String(u.url || u).includes("device/reader-")) return get(u, o);
  if ("HOLD" === "request") { waiting = true; await held; return get(u, o); }
  const r = await get(u, o);
  waiting = true;
  await held;
  return r;
};
const reread = async () => {
  await window.refresh();                     // ends before the device list is asked for
  await until(row, "list while the detail is held");
};
$('[data-action="open"]', row()).click();
await until(() => waiting, "held detail");
if ("HOLD" === "request") await reread();
out.offer = await (await get("/_step")).json();
if ("HOLD" === "reply") await reread();
release();
await until(() => ready() && listed(), "reader detail and list");
await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
out.opened = sample();
await window.refresh();
await until(listed, "list after the detail");
out.refreshed = sample();
return out;
"""

# The reader updates itself while its detail is open
UPDATED_READER = READER + """
$('[data-action="open"]', row()).click();
await until(ready, "reader detail");
out.before = [facts(), sample()];
await fetch("/_step");
await window.refresh();
await until(() => listed() && row().innerText.includes("200"), "list with the new build");
out.after = [facts(), sample()];
out.row = seen();
return out;
"""

# A damaged stored time, in the list and in the detail
DAMAGED_TIME = READER + """
out.row = seen();
$('[data-action="open"]', row()).click();
await until(ready, "reader detail");
out.facts = facts();
return out;
"""

# Stored last-seen values that are no time a clock can show
DAMAGED = ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+00:00", "not a time", " ",
           1e300, float("nan"), float("inf"), -5.0, [1], {"at": 1}]


@pytest.fixture
def reader(monkeypatch):
    """The hub_change reader at build 100 with build 200 on offer; `step` runs when a page asks for /_step."""
    tid, = [r["id"] for r in reader_tokens.readers() if r["name"] == "Tag Reader for Workshop X1"]
    reader_tokens.record_seen([dict(id=tid, build=100, seen_at="2026-12-01T00:00:00+00:00")], now=1800000000)
    state = {"tid": tid, "offer": 200, "step": lambda: None}
    monkeypatch.setattr(reader_tokens, "offered_build", lambda: state["offer"])
    original = HttpsOrigin.__call__

    async def answer_step(self, scope, receive, send):
        if scope.get("path") == "/_step":
            state["step"]()
            return await JSONResponse(state["offer"])(scope, receive, send)
        return await original(self, scope, receive, send)

    monkeypatch.setattr(HttpsOrigin, "__call__", answer_step)
    return state


@pytest.mark.browser_audit
@pytest.mark.parametrize("start", [200, None], ids=["withdraw", "restore"])
@pytest.mark.parametrize("hold", ["request", "reply"])
def test_the_newest_read_wins_over_the_last_reply(hub_change, reader, tmp_path, hold, start):
    reader["offer"] = start
    reader["step"] = lambda: reader.update(offer=None if start else 200)
    page = _drive(hub_change + "#devices", tmp_path, HELD_DETAIL.replace("HOLD", hold), 1280, "light")
    offered = start is None
    assert page["offer"] == reader["offer"], page
    # with the request held, the list on the page is the older read and keeps the offer it was judged by
    assert page["opened"] == [offered if hold == "reply" else not offered, offered, offered], page
    assert page["refreshed"] == [offered] * 3, page


@pytest.mark.browser_audit
def test_an_open_detail_takes_the_new_build_and_time(hub_change, reader, tmp_path):
    reader["step"] = lambda: reader_tokens.record_seen(
        [dict(id=reader["tid"], build=200, seen_at="2026-12-05T12:34:00+00:00")], now=1800000000)
    page = _drive(hub_change + "#devices", tmp_path, UPDATED_READER, 1280, "light")
    facts, shown = page["before"]
    assert "100" in facts and shown == [True] * 3, page
    facts, shown = page["after"]
    assert "200" in facts and "100" not in facts and "2026-12-05" in facts, page
    assert "2026-12-05" in page["row"] and shown == [False, False, True], page


@pytest.mark.browser_audit
def test_a_damaged_time_shows_as_unknown(hub_change, reader, tmp_path):
    store = reader_tokens.SeenStore()
    damaged = store.read()
    damaged[reader["tid"]]["last_seen"] = "0001-01-01T00:00:00+14:00"
    store.path.write_bytes(store._render(damaged))
    page = _drive(hub_change + "#devices", tmp_path, DAMAGED_TIME, 1280, "light")
    assert "Unknown" in page["row"] and "Unknown" in page["facts"] and "Never" not in page["facts"], page


def test_damaged_times_never_break_the_list(monkeypatch):
    monkeypatch.setattr(device_tab, "_pairings", lambda: [])
    monkeypatch.setattr(device_tab.station_client, "station_reach", lambda devs, url: {})
    stored = [*DAMAGED, None, "2026-12-01T00:00:00+00:00"]
    monkeypatch.setattr(device_tab, "_readers", lambda: [
        {"id": f"r{i}", "name": str(i), "last_seen": value} for i, value in enumerate(stored)])
    rows = device_tab.rows()
    assert len(rows) == len(stored)
    for row, value in zip(rows, DAMAGED):
        assert row["last_seen"] is None and row["last_seen_unknown"] is True, value
    never, good = rows[-2:]
    assert never["last_seen"] is None and never["last_seen_unknown"] is False
    assert good["last_seen"].startswith("2026-") and good["last_seen_unknown"] is False
