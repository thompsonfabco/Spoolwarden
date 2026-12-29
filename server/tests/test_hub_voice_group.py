"""Settings > Weigh Station voice on the Hub page, in a real headless browser:
the rows Speak, Voice, Speaker, Speed, Volume and Test; no Save button, each row applies as it is changed (a slider when it is let go);
the Speaker row for the many-speaker voice only; the line under Voice; the four results of Test; a refused change going back; and a
Weigh Station on another computer. The group is built by setup_voice.js, registered in setup_page.SHELL_SCRIPTS and the Voice row of SET_GROUPS. The Hub's side is a stub here: the page's `api`
is wrapped, so station/voice (the view read G, which needs no code, and the save by P of Speak, Speaker, Speed and Volume), the Voice row's settings/general write and
station/voice/test answer from the test. The settings values of the four are decoys: the group must read only the answer. The same skip rules as the page audit: no Node 22 or no
browser is a skip (a failure with AUT5_REQUIRED=1)."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive, hub  # noqa: F401
from test_hub_settings import PRELUDE


HELPERS = r"""
// the stub Hub: every request the group makes is recorded; a saved value is kept and shown on the next read
const { callLoadGroup: loadGroup } = await import("/setup/setup_settings_ui.js");
const calls = [], reads = [], codeFree = {};
const voice = { speech: true, speaker: 0, speed: 100, volume: 50, voice: "Piper, many speakers", speaker_range: [0, 903] };
const general = { "station.tts": "auto", "station.voice": "en_US-libritts_r-medium" };
// the withdrawn settings keys carry other values than the answer: a group that read them would show them
const decoys = { "station.speech": false, "station.voice_speaker": 999, "station.voice_speed": 200, "station.speaker_volume": 5 };
const plan = { remote: false, test: null, save: null };
const jsonResp = (status, data) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const realFetch = globalThis.fetch.bind(globalThis);
globalThis.fetch = async (input, init = {}) => {
  const url = typeof input === "string" ? input : input.url;
  const prefix = "/setup/api/";
  if (!url.startsWith(prefix)) return realFetch(input, init);
  const path = url.slice(prefix.length);
  const body = init.body ? JSON.parse(init.body) : undefined;
  if (path === "settings/general" && body === undefined) {
    const r = await realFetch(input, init);
    const g = await r.json();
    return jsonResp(r.status, { ...g, station_on: true, values: { ...g.values, ...decoys, ...general } });
  }
  if (path === "station/voice" && body === undefined) { reads.push(codeFree); return jsonResp(200, { station: true, ...voice, remote: plan.remote }); }   // G, the view read
  if (path === "station/voice") {
    const { code, ...rest } = body;
    if (plan.save) { calls.push(["refused", rest]); return jsonResp(400, { error: "no way", code: "bad_value", field: Object.keys(rest)[0] }); }
    calls.push(["save", rest]);
    const { tts, voice: vname, ...other } = rest;
    Object.assign(voice, other);
    if (tts !== undefined || vname !== undefined) {
      voice.voice = tts === "espeak" ? "espeak-ng, robotic, no download" : vname === "en_US-ljspeech-medium" ? "Piper, one clear speaker" : "Piper, many speakers";
    }
    return jsonResp(200, { station: true, ...voice, remote: plan.remote });
  }
  if (path === "settings/general" && body && body.values) {
    if (plan.save) { calls.push(["refused", body.values]); return jsonResp(400, { error: "no way", field: "x" }); }
    calls.push(["general", body.values]); Object.assign(general, body.values); return jsonResp(200, { values: body.values });
  }
  if (path === "station/voice/test") { const { code, ...rest } = body; calls.push(["test", rest]); if (plan.test) return jsonResp(plan.test[0], plan.test[1]); return jsonResp(200, {}); }
  return realFetch(input, init);
};
const redraw = async () => { await loadGroup("voice", { fresh: true }); await until(() => $("#set-voice .voice__test"), "the voice group"); await sleep(100); };
const grp = () => $("#set-voice");
const sw = () => $('#set-voice input[role="switch"]');
const pickEl = () => $("#set-voice select");
const speakerEl = () => $("#set-voice .voice__speaker input");
const sliders = () => [...document.querySelectorAll("#set-voice input[type=range]")];
const readout = (c) => text($(".field__unit", c.closest(".field")));
const change = (c, value) => { c.value = value; c.dispatchEvent(new Event("input", { bubbles: true })); c.dispatchEvent(new Event("change", { bubbles: true })); };
const testBtn = () => $('#set-voice [data-action="voice-test"]');
const resultText = () => text($("#set-voice .voice__test .result__text"));
const ready = async () => { await loaded(); await unlock(); await redraw(); };
"""


def _drive_voice(hub, tmp_path, body, width=1280):
    script = PRELUDE + HELPERS + "\nawait ready();\nconst out = {};\n" + body + "\nreturn out;\n"
    return _drive(hub, tmp_path, script, width=width)


def test_every_row_is_there_with_its_control_value_and_words_and_there_is_no_save_button(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
out.title = text($("#set-voice .group__title"));
out.labels = [...document.querySelectorAll("#set-voice .field__label, #set-voice .toggle__label")].map(text);
out.speak = { checked: sw().checked, role: sw().getAttribute("role") };
out.reads = reads.length;
out.voice = { value: pickEl().value, options: [...pickEl().options].map((o) => [o.value, o.text]), hint: text($(".field__hint", pickEl().closest(".field"))) };
out.speaker = { shown: shown(speakerEl()), value: speakerEl().value, hint: text($(".field__hint", speakerEl().closest(".field"))) };
out.sliders = sliders().map((c) => ({ min: c.min, max: c.max, step: c.step, value: c.value, readout: readout(c) }));
out.buttons = [...document.querySelectorAll("#set-voice button")].map(text);
out.form = grp().tagName === "FORM";
change(sliders()[0], "150");
out.moved = readout(sliders()[0]);
""")
    assert page["title"] == "Weigh Station voice"
    assert page["labels"] == ["Speak", "Voice", "Speaker", "Speed", "Volume"]
    assert page["speak"] == {"checked": True, "role": "switch"} and page["reads"] >= 1                 # the unlock and the redraw each read
    assert page["voice"] == {"value": "many", "hint": "The Weigh Station restarts when the voice changes.",
                             "options": [["many", "Piper, many speakers"], ["one", "Piper, one clear speaker"], ["espeak", "espeak-ng, robotic, no download"]]}
    assert page["speaker"] == {"shown": True, "value": "0", "hint": "This voice has 904 speakers. Try a few with Test."}
    assert page["sliders"] == [{"min": "50", "max": "200", "step": "10", "value": "100", "readout": "100 %"},
                               {"min": "0", "max": "100", "step": "1", "value": "50", "readout": "50"}]
    assert page["buttons"] == ["Test"] and page["form"] is False
    assert page["moved"] == "150 %"


