"""Settings > Weigh Station voice: what a redraw, a late refusal and an outlived prompt may do to the page.

Owns the cases where the page changes under a Voice row: an unfinished value typed with real keys, the focus, the values shown after a
station change, a refusal that comes after a newer unlock or trust, and an unlock prompt that is answered for rows that are gone. The
rows themselves are covered by test_hub_voice_group.py. The station, the trust and the refusals are simulated in the browser."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive, hub  # noqa: F401
from test_hub_settings import PRELUDE

pytestmark = pytest.mark.browser_audit  # every case drives a headless browser

# the simulated Hub answers and the helpers every case uses; __LOCAL__ is true for a station on this computer
COMMON = PRELUDE + r"""
const local = __LOCAL__, A = local ? "http://127.0.0.1:5003" : "http://a.invalid:5003", B = local ? "http://localhost:5003" : "http://b.invalid:5003";
const raw = window.fetch.bind(window), reply = (data, status = 200) => new Response(JSON.stringify(data), { status });
const hubSim = { station: A, trust: undefined, voice: "en_US-libritts_r-medium", speaker: 77, denial: null, hold: false };
const writes = [], prompts = [], blocked = [];
let release, answered = 0;
const gate = new Promise((open) => { release = open; });
new MutationObserver(() => { const d = $("dialog[open]"); if (d && prompts.at(-1) !== d) prompts.push(d); })
  .observe(document.documentElement, { subtree: true, childList: true, attributes: true, attributeFilter: ["open"] });
window.fetch = async (input, init = {}) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href), method = init.method || "GET";
  if (url.origin !== location.origin) { blocked.push(url.origin); throw Error("nonlocal"); }
  const key = url.pathname.replace(/^\/setup\/api\//, "");
  if (hubSim.trust !== undefined && key === "trust" && method === "GET") return reply({ enabled: true, trusted: !!hubSim.trust, id: hubSim.trust, name: "fixture", expires: 0 });
  // the disposable Hub knows no such trust: the groups that read the protected list get an answer of the same view
  if (hubSim.trust !== undefined && key === "backups/list") return reply({ backups: [], keep_days: 30, folder: "/b", password_set: false, backups_stalled: false });
  if (method === "POST" && ["station/voice", "station/voice/test", "settings/general"].includes(key)) {
    const { code, ...body } = JSON.parse(init.body);
    writes.push([key, body, hubSim.station === A ? "A" : "B"]);
    if (hubSim.hold) await gate;
    if (hubSim.denial) { setTimeout(() => { answered++; }, 50); return reply(...hubSim.denial); }
    const chosen = body.voice || (body.values && body.values["station.voice"]);
    if (chosen) hubSim.voice = chosen;
    if (key === "station/voice" && body.speaker != null) hubSim.speaker = body.speaker;
    if (key !== "station/voice") { answered++; return reply({}); }
    answered++;
  }
  if (key === "station/voice") {
    return reply({ station: true, remote: !local, speech: true, speed: 100, volume: 50, speaker: hubSim.station === A ? hubSim.speaker : 3, speaker_range: [0, 903],
      voice: hubSim.voice === "en_US-ljspeech-medium" ? "Piper, one clear speaker" : "Piper, many speakers" });
  }
  if (key.startsWith("station/")) return reply({});
  const answer = await raw(input, init);
  if (key === "state") { const s = await answer.json(); return reply({ ...s, station: { ...s.station, url: hubSim.station } }, answer.status); }
  if (key === "settings/general") {
    const g = await answer.json();
    return reply({ ...g, station_on: true, values: { ...g.values, "station.tts": "auto", "station.voice": hubSim.voice } }, answer.status);
  }
  return answer;
};
const { callLoadGroup: load } = await import("/setup/setup_settings_ui.js");
const core = await import("/setup/setup_core.js");
const { loadTrust } = await import("/setup/setup_trust.js");
const frames = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
const speaker = () => $("#set-voice .voice__speaker input"), picker = () => $("#set-voice select"), speak = () => $("#set-voice .toggle__input");
const volume = () => document.querySelectorAll("#set-voice input[type=range]")[1], testButton = () => $('#set-voice [data-action="voice-test"]');
const message = () => text($("#set-voice .voice__test .result__text"));
const commit = (control, value) => {
  if (control.type === "checkbox") control.checked = value; else control.value = value;
  for (const name of ["input", "change"]) control.dispatchEvent(new Event(name, { bubbles: true }));
};
const act = { speaker: () => commit(speaker(), "5"), speak: () => commit(speak(), false), voice: () => commit(picker(), "one"), volume: () => commit(volume(), "60"), test: () => testButton().click() };
// real key presses in the Speaker field, as from a keyboard
const keys = (...pressed) => window.__drive(JSON.stringify({ keys: pressed }));
const typeSpeaker = async (digit) => { speaker().focus(); speaker().select(); keys(digit); await until(() => speaker().value === digit, "the typed digit"); };
const quietRefresh = async () => {
  const wrap = $(".settings__group[data-id=voice]"), at = wrap._readAt;
  await sleep(Math.max(0, at + 5300 - Date.now()));                       // a group read less than 5 s ago is not read again
  await window.refresh();
  await until(() => wrap._readAt > at, "the quiet refresh");
  await frames(); await sleep(300);
};
const answerArrives = async () => { release(); await until(() => answered, "the answer"); await frames(); await sleep(400); };
const result = (more) => ({ lock: SW.lock.state, prompt: !!$("dialog[open]"), prompts: prompts.length, writes, blocked, value: speaker()?.value, message: message(),
  focused: !!speaker() && document.activeElement === speaker(), heading: document.activeElement === $("#set-voice .group__title"), ...more });