def test_the_speaker_row_shows_for_the_many_speaker_voice_only_and_test_always_reads_test(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
const sel = () => ({ speaker: shown(speakerEl()), button: text(testBtn()) });
out.start = sel();
change(pickEl(), "one"); await sleep(200);
out.one = sel();
change(pickEl(), "espeak"); await sleep(200);
out.espeak = sel();
change(pickEl(), "many"); await sleep(200);
out.back = sel();
""")
    assert page["start"] == {"speaker": True, "button": "Test"}
    assert page["one"] == {"speaker": False, "button": "Test"}
    assert page["espeak"] == {"speaker": False, "button": "Test"}
    assert page["back"] == {"speaker": True, "button": "Test"}


def test_each_row_applies_as_it_changes_with_numbers_and_the_voice_writes_its_two_keys(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
const nth = async (n) => { await until(() => calls.length === n, "request " + n); await sleep(250); return calls[n - 1]; };
sw().click();
out.speak = await nth(1);
change(speakerEl(), "412");
out.speaker = await nth(2);
change(sliders()[0], "70");
out.speed = await nth(3);
change(sliders()[1], "80");
out.volume = await nth(4);
change(pickEl(), "espeak");
out.espeak = await nth(5);
change(pickEl(), "one");
out.one = await nth(6);
await sleep(300);
out.count = calls.length;
await redraw();
out.kept = { speak: sw().checked, speed: sliders()[0].value, volume: sliders()[1].value, choice: pickEl().value };
""")
    assert page["speak"] == ["save", {"speech": False}]
    assert page["speaker"] == ["save", {"speaker": 412}]
    assert page["speed"] == ["save", {"speed": 70}]                       # only the changed value, to P station/voice
    assert page["volume"] == ["save", {"volume": 80}]
    assert page["espeak"] == ["general", {"station.tts": "espeak"}]      # only the Voice row stays on the settings
    assert page["one"] == ["general", {"station.tts": "auto", "station.voice": "en_US-ljspeech-medium"}]
    assert page["count"] == 6
    assert page["kept"] == {"speak": False, "speed": "70", "volume": "80", "choice": "one"}


def test_test_sends_the_values_on_the_page_and_says_played_and_each_refusal_in_its_words(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
let last = null;
const press = async (fresh) => {
  testBtn().click();
  await until(() => calls.length === fresh && resultText() !== last && resultText() && !$("#set-voice .voice__test .result[data-state=run]"), "a test result");
  return (last = resultText());
};
speakerEl().value = "7";                                                    // typed, not let go
sliders()[0].value = "130";
sliders()[1].value = "35";
out.ok = await press(1);
out.sent = calls[0];
for (const [n, status, data] of [[2, 409, { error: "busy", code: "busy" }], [3, 409, { error: "off", code: "off" }], [4, 502, { error: "x", code: "no_answer" }]]) {
  plan.test = [status, data];
  out["r" + n] = await press(n);
}
""")
    assert page["ok"] == "Played on the Weigh Station."
    assert page["sent"] == ["test", {"speaker": 7, "speed": 130, "volume": 35}]
    assert page["r2"] == "The Weigh Station is in use. Try again when it is idle."
    assert page["r3"] == "Speaking is switched off."
    assert page["r4"] == "The Weigh Station did not answer."


def test_test_for_the_one_speaker_voice_carries_no_speaker(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
change(pickEl(), "one");
await until(() => calls.length === 1, "the voice change");
await sleep(300);
testBtn().click();
await until(() => calls.length === 2 && resultText() === "Played on the Weigh Station.", "the test");
out.calls = calls.slice();
""")
    assert page["calls"] == [["general", {"station.tts": "auto", "station.voice": "en_US-ljspeech-medium"}], ["test", {"speed": 100, "volume": 50}]]


def test_a_bad_speaker_number_sends_nothing_and_a_refused_change_goes_back_with_its_reason(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
change(speakerEl(), "904");
testBtn().click();
await sleep(300);
out.bad = { calls: calls.length, error: text($(".field__error", speakerEl().closest(".field"))) };
change(speakerEl(), "5");
await until(() => calls.length === 1, "the speaker save");
await sleep(300);
plan.save = true;
change(sliders()[0], "60");
await until(() => calls.length === 2, "the refused speed");
await sleep(300);
change(pickEl(), "espeak");
await until(() => calls.length === 3, "the refused voice");
await sleep(400);
await until(() => resultText(), "the refusal line");
out.refused = { calls: calls.map((c) => c[0]), speed: sliders()[0].value, readout: readout(sliders()[0]), voice: pickEl().value, speaker: shown(speakerEl()), result: resultText() };
""")
    assert page["bad"] == {"calls": 0, "error": "Enter a number from 0 to 903."}
    assert page["refused"] == {"calls": ["save", "refused", "refused"], "speed": "100", "readout": "100 %", "voice": "many", "speaker": True, "result": "No way."}


def test_a_weigh_station_on_another_computer_renders_the_voice_select_and_saves_live(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
plan.remote = true;
await redraw();
out.remoteLine = $("#set-voice .voice__remote") === null;
out.hasSelect = pickEl() !== null;
out.hint = text($(".field__hint", pickEl().closest(".field")));
out.labels = [...document.querySelectorAll("#set-voice .field__label, #set-voice .toggle__label")].map(text);
out.speakerStart = shown(speakerEl());
change(sliders()[1], "10");
await until(() => calls.length === 1, "the volume");
await sleep(300);
change(pickEl(), "one");
await until(() => calls.length === 2, "the one-speaker voice");
await sleep(300);
out.speakerOne = shown(speakerEl());
await redraw();
out.keptOne = { voice: pickEl().value, speaker: shown(speakerEl()) };
change(pickEl(), "espeak");
await until(() => calls.length === 3, "the espeak voice");
await sleep(300);
out.speakerEspeak = shown(speakerEl());
await redraw();
out.keptEspeak = { voice: pickEl().value, speaker: shown(speakerEl()) };
testBtn().click();
await until(() => calls.length === 4 && resultText() === "Played on the Weigh Station.", "the test");
out.calls = calls.slice();
""")
    assert page["remoteLine"] is True and page["hasSelect"] is True and page["hint"] is None
    assert page["labels"] == ["Speak", "Voice", "Speaker", "Speed", "Volume"] and page["speakerStart"] is True
    assert page["speakerOne"] is False and page["keptOne"] == {"voice": "one", "speaker": False}
    assert page["speakerEspeak"] is False and page["keptEspeak"] == {"voice": "espeak", "speaker": False}
    assert page["calls"] == [
        ["save", {"volume": 10}],
        ["save", {"tts": "auto", "voice": "en_US-ljspeech-medium"}],
        ["save", {"tts": "espeak"}],
        ["test", {"speed": 100, "volume": 10}],
    ]


def test_the_group_is_laid_out_without_sideways_scrolling_on_a_phone(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
location.hash = "#settings/voice";
await until(() => shown(sliders()[0]), "the voice group on its own page");
out.wide = document.documentElement.scrollWidth <= document.documentElement.clientWidth;
out.slider = shown(sliders()[0]);
""", width=390)
    assert page == {"wide": True, "slider": True}


def test_the_values_come_only_from_the_voice_answer_and_the_settings_values_of_the_four_are_never_used_or_written(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
out.shown = { speak: sw().checked, speaker: speakerEl().value, speed: sliders()[0].value, volume: sliders()[1].value };
out.reads = reads.slice();
change(sliders()[0], "120");
await until(() => calls.length === 1, "the speed save");
await sleep(300);
change(pickEl(), "one");
await until(() => calls.length === 2, "the voice change");
await sleep(300);
out.calls = calls.slice();
out.withdrawn = JSON.stringify(calls).match(/station\.(speech|voice_speaker|voice_speed|speaker_volume)/);
""")
    assert page["shown"] == {"speak": True, "speaker": "0", "speed": "100", "volume": "50"}      # not the decoys
    assert page["reads"] and all(r == {} for r in page["reads"])      # a read is the code-free G
    assert page["calls"] == [["save", {"speed": 120}], ["general", {"station.tts": "auto", "station.voice": "en_US-ljspeech-medium"}]]
    assert page["withdrawn"] is None