const CODE_REFUSED = [{ error: "late refusal", field: "code" }, 403], TRUST_LOST = [{ error: "trust withdrawn", trust_gone: true }, 403];
const start = async () => { await load("network", { fresh: true }); await until(() => shown(speaker()) && core.S.station.url === A, "the rows of station A"); };
const trusted = async () => { hubSim.trust = "first"; await loadTrust(); await start(); };
await loaded();
"""


def _page(hub, tmp_path, body, local=False):
    page = _drive(hub, tmp_path, COMMON.replace("__LOCAL__", "true" if local else "false") + body)
    assert not page["blocked"], page
    return page


# ----- an unfinished value -----

@pytest.mark.parametrize("locked", [False, True])
def test_a_refresh_keeps_a_typed_number_and_sends_it_only_when_the_user_is_done(hub, tmp_path, locked):
    page = _page(hub, tmp_path, ("" if locked else "await unlock();") + r"""
await start(); await quietRefresh();
await typeSpeaker("4");
const field = speaker();
await quietRefresh();
const kept = result({ same: field === speaker(), writes: writes.slice() });
keys("2"); await until(() => speaker().value === "42", "the second digit");
keys("Enter"); await until(() => writes.length || $("dialog[open]"), "the save or its prompt");
return result({ kept });
""")
    kept = page["kept"]
    assert kept["same"] and kept["focused"] and kept["value"] == "4", page
    assert not kept["writes"] and not kept["prompts"], page
    if locked:
        assert page["prompt"] and not page["writes"], page
    else:
        assert page["writes"] == [["station/voice", {"speaker": 42}, "A"]], page


def test_a_number_kept_through_a_refresh_is_still_saved_when_it_is_not_typed_further(hub, tmp_path):
    page = _page(hub, tmp_path, r"""
await unlock(); await start(); await quietRefresh();
await typeSpeaker("4"); await quietRefresh();
const early = writes.length;
keys("Enter"); await until(() => writes.length > early && message() === "Saved.", "the save");
return result({ early });
""")
    assert page["early"] == 0 and page["writes"] == [["station/voice", {"speaker": 4}, "A"]], page


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize("change", ["station", "reload"])
def test_rows_that_are_replaced_never_send_or_ask_for_an_unfinished_number(hub, tmp_path, change, locked):
    page = _page(hub, tmp_path, ("" if locked else "await unlock();") + r"""
await start(); await quietRefresh();
await typeSpeaker("4");
""" + ('hubSim.station = B; await quietRefresh();' if change == "station" else 'await load("voice", { fresh: true }); await sleep(300);') + r"""
await until(() => shown(speaker()), "the new rows");
return result();
""")
    assert not page["writes"] and not page["prompts"], page
    assert page["value"] == ("3" if change == "station" else "77"), page


def test_a_redraw_of_the_settings_region_keeps_a_typed_number(hub, tmp_path):
    page = _page(hub, tmp_path, r"""
await unlock(); await start(); await quietRefresh();
await typeSpeaker("4");
const field = speaker();
await window.refresh($("#set-voice")); await frames(); await sleep(300);
return result({ same: field === speaker() });
""")
    assert page["same"] and page["focused"] and page["value"] == "4" and not page["writes"], page


# ----- a station change -----

def test_a_station_change_moves_the_focus_of_a_row_to_the_group_heading(hub, tmp_path):
    page = _page(hub, tmp_path, r"""
await start(); await quietRefresh();
speaker().focus(); hubSim.station = B;
await quietRefresh(); await until(() => shown(speaker()), "the rows of station B");
return result();
""")
    assert page["heading"] and page["value"] == "3", page


def test_a_station_change_shows_the_voice_the_hub_holds_and_not_the_one_from_the_first_read(hub, tmp_path):
    page = _page(hub, tmp_path, r"""
await unlock(); await start();
act.voice(); await until(() => message() === "Saved.", "the saved voice");
hubSim.station = B; await load("network", { fresh: true, quiet: true });
await until(() => core.S.station.url === B && picker(), "the rows of station B");
await sleep(300);
return result({ choice: picker().value, held: hubSim.voice });
""", local=True)
    assert page["held"] == "en_US-ljspeech-medium" and page["choice"] == "one", page


# ----- a trust loss that comes late -----

@pytest.mark.parametrize("view", ["current", "switched"])
def test_a_late_trust_loss_leaves_a_newer_trust_open(hub, tmp_path, view):
    page = _page(hub, tmp_path, r"""