LOCKED = r"""
SW.setLock("locked");
await sleep(150);
const controls = () => [...document.querySelectorAll("#set-voice input, #set-voice select, #set-voice button")];
const prompt = () => until(() => $('dialog[open] input[type="password"]'), "the unlock prompt");
const giveCode = async (code) => { const f = await prompt(); f.value = code; $('[data-action="confirm"]', f.closest("dialog")).click(); };
"""


def test_while_the_page_is_locked_the_rows_are_enabled_show_the_values_and_ask_nothing_until_changed(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, LOCKED + r"""
out.locked = { rows: !!sw(), note: !!$("#set-voice .banner"), dialog: !!$("dialog[open]"), enabled: controls().every((c) => !c.disabled), count: controls().length,
  voice: pickEl().value, values: { speak: sw().checked, speed: sliders()[0].value, volume: sliders()[1].value } };
out.html = grp().textContent.includes("shown once the page is unlocked");
out.reads = reads.length;
out.calls = calls.length;
""")
    assert page["locked"]["rows"] and page["locked"]["note"] is False and page["locked"]["dialog"] is False
    assert page["locked"]["enabled"] is True and page["locked"]["count"] >= 6
    assert page["locked"]["voice"] == "many"
    assert page["locked"]["values"] == {"speak": True, "speed": "100", "volume": "50"}
    assert page["html"] is False and page["reads"] >= 1 and page["calls"] == 0


def test_while_locked_each_change_asks_for_the_code_in_place_and_saves_only_after_it_is_given(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, LOCKED + r"""
const nth = async (n) => { await until(() => calls.length === n, "request " + n); await sleep(200); return calls[n - 1]; };
const step = async (name, act, n) => {
  act();
  await prompt();
  out[name] = { before: calls.length };
  await giveCode("__CODE__");
  out[name].call = await nth(n);
  SW.setLock("locked");
  await sleep(150);
};
await step("speed", () => change(sliders()[0], "90"), 1);
await step("volume", () => change(sliders()[1], "20"), 2);
await step("speaker", () => change(speakerEl(), "12"), 3);
await step("speak", () => sw().click(), 4);
await step("voice", () => change(pickEl(), "one"), 5);
out.kept = { speed: sliders()[0].value, volume: sliders()[1].value, speaker: speakerEl().value, speak: sw().checked, voice: pickEl().value };
""")
    assert page["speed"] == {"before": 0, "call": ["save", {"speed": 90}]}
    assert page["volume"] == {"before": 1, "call": ["save", {"volume": 20}]}
    assert page["speaker"] == {"before": 2, "call": ["save", {"speaker": 12}]}
    assert page["speak"] == {"before": 3, "call": ["save", {"speech": False}]}
    assert page["voice"] == {"before": 4, "call": ["general", {"station.tts": "auto", "station.voice": "en_US-ljspeech-medium"}]}
    assert page["kept"] == {"speed": "90", "volume": "20", "speaker": "12", "speak": False, "voice": "one"}


def test_while_locked_a_wrong_code_sends_nothing_and_cancelling_puts_every_control_back(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, LOCKED + r"""
const wrongThenCancel = async (name, act) => {
  act();
  await giveCode("00000000");
  await until(() => text($("dialog[open] .field__error")), "the refusal");   // the error line is in the dialog from the start, empty: wait for its words
  out[name] = { error: text($("dialog[open] .field__error")), calls: calls.length };
  $('dialog[open] [data-action="cancel"]').click();
  await until(() => !$("dialog[open]"), "the prompt to close");
  await sleep(150);
};
await wrongThenCancel("speed", () => change(sliders()[0], "60"));
await wrongThenCancel("speaker", () => change(speakerEl(), "9"));
await wrongThenCancel("speak", () => sw().click());
await wrongThenCancel("voice", () => change(pickEl(), "espeak"));
out.back = { speed: sliders()[0].value, readout: readout(sliders()[0]), speaker: speakerEl().value, speak: sw().checked, voice: pickEl().value, shown: shown(speakerEl()), calls: calls.length };
""")
    for name in ("speed", "speaker", "speak", "voice"):
        assert page[name]["calls"] == 0 and page[name]["error"], page[name]
    assert page["back"] == {"speed": "100", "readout": "100 %", "speaker": "0", "speak": True, "voice": "many", "shown": True, "calls": 0}


def test_while_locked_a_slow_code_check_leaves_the_prompt_busy_until_its_refusal_shows_then_cancel_works(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, LOCKED + r"""
const baseFetch = window.fetch;                            // the Hub's code check answers 800 ms late, as it does on a box under load
window.fetch = async (u, i) => { if (String(u).includes("code/check")) await sleep(800); return baseFetch(u, i); };
change(sliders()[0], "60");
await giveCode("00000000");
const dlg = $("dialog[open]");
out.emptyAtOnce = text($(".field__error", dlg));            // the error line is in the dialog from the start, empty
await sleep(300);
out.busyAt300 = !!dlg._busy;
await until(() => text($(".field__error", dlg)), "the refusal");
out.busyWhenShown = !!dlg._busy;
$('dialog[open] [data-action="cancel"]').click();
await until(() => !$("dialog[open]"), "the prompt to close");
await sleep(150);
out.back = { speed: sliders()[0].value, calls: calls.length };
""")
    assert page["emptyAtOnce"] == "" and page["busyAt300"] is True and page["busyWhenShown"] is False
    assert page["back"] == {"speed": "100", "calls": 0}


def test_while_locked_test_asks_for_the_code_too_and_plays_with_the_values_after_it(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, LOCKED + r"""
testBtn().click();
await prompt();
out.before = calls.length;
await giveCode("__CODE__");
await until(() => calls.length === 1 && resultText() === "Played on the Weigh Station.", "the test");
out.calls = calls.slice();
SW.setLock("locked");
await sleep(150);
testBtn().click();
await giveCode("00000000");
await until(() => text($("dialog[open] .field__error")), "the refusal");   // the error line is in the dialog from the start, empty: wait for its words
$('dialog[open] [data-action="cancel"]').click();
await until(() => !$("dialog[open]"), "the prompt to close");
await sleep(150);
out.after = calls.length;
""")
    assert page["before"] == 0
    assert page["calls"] == [["test", {"speaker": 0, "speed": 100, "volume": 50}]]
    assert page["after"] == 1


def test_the_speaker_hint_counts_the_speakers_of_the_voice_the_hub_reports(hub, tmp_path):
    page = _drive_voice(hub, tmp_path, r"""
voice.speaker_range = [0, 99];
await redraw();
out.hint = text($(".field__hint", speakerEl().closest(".field")));
""")
    assert page["hint"] == "This voice has 100 speakers. Try a few with Test."


@pytest.mark.parametrize("order", ["late", "fresh_first", "late_error", "return", "general"])
def test_voice_response_belongs_to_the_current_network_station(hub, tmp_path, order):
    script = PRELUDE + r"""
const {callLoadGroup: load} = await import("/setup/setup_settings_ui.js");
const A = "http://a.invalid:5003", B = "http://b.invalid:5003";
const order = "ORDER", real = globalThis.fetch.bind(globalThis);
let current = A, hold = false, release, waiting = false, parsed = false;
const pending = new Promise(resolve => { release = resolve; });
let releaseB, bHeld = false;
const bGate = new Promise(resolve => { releaseB = resolve; });
const writes = [], reads = [];
const reply = (data, status = 200) => new Response(JSON.stringify(data), {status});
globalThis.fetch = async (input, init = {}) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin) throw Error("nonlocal");
  const path = url.pathname.replace(/^\/setup\/api\//, "");
  if (path.startsWith("station/") && (path !== "station/voice" || init.body)) {
    writes.push(path);
    return reply({});
  }
  if (path === "station/voice") {
    const selected = current, delayed = hold;
    reads.push(selected);
    if (delayed) {
      hold = false;
      waiting = true;
      await pending;
    }
    if (selected === B && ["late", "late_error"].includes(order)) {
      bHeld = true;
      await bGate;
    }
    const model = selected === B ? {voice: "Piper, one clear speaker", speaker: 0}
      : {voice: "Piper, many speakers", speaker: delayed ? 77 : 12, speaker_range: [0, 903]};
    const response = delayed && order === "late_error" ? reply({error: "old station unavailable"}, 502)
      : reply({station: true, remote: true, speech: true, speed: 100, volume: 50, ...model});
    if (delayed) {
      const read = response.json.bind(response);
      response.json = async () => { const data = await read(); parsed = true; return data; };
    }
    return response;
  }
  const response = await real(input, init);
  if (path === "state" && !init.body) {
    const state = await response.json();
    return reply({...state, station: {...state.station, url: current}});
  }
  if (path === "settings/general" && !init.body) return reply({...await response.json(), station_on: true});
  return response;
};
await loaded();
const readNetwork = async address => {
  current = address;
  await load("network", {fresh: true});
  await until(() => $("#set-network").elements["station.url"].value === address, "Network readback");
};
await readNetwork(A);
hold = true;
await load("voice", {fresh: true});
await until(() => waiting, "pending A voice");
if (order === "general") await load("general", {fresh: true});
else await readNetwork(B);
if (order === "return") await readNetwork(A);
const picker = () => $("#set-voice select");
const speaker = () => $("#set-voice .voice__speaker input");
if (order === "fresh_first") await until(() => picker()?.value === "one", "fresh B voice");
if (["late", "late_error"].includes(order)) await until(() => bHeld, "pending B voice");
release();
await until(() => parsed, "late A reply");
if (bHeld) {
  if (picker() || $("#set-voice .error-state")) throw Error("late A replaced pending B");
  releaseB();
}
await until(() => picker() || text($("#set-voice")).toLowerCase().includes("old station unavailable"), "settled Voice");
return {choice: picker()?.value, speaker: speaker()?.value, visible: shown(speaker()),
        error: text($("#set-voice")).toLowerCase().includes("old station unavailable"), reads, writes};
"""
    page = _drive(hub, tmp_path, script.replace("ORDER", order))
    assert page["writes"] == []
    assert not page["error"]
    if order == "general":
        assert page["speaker"] == "77" and page["visible"]
    elif order == "return":
        assert page["choice"] == "many" and page["visible"] and page["speaker"] == "12"
    else:
        assert page["choice"] == "one" and not page["visible"]
        assert page["reads"].count("http://b.invalid:5003") == 1