await trusted();
hubSim.hold = true; hubSim.denial = TRUST_LOST; act.speaker(); await until(() => writes.length, "the save");
hubSim.trust = null; await loadTrust(); hubSim.trust = "second"; await loadTrust();
""" + ('hubSim.station = B; await load("network", { fresh: true }); await until(() => speaker()?.value === "3", "station B");' if view == "switched" else "") + r"""
const before = SW.lock.state;
await answerArrives();
return result({ before });
""")
    assert page["before"] == page["lock"] == "trusted" and not page["prompts"] and len(page["writes"]) == 1, page
    if view == "current":
        assert page["value"] == "77" and page["message"] == "Trust withdrawn.", page
    else:
        assert page["value"] == "3" and not page["message"], page


@pytest.mark.parametrize("sender", ["guarded", "shared"])
def test_a_late_trust_loss_of_any_request_leaves_a_newer_trust_open(hub, tmp_path, sender):
    page = _page(hub, tmp_path, r"""
await trusted();
hubSim.hold = true; hubSim.denial = TRUST_LOST;
let refusal = null;
const request = """ + ('core.needCode(() => core.api("station/voice/test", {}))' if sender == "guarded"
                       else 'SW.api("station/voice/test", { method: "POST", body: {} })') + r""";
request.catch((e) => { refusal = { locked: !!e.locked, text: e.message || e.error }; });
await until(() => writes.length, "the request");
hubSim.trust = null; await loadTrust(); hubSim.trust = "second"; await loadTrust();
const locks = []; document.addEventListener("sw:lock", (e) => locks.push(e.detail));   // a closed trust may be read again at once
await answerArrives();
return result({ refusal, locks });
""")
    assert page["lock"] == "trusted" and not page["locks"] and not page["prompts"], page
    assert page["refusal"] == {"locked": False, "text": "trust withdrawn"}, page


@pytest.mark.parametrize("reread", [False, True])
def test_a_trust_loss_still_closes_its_own_trust_and_asks(hub, tmp_path, reread):
    page = _page(hub, tmp_path, r"""
await trusted();
hubSim.hold = true; hubSim.denial = TRUST_LOST; act.speaker(); await until(() => writes.length, "the save");
""" + ('SW.setLock("locked"); await until(() => SW.lock.state === "trusted", "the same trust read again");' if reread else "") + r"""
const before = SW.lock.state;
await answerArrives();
return result({ before });
""")
    assert page["before"] == "trusted" and page["lock"] == "locked" and page["prompt"] and len(page["writes"]) == 1, page


# ----- a code refusal that comes late -----

@pytest.mark.parametrize("row", ["speaker", "voice", "volume"])
def test_a_save_refused_after_a_newer_unlock_goes_back_and_says_why(hub, tmp_path, row):
    page = _page(hub, tmp_path, r"""
await unlock(); await start();
hubSim.hold = true; hubSim.denial = CODE_REFUSED; act.ROW(); await until(() => writes.length, "the save");
await unlock(); await answerArrives();
return result({ choice: picker().value, volume: volume().value });
""".replace("ROW", row))
    assert page["lock"] == "unlocked" and not page["prompts"] and page["message"] == "Late refusal.", page
    assert (page["value"], page["choice"], page["volume"]) == ("77", "many", "50"), page


@pytest.mark.parametrize("departure", ["left", "switched", "newer", "current"])
def test_a_late_code_refusal_of_test_follows_the_rule_of_the_saves(hub, tmp_path, departure):
    leave = {
        "left": 'const old = testButton(); location.hash = "#devices"; await until(() => !old.isConnected, "another page");',
        "switched": 'hubSim.station = B; await load("network", { fresh: true }); await until(() => speaker()?.value === "3", "station B");',
        "newer": "await unlock();",
        "current": "",
    }[departure]
    page = _page(hub, tmp_path, r"""
await unlock(); await start();
hubSim.hold = true; hubSim.denial = CODE_REFUSED; act.test(); await until(() => writes.length, "the test");
""" + leave + r"""
await answerArrives();
return result();
""")
    assert len(page["writes"]) == 1, page
    assert page["lock"] == ("unlocked" if departure == "newer" else "locked"), page
    assert page["prompt"] == (departure == "current"), page
    if departure == "newer":
        assert page["message"] == "Late refusal.", page


# ----- an unlock prompt that outlives its rows -----

@pytest.mark.parametrize("row", ["speaker", "speak", "voice", "test"])
def test_an_unlock_prompt_that_outlives_its_rows_sends_nothing_to_the_new_station(hub, tmp_path, row):
    page = _page(hub, tmp_path, r"""
await start();
act.ROW(); const code = await until(() => $("dialog[open] input[type=password]"), "the prompt");
hubSim.station = B; await window.refresh(); await until(() => speaker()?.value === "3", "the rows of station B");
code.value = "__CODE__"; $("dialog[open] [data-action=confirm]").click();
await until(() => SW.lock.state === "unlocked" && !$("dialog[open]"), "the unlock"); await sleep(600);
return result({ checked: speak().checked, choice: picker().value });
""".replace("ROW", row))
    assert page["lock"] == "unlocked" and not page["writes"], page
    assert (page["value"], page["checked"], page["choice"]) == ("3", True, "many"), page