@pytest.mark.parametrize("scenario", [
    "rendered", "unavailable", "same_url", "retry_success", "retry_error", "commit",
    "failed_general", "restricted", "no_settings", "detached", "ordinary_retry",
])
def test_voice_station_ownership_after_render_or_retry(hub, tmp_path, scenario):
    script = PRELUDE + r"""
const {callLoadGroup: load} = await import("/setup/setup_settings_ui.js");
const core = await import("/setup/setup_core.js");
const A = "http://a.invalid:5003", B = "http://b.invalid:5003";
const scenario = "SCENARIO", retry = scenario.startsWith("retry_");
const raw = globalThis.fetch.bind(globalThis), reply = (data, status=200) => new Response(JSON.stringify(data), {status});
let current = A, hold = false, waiting = false, release, parsed = false;
const pending = new Promise(resolve => { release = resolve; });
let resumeGeneral, atCommit, releaseB, bParsed = false;
const bGate = new Promise(resolve => { releaseB = resolve; });
const generalGate = new Promise(resolve => { resumeGeneral = resolve; });
const writes = [], reads = [];
globalThis.fetch = async (input, init={}) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin) throw Error("nonlocal");
  const path = url.pathname.replace(/^\/setup\/api\//, "");
  if ((path.startsWith("station/") && path !== "station/voice") ||
      (init.body && ["settings", "settings/general", "station/voice"].includes(path))) {
    writes.push(path);
    return reply({}, 403);
  }
  if (path === "station/voice") {
    const owner = current, firstB = owner === B && !reads.includes(B), delayed = hold;
    const slowB = retry && firstB;
    reads.push(owner);
    if (delayed) {
      hold = false;
      waiting = true;
      await pending;
    }
    if (slowB) await bGate;
    const failed = (owner === B && scenario === "unavailable") || (delayed && scenario === "retry_error")
      || (firstB && scenario === "ordinary_retry");
    const response = failed ? reply({error: owner === A ? "Stale A unavailable" : "Current B unavailable"}, 502)
      : reply({station: true, remote: true, speech: true, speed: 100, volume: 50, voice: "Piper, many speakers",
               speaker: owner === A ? 77 : 3, speaker_range: [0, owner === A ? 903 : 7]});
    if (delayed || slowB) {
      const read = response.json.bind(response);
      response.json = async () => {
        const data = await read();
        if (delayed) parsed = true;
        if (slowB) bParsed = true;
        return data;
      };
    }
    return response;
  }
  if (["commit", "failed_general"].includes(scenario) && current === B && path === "settings/general") {
    atCommit = {url: core.S.station.url, originalForm: network() === original, stale: old.isConnected};
    await generalGate;
    if (scenario === "failed_general") return reply({error: "General unavailable"}, 502);
  }
  const response = await raw(input, init);
  if (path === "state") {
    const state = await response.json();
    if (current === B && ["restricted", "no_settings"].includes(scenario)) {
      const access = scenario === "restricted" ? {restricted: true} : {permissions: {"system.settings": 0}};
      return reply({...state, enterprise: {...state.enterprise, ...access}, station: {url: ""}});
    }
    return reply({...state, station: {...state.station, url: current}});
  }
  if (path === "settings/general") return reply({...await response.json(), station_on: true});
  return response;
};
const network = () => $("#set-network");
const speaker = () => $("#set-voice .voice__speaker input");
const picker = () => $("#set-voice select");
const rows = () => $("#set-voice .voice__rows");
const adjust = (input, value) => {
  input.focus();
  input.value = value;
  input.dispatchEvent(new Event("input", {bubbles: true}));
};
await loaded();
await load("network", {fresh: true});
hold = retry;
await load("voice", {fresh: true});
await until(() => retry ? waiting : speaker()?.value === "77" && shown(speaker()), "A voice");
const old = speaker(), body = rows(), original = network(), count = reads.length;
if (scenario === "same_url") adjust(old, "6");
else current = B;
if (scenario === "detached") {
  location.hash = "#devices";
  await until(() => !body.isConnected, "leave Voice");
  await globalThis.refresh();
  return {url: core.S.station.url, extra: reads.length - count, writes};
}
if (["restricted", "no_settings"].includes(scenario)) {
  await load("network", {fresh: true});
  return {url: core.S.station.url, stale: old.isConnected || !!picker(), extra: reads.length - count, writes};
}
if (["commit", "failed_general"].includes(scenario)) {
  const readback = load("network", {fresh: true, quiet: true});
  await until(() => atCommit, "committed URL before General completes");
  resumeGeneral();
  await readback;
  await until(() => speaker()?.value === "3", "B after General");
  return {...atCommit, extra: reads.length - count, writes};
}
await load("network", {fresh: true});
await until(() => network() !== original && network().elements["station.url"].value === current, "Network readback");
if (core.S.station.url !== current) throw Error("wrong committed station");
if (scenario === "same_url") return {same: old === speaker(), value: speaker()?.value, extra: reads.length - count, writes};
if (!retry && old.isConnected) return {stale: true, value: old.value, writes};
if (scenario === "ordinary_retry") {
  const again = await until(() => $(".error-state button", body), "B error retry");
  again.click();
}
if (retry) {
  const button = await until(() => $(".skeleton__slow button", body), "slow retry");
  if (!shown(button) || button.disabled) throw Error("retry unavailable");
  button.click();
}
await until(() => speaker()?.value === "3" || $("#set-voice .error-state"), "current B response");
const input = speaker(), choice = picker();
if (retry) {
  adjust(input, "6");
  if (document.activeElement !== input || input.value !== "6") throw Error("missing draft");
  release();
  await until(() => parsed, "late A parsed");
  if (input !== speaker() || input.value !== "6" || document.activeElement !== input) throw Error("A reset B");
  releaseB();
  await until(() => bParsed, "first B parsed");
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
}
return {stale: false, same: body === rows() && input === speaker() && choice === picker(),
        focused: input === document.activeElement, speaker: speaker()?.value, visible: shown(speaker()),
        picker: !!picker(), error: text($("#set-voice .error-state__text")), reads: reads.filter(v => v === B).length, writes};
"""
    page = _drive(hub, tmp_path, script.replace("SCENARIO", scenario))
    assert page["writes"] == []
    if scenario == "detached":
        assert page["url"] == "http://b.invalid:5003" and page["extra"] == 0
        return
    if scenario in ("restricted", "no_settings"):
        assert page["url"] == "" and not page["stale"] and page["extra"] == 0
        return
    if scenario in ("commit", "failed_general"):
        assert page["url"] == "http://b.invalid:5003" and page["originalForm"]
        assert not page["stale"] and page["extra"] == 1
        return
    if scenario == "same_url":
        assert page["same"] and page["value"] == "6" and page["extra"] == 0
        return
    assert not page["stale"], page
    expected_reads = 2 if scenario.startswith("retry_") or scenario == "ordinary_retry" else 1
    assert page["same"] and page["reads"] == expected_reads, page
    if scenario == "unavailable":
        assert not page["picker"] and not page["visible"] and "Current B unavailable" in page["error"]
    elif scenario.startswith("retry_"):
        assert page["visible"] and page["focused"] and page["speaker"] == "6" and not page["error"]
    else:
        assert page["visible"] and page["speaker"] == "3" and not page["error"]


@pytest.mark.parametrize("order", ["pending", "same", "focused", "draft", "restored", "unlocked"])
def test_voice_ownership_through_full_settings_refresh(hub, tmp_path, order):
    script = PRELUDE + r"""
const {callLoadGroup: load} = await import("/setup/setup_settings_ui.js");
const core = await import("/setup/setup_core.js");
const A = "http://a.invalid:5003", B = "http://b.invalid:5003", order = "ORDER", changeStation = order !== "same", fast = changeStation && order !== "pending";
const raw = globalThis.fetch.bind(globalThis), reply = data => new Response(JSON.stringify(data));
const reads = [], writes = [], commits = [];
let current = A, release, general = 0, refreshing = false, subsequent = false;
const states = [];
const gate = new Promise(resolve => { release = resolve; });
globalThis.fetch = async (input, init={}) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (url.origin !== location.origin) throw Error("nonlocal");
  const path = url.pathname.replace(/^\/setup\/api\//, "");
  if ((path.startsWith("station/") && path !== "station/voice") ||
      (init.body && ["settings", "settings/general", "station/voice"].includes(path))) {
    writes.push(path);
    throw Error("unexpected write");
  }
  if (path === "station/voice") {
    const owner = current;
    reads.push(owner);
    if (owner === B && !fast) await gate;
    return reply({station: true, remote: true, speech: true, speed: 100, volume: 50, voice: "Piper, many speakers",
                  speaker: owner === A ? 77 : subsequent ? 4 : 3, speaker_range: [0, owner === A ? 903 : 7]});
  }
  const response = await raw(input, init);
  if (path === "state") {
    const state = await response.json();
    if (refreshing) states.push(init.body ? "POST" : "GET");
    return reply({...state, station: {...state.station, url: current}});
  }
  if (path === "settings/general" && !init.body && response.ok) {
    if (refreshing) {
      general++;
      if (fast) await gate;
    }
    return reply({...await response.json(), station_on: true});
  }
  return response;
};
await loaded();
if (order === "unlocked") await unlock();
await load("network", {fresh: true});
await load("voice", {fresh: true});
const speaker = () => $("#set-voice .voice__speaker input");
const network = () => $("#set-network");
const wrap = $(".settings__group[data-id=voice]");
await until(() => speaker()?.value === "77" && shown(speaker()), "rendered A");
const old = speaker(), originalNetwork = network(), before = wrap._readAt;
if (!changeStation) {
  old.focus();
  old.value = "6";
  old.dispatchEvent(new Event("input", {bubbles: true}));
  if (document.activeElement !== old) throw Error("draft focus missing");
}
document.addEventListener("sw:station-changed", () => {
  commits.push({url: core.S.station.url, stale: old.isConnected, picker: !!$("#set-voice select")});
});
await sleep(5200);
const age = Date.now() - before, hash = location.hash, count = reads.length;
refreshing = true;
if (changeStation) current = B;
const full = globalThis.refresh();
let ready;
if (fast) {
  await until(() => general && speaker()?.value === "3" && shown(speaker()), "B before General");
  const input = speaker();
  input.focus();
  if (document.activeElement !== input || wrap._readAt !== before || network() !== originalNetwork) throw Error("B focus before rebuild");
  const adjust = value => {
    input.value = value;
    input.dispatchEvent(new Event("input", {bubbles: true}));
  };
  if (order === "draft" || order === "restored") adjust("6");
  if (order === "restored") adjust("3");
  ready = {input, picker: $("#set-voice select"), body: $("#set-voice .voice__rows")};
  release();
}
await full;
await until(() => general && wrap._readAt > before && network() !== originalNetwork, "quiet groups rebuilt");
const pending = {bReads: reads.filter(x => x === B).length, stale: old.isConnected, picker: !!$("#set-voice select")};
release();
await until(() => speaker() && shown(speaker()), "current visible Voice");
await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
const result = {age, general, commits, pending, writes, states: states.slice(),
        retained: fast && ready.input === speaker() && ready.picker === $("#set-voice select") && ready.body === $("#set-voice .voice__rows"), noNavigation: hash === location.hash && wrap.isConnected,
        current: core.S.station.url, field: network().elements["station.url"].value,
        bReads: reads.filter(x => x === B).length, extra: reads.length - count,
        speaker: speaker()?.value, focused: document.activeElement === speaker(),
        hint: text($("#set-voice .voice__speaker .field__hint")), pickers: document.querySelectorAll("#set-voice select").length};
if (fast) {
  const previous = wrap._readAt, previousNetwork = network();
  await sleep(5200);
  subsequent = true;
  await globalThis.refresh();
  await until(() => wrap._readAt > previous && network() !== previousNetwork && shown(speaker()), "independent refresh");
  result.next = {speaker: speaker().value, bReads: reads.filter(x => x === B).length, focused: document.activeElement === speaker()};
}
return result;
"""
    page = _drive(hub, tmp_path, script.replace("ORDER", order))
    print(page)
    assert page["age"] > 5000 and page["general"] and page["noNavigation"] and not page["writes"]
    assert page["current"] == page["field"] and page["pickers"] == 1
    if order != "same":
        assert page["commits"] == [{"url": "http://b.invalid:5003", "stale": False, "picker": False}]
        assert page["speaker"] == ("6" if order == "draft" else "3") and "8 speakers" in page["hint"]
        assert page["bReads"] == 1
        if order == "pending":
            assert page["pending"] == {"stale": False, "picker": False, "bReads": 1}
        else:
            assert page["retained"] and page["focused"]
            if order == "unlocked":
                assert page["states"] == ["GET", "POST"]
            if order == "draft":
                assert page["next"] == {"speaker": "6", "bReads": 1, "focused": True}
            else:
                assert page["next"]["speaker"] == "4" and page["next"]["bReads"] == 2
    else:
        assert not page["commits"] and page["current"] == "http://a.invalid:5003"
        assert page["speaker"] == "6" and page["focused"] and page["extra"] == 0


@pytest.mark.browser_audit
@pytest.mark.parametrize("scenario", [
    "after", "newer", "again", "before", "switch", "success", "restored", "moved", "retry", "reverted", "retyped",
])
def test_voice_change_survives_quiet_refresh(hub, tmp_path, scenario):
    """Only the current station owns a save reply. Uncommitted edits survive later refreshes."""
    script = PRELUDE + r"""
const scenario="SCENARIO", A="http://a.invalid:5003", B="http://b.invalid:5003";
const raw=window.fetch.bind(window), reply=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{"Content-Type":"application/json"}});
const result={scenario, events:[], samples:{}, posts:[], reads:[], commits:[], blocked:[]};
const log=what=>result.events.push([what,Math.round(performance.now())]);
let release,done=false,current=A,phase="startup",saved=77;
const gate=new Promise(ok=>release=ok);
window.fetch=async(input,init={})=>{
 const u=new URL(typeof input==="string"?input:input.url,location.href);
 const path=u.pathname.replace(/^\/setup\/api\//,""),method=init.method||input.method||"GET";
 if(u.origin!==location.origin){ result.blocked.push("external"); throw Error("external"); }
 if(path==="station/voice"){
   const owner=current;
   const data=()=>({station:true,remote:true,speech:true,speaker:owner===A?saved:3,speaker_range:[0,owner===A?903:7],voice:"Piper, many speakers",speed:owner===A?100:120,volume:50});
   if(method==="GET"){
     const answer=data();result.reads.push([phase,owner,answer.speaker,log("voice GET")]);
     return reply(answer);
   }
   if(method==="POST"){
     const {code,...attempt}=JSON.parse(init.body);
     result.posts.push([owner,attempt,log("attempt")]);
     const retry=scenario==="retry" && result.posts.length===2;
     if((result.posts.length!==1&&!retry)||owner!==A||attempt.speaker!==5){
       result.blocked.push("unexpected save");return reply({error:"unexpected"},400);
     }
     const success=scenario==="success"||retry;
     if(success) saved=5;
     if(["after","switch","newer","moved","reverted","retyped"].includes(scenario))await gate;
     const response=success?reply(data()):reply({error:"speaker refused",field:"speaker",code:"bad_value"},400);
     const parse=response.json.bind(response);
     response.json=async()=>{const value=await parse();result.parsed=log("save JSON "+response.status);
       setTimeout(()=>{done=true;log("save settled");},0);return value;};
     return response;
   }
 }
 if(path.startsWith("station/") || (method!=="GET"&&!["state","backups/list"].includes(path))){
   result.blocked.push([path,method]);return reply({error:"blocked"},403);
 }
 const r=await raw(input,init);
 if(path==="state"){
   const state=await r.json();log("state "+method+" "+current);
   return reply({...state,station:{...state.station,url:current}});
 }
 if(path==="settings/general"&&method==="GET"){
   const data=await r.json();log("general");
   return reply({...data,station_on:true});
 }
 return r;
};
const core=await import("/setup/setup_core.js");
const {callLoadGroup:load}=await import("/setup/setup_settings_ui.js");
const speaker=()=>$("#set-voice .voice__speaker input");
const message=(node)=>text($(".voice__test .result__text",node));
const frames=()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)));
let first,original,wrap;
const sample=key=>{
 const f=speaker(), voice=$("#set-voice"), network=$("#set-network"), active=document.activeElement;
 result.samples[key]={mark:log(key),owner:core.S.station.url,address:network?.elements["station.url"]?.value,
   value:f?.value,focused:f===active,pickerFocused:active===$("#set-voice select"),focus:active.name||active.className||active.tagName,
   enabled:!!f&&!f.disabled&&!f.readOnly,same:first===f,oldConnected:first.isConnected,oldValue:first.value,
   hint:text($(".voice__speaker .field__hint",voice)),message:message(voice),oldMessage:message(original),
   visible:shown($(".voice__test .result__text",voice)),refusal:document.body.innerText.includes("Speaker refused."),
   saved,reads:result.reads.length};
};
const adjust=n=>{
 const f=speaker(); if(f.disabled||f.readOnly||!shown(f))throw Error("draft unavailable");
 f.focus();f.value=n;f.dispatchEvent(new Event("input",{bubbles:true}));
};
async function quiet(name) {
 const at=wrap._readAt, net=$("#set-network");
 const networkAt=$(".settings__group[data-id=network]")._readAt;
 await sleep(Math.max(0,Math.max(at,networkAt)+5200-Date.now()));
 result.events.push(["group ages ms",Date.now()-at,Date.now()-networkAt]);
 phase=name; log(name+" begin");
 await window.refresh();
 await until(()=>wrap._readAt>at && $("#set-network")!==net && shown(speaker()),name+" quiet rebuild");
 await frames();
 sample(name);
}
try{
 await loaded();await unlock();
 await load("network",{fresh:true});
 await until(()=>shown(speaker())&&speaker().value==="77"&&core.S.station.url===A,"initial station A");
 await frames();
 first=speaker();original=$("#set-voice .voice__rows");wrap=$(".settings__group[data-id=voice]");
 document.addEventListener("sw:station-changed",()=>result.commits.push([core.S.station.url,first.isConnected,!!speaker(),log("commit")]));
 sample("initial");
 phase="attempt";adjust("5");first.dispatchEvent(new Event("change",{bubbles:true}));
 await until(()=>result.posts.length,"attempt");sample("attempt");
 if(scenario==="switch")current=B;
 if(["newer","moved","reverted","retyped"].includes(scenario)){
   adjust("6");
   if(scenario==="reverted")adjust("77");
   if(scenario==="retyped")adjust("5");
   if(scenario==="moved")$("#set-voice select").focus();
   sample("draft");
 }
 if(["after","switch","newer","moved","reverted","retyped"].includes(scenario)){
   await quiet("rebuild");
   if(scenario==="switch")speaker().focus();
   sample("beforeReply");log("release");release();
 }
 await until(()=>done,"response");await frames();sample("reply");
 if(["again","restored","retry"].includes(scenario)){
   adjust("5");sample("draft");
   if(scenario==="restored")adjust("77");
   if(scenario==="retry"){
     done=false;first.dispatchEvent(new Event("change",{bubbles:true}));
     await until(()=>done && message(original)==="Saved.","explicit retry");
     sample("accepted");
   }
 }
 await quiet("fresh");
}catch(e){result.failure=String(e).split(";")[0];release();}
return result;
"""
    p = _drive(hub, tmp_path, script.replace("SCENARIO", scenario))
    print(p)
    assert "failure" not in p and not p["blocked"]
    a = "http://a.invalid:5003"
    attempts = 2 if scenario == "retry" else 1
    assert [post[:2] for post in p["posts"]] == [[a, {"speaker": 5}]] * attempts
    s = p["samples"]
    reply, fresh = s["reply"], s["fresh"]
    assert s["initial"]["value"] == "77"
    if scenario == "switch":
        b = "http://b.invalid:5003"
        assert [entry[:3] for entry in p["commits"]] == [[b, False, False]]
        assert s["beforeReply"]["mark"] < p["parsed"] < reply["mark"]
        assert reply["focused"] and not reply["same"] and not reply["refusal"]
        assert reply["value"] == fresh["value"] == "3" and "8 speakers" in reply["hint"]
        assert fresh["owner"] == fresh["address"] == b
        return
    assert fresh["address"] == fresh["owner"] == a and not p["commits"]
    if scenario == "success":
        assert reply["message"] == "Saved." and reply["value"] == fresh["value"] == "5"
        assert fresh["saved"] == 5 and fresh["reads"] == reply["reads"] + 1
        return
    assert reply["saved"] == 77
    if scenario in ("after", "newer", "moved", "reverted", "retyped"):
        prior = s["beforeReply"]
        assert prior["mark"] < p["parsed"] < reply["mark"]
        assert prior["same"] and prior["value"] == ("5" if scenario == "after" else s["draft"]["value"])
        assert prior["reads"] == s["initial"]["reads"]
        assert prior["message"] == "Saving…"
        focus = "pickerFocused" if scenario == "moved" else "focused"
        assert prior[focus] and reply[focus]
    assert reply["refusal"] and reply["visible"] and reply["message"] == "Speaker refused."
    assert reply["value"] == (s["draft"]["value"] if scenario in ("newer", "moved", "retyped") else "77")
    if scenario in ("newer", "again", "moved", "retyped"):
        assert fresh["same"] and fresh["value"] == s["draft"]["value"]
        assert fresh["pickerFocused" if scenario == "moved" else "focused"]
        assert fresh["reads"] == s["draft"]["reads"]
    else:
        assert fresh["reads"] == reply["reads"] + 1
        if scenario == "retry":
            assert s["accepted"]["value"] == fresh["value"] == "5" and fresh["saved"] == 5
        else:
            assert fresh["value"] == "77" and fresh["saved"] == 77


@pytest.mark.browser_audit
@pytest.mark.parametrize("save", ["general", "station", "speech"])
@pytest.mark.parametrize("departure", ["switch", "detach", "refresh", "reenter", "cycle", "current", "renewed", "trust_loss"])
def test_voice_late_code_refusal(hub, tmp_path, save, departure):
    """A departed save can expire its own unlock without prompting on the replacement view."""
    script = PRELUDE + r"""
const general = "SAVE_KIND" === "general", speech = "SAVE_KIND" === "speech", mode = "DEPARTURE", detach = mode === "detach";
const stays = ["current", "renewed"].includes(mode);
const path = general ? "settings/general" : "station/voice";
const A = "http://a.invalid:5003", B = "http://b.invalid:5003";
const raw = window.fetch.bind(window), reply = (data, status=200) => new Response(JSON.stringify(data), {status});
const events = [], writes = [], blocked = [], locks = [], reads = [];
const mark = name => events.push(name);
const out = {events, writes, blocked, locks, reads};
let current = A, release, returned = false;
const gate = new Promise(resolve => { release = resolve; });
document.addEventListener("sw:lock", e => { locks.push(e.detail); mark("lock " + e.detail); });
window.fetch = async (input, init={}) => {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  const key = url.pathname.replace(/^\/setup\/api\//, ""), method = init.method || input.method || "GET";
  if (url.origin !== location.origin) { blocked.push("external"); throw Error("nonlocal"); }
  // The synthetic trust response has no cookie on the disposable Hub. Keep the two
  // Settings groups that read the protected backup list in the same simulated view.
  if (mode === "trust_loss" && key === "backups/list" && method === "POST") {
    mark("synthetic backup list");
    return reply({backups:[], keep_days:30, folder:"/var/backups", password_set:false, backups_stalled:false});
  }
  if (mode === "trust_loss" && key === "trust" && method === "GET") {
    return reply({enabled:true, trusted:true, id:"fixture-station"});
  }
  if (key === path && method === "POST") {
    writes.push(key);
    mark("attempt");
    await gate;
    const denial = reply(mode === "trust_loss" ? {error:"test refusal", trust_gone:true} : {error:"test refusal", field:"code"}, 403);
    const parse = denial.json.bind(denial);
    denial.json = async () => {
      const value = await parse();
      mark("parsed");
      setTimeout(() => { mark("settled"); returned = true; }, 0);
      return value;
    };
    return denial;
  }
  if (key === "station/voice" && method === "GET") {
    reads.push(current);
    return reply({station:true, remote:current===B || !general, speech:true, speed:100, volume:50,
      voice:"Piper, many speakers", speaker:current===A?77:3, speaker_range:[0,current===A?903:7]});
  }
  const devicesRead = detach && method === "POST" && ["stations/requests", "webapp", "trust/list"].includes(key);
  if (key.startsWith("station/") || (method!=="GET" && !devicesRead && !["state","backups/list"].includes(key))) {
    blocked.push(key);
    return reply({error:"unexpected request"},400);
  }
  const response = await raw(input, init);
  if (key === "state") {
    const data = await response.json();
    mark("state " + method);
    return reply({...data, station:{...data.station,url:current}});
  }
  if (key === "settings/general") {
    const g = await response.json();
    return reply({...g, station_on:true, values:{...g.values, "station.tts":"auto", "station.voice":"en_US-libritts_r-medium"}});
  }
  return response;
};
const {callLoadGroup:load} = await import("/setup/setup_settings_ui.js");
const core = await import("/setup/setup_core.js");
const speaker = () => $("#set-voice .voice__speaker input");
const frames = () => new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok)));
await loaded();
if (mode === "trust_loss") await (await import("/setup/setup_trust.js")).loadTrust();
else await unlock();
await load("network", {fresh:true});
await until(() => shown(speaker()) && speaker().value==="77" && core.S.station.url===A, "A rendered");
const original = speaker(), control = general ? $("#set-voice select") : speech ? $("#set-voice .toggle__input") : original;
if (speech) control.checked = false;
else control.value = general ? "one" : "5";
control.dispatchEvent(new Event("input", {bubbles:true}));
control.dispatchEvent(new Event("change", {bubbles:true}));
await until(() => writes.length, "intercepted attempt");
out.initial = SW.lock.state;
const start = locks.length;
if (detach) {
  location.hash = "#devices";
  await until(() => !original.isConnected && $(".coll--paired"), "left Settings");
} else if (!stays) current = B;
await window.refresh();
await until(() => detach ? $(".coll--paired") : stays ? control.isConnected : shown(speaker()) && speaker().value==="3", "replacement");
await frames();
out.refreshLocks = locks.slice(start);
const generation = SW.lock.generation;
if (mode === "refresh") await (await import("/setup/setup_trust.js")).loadTrust();
if (mode === "cycle") SW.setLock("locked");
if (["reenter", "cycle", "renewed"].includes(mode)) await unlock();
out.authorizationEvents = locks.slice(start);
out.replaced = generation !== SW.lock.generation;
const replacement = detach ? $(".coll--paired") : stays ? control : speaker();
if (!detach) replacement.focus();
out.before = {connected:original.isConnected, lock:SW.lock.state, owner:core.S.station.url};
const count = reads.length;
mark("release");
release();
await until(() => returned, "refusal consumed");
await frames();
if (mode === "current") await until(() => $("dialog[open]"), "guard prompt");
out.after = {lock:SW.lock.state, prompt:!!$("dialog[open]"), visible:document.body.innerText.includes("Test refusal"),
  retained:replacement.isConnected, owner:core.S.station.url, extra:reads.length-count,
  checked:speech && control.checked, focused:!detach && document.activeElement===replacement, value:speaker()?.value, address:location.hash};
if (mode === "current") {
  $('[data-action="cancel"]', $("dialog[open]")).click();
  await until(() => !$("dialog[open]"), "guard cancelled");
}
return out;
"""
    page = _drive(hub, tmp_path, script.replace("SAVE_KIND", save).replace("DEPARTURE", departure))
    print(page)
    assert page["writes"] == ["settings/general" if save == "general" else "station/voice"]
    assert not page["blocked"] and not page["refreshLocks"]
    initial = "trusted" if departure == "trust_loss" else "unlocked"
    assert page["initial"] == page["before"]["lock"] == initial and initial in page["locks"]
    stays = departure in ("current", "renewed")
    assert page["before"]["connected"] == stays
    events = page["events"]
    assert events.index("attempt") < events.index("release") < events.index("parsed") < events.index("settled")
    after = page["after"]
    assert after["prompt"] == (departure == "current")
    # After a newer unlock there is no prompt, so the row says why it went back.
    assert after["visible"] == (departure == "renewed") and not after["extra"]
    if save == "speech" and departure == "renewed":
        assert after["checked"]
    assert after["retained"] and after["owner"] == page["before"]["owner"]
    if departure == "detach":
        assert after["address"] == "#devices" and "value" not in after
    elif not stays:
        assert after["value"] == "3" and after["focused"] and after["owner"] == "http://b.invalid:5003"
    renewed = departure in ("reenter", "cycle", "renewed")
    expected = {"cycle": ["locked", "unlocked"], "refresh": ["unlocked"]}
    assert page["authorizationEvents"] == expected.get(departure, ["unlocked"] if renewed else [])
    assert page["replaced"] == renewed
    assert after["lock"] == page["locks"][-1] == ("unlocked" if renewed else "locked")


@pytest.mark.browser_audit
def test_voice_authorization_lifetime(hub, tmp_path):
    """Observe only generation changes and the public lock event, never the unlock value."""
    script = PRELUDE + r"""
const {loadTrust} = await import("/setup/setup_trust.js");
const raw = window.fetch.bind(window), answer = (data, status=200) => new Response(JSON.stringify(data), {status});
let trust = null, checks = 0;
const states = [], blocked = [];
window.fetch = async (url, init={}) => {
  const u = new URL(typeof url === "string" ? url : url.url, location.href);
  const key = u.pathname.replace(/^\/setup\/api\//,"");
  if (u.origin!==location.origin) { blocked.push("external"); throw Error("nonlocal"); }
  if (key==="trust" && !init.body) return answer({enabled:false, trusted:!!trust, id:trust});
  if (key==="code/check") { checks++; return checks===1 ? answer({error:"refused"},403) : answer({ok:true}); }
  if (key==="station/voice") return answer({station:false});
  if (key.startsWith("station/") || (init.body && !["state","backups/list"].includes(key))) {
    blocked.push(key); return answer({error:"blocked"},403);
  }
  return raw(url,init);
};
await loaded();
document.addEventListener("sw:lock", e => states.push(e.detail));
const changes = [];
let before = SW.lock.generation;
function record() {
  changes.push(before !== SW.lock.generation);
  before = SW.lock.generation;
}
await unlock(); record();
await loadTrust(); record();
const attempt = SW_LOCK.unlock(null, null, null, $(".chip--lock"));
const input = await until(() => $('dialog[open] input[type=password]'), "synthetic prompt");
input.value = "__CODE__";
$('dialog[open] [data-action=confirm]').click();
await until(() => checks===1 && text($("dialog[open] .field__error")), "refused check");
$('dialog[open] [data-action=cancel]').click();
await attempt; record();
const reentry = SW_LOCK.unlock(null, null, null, $(".chip--lock"));
const again = await until(() => $('dialog[open] input[type=password]'), "same-state prompt");
again.value = "__CODE__";
$('dialog[open] [data-action=confirm]').click();
await reentry; record();
trust = "fixture-first"; await loadTrust(); record();
await loadTrust(); record();
trust = "fixture-second"; await loadTrust(); record();
trust = null; await loadTrust(); record();
SW.setLock("locked", {quiet:true}); record();
return {changes, states, checks, blocked};
"""
    page = _drive(hub, tmp_path, script)
    print(page)
    assert not page["blocked"] and page["checks"] == 2
    assert page["states"] == ["unlocked"] * 3 + ["trusted"] * 3 + ["locked"] * 2
    assert page["changes"] == [True, False, False, True, True, False, True, True, False]
