// The Settings section's Weigh Station voice group: Speak, Voice, Speaker, Speed, Volume and Test.
import { stateRevision, stationAddress, h, api, needCode, theCode, say, working, hubText } from "./setup_core.js";
import { later } from "./setup_regions.js";
import { followApply } from "./setup_tabs.js";
import { setGroup, sbox, offNote, callPaintList, setSeen } from "./setup_settings_ui.js";

const SW = globalThis.SW;


// ----- the choices of the Voice row: what each one writes -----
// "many" is the default (libritts_r, 904 speakers); "one" is ljspeech; "espeak" writes `tts` only and leaves the voice file as it was
const VOICE_CHOICES = [
  ["many", "settings_voice_choice_many", { "station.tts": "auto", "station.voice": "en_US-libritts_r-medium" }],
  ["one", "settings_voice_choice_one", { "station.tts": "auto", "station.voice": "en_US-ljspeech-medium" }],
  ["espeak", "settings_voice_choice_espeak", { "station.tts": "espeak" }],
];
const REMOTE_VOICE_PAYLOAD = {
  many: { tts: "auto", voice: "en_US-libritts_r-medium" },
  one: { tts: "auto", voice: "en_US-ljspeech-medium" },
  espeak: { tts: "espeak" },
};
const SLIDING = "input";                                         // the event a slider moves with and a number field is typed with
const VOICE_SPEAKERS = 903;                                      // the many-speaker voice has the speakers 0 to 903
const voiceChoiceOf = (v, answerVoice, remote) => {
  if (remote) {
    if (answerVoice === "espeak-ng, robotic, no download") return "espeak";
    if (answerVoice === "Piper, one clear speaker") return "one";
    return "many";
  }
  return v["station.tts"] === "espeak" ? "espeak" : v["station.voice"] === "en_US-ljspeech-medium" ? "one" : "many";
};
const voiceNumber = (v, key, dflt) => (v[key] == null || v[key] === "" || Number.isNaN(Number(v[key])) ? dflt : Number(v[key]));
// the speakers the answer's `speaker_range` [first, last] counts; the many-speaker voice's own when the answer has none
const voiceSpeakerRange = (a) => (Array.isArray(a && a.speaker_range) && a.speaker_range.length >= 2 ? [Number(a.speaker_range[0]), Number(a.speaker_range[1])] : [0, VOICE_SPEAKERS]);
const voiceSpeakerCount = (a) => { const [lo, hi] = voiceSpeakerRange(a); return hi - lo + 1; };
const voiceSpeaker = (v, a) => {
  const [lo, hi] = voiceSpeakerRange(a);
  return /^\d+$/.test(String(v).trim()) && +v >= lo && +v <= hi ? null : SW.t("field_error_range", { min: lo, max: hi });
};


// a refusal of the Test route in words: by its code (busy, off, no_answer), else by the status, else the Hub's own sentence
function voiceTestText(e) {
  if (e.unreachable) return [false, SW.t("common_hub_no_answer")];
  const code = e.data && e.data.code;
  if (code === "busy") return ["warn", SW.t("settings_voice_test_busy")];
  if (code === "off") return ["warn", SW.t("settings_voice_test_off")];
  if (code === "no_answer" || e.status === 502) return [false, SW.t("settings_voice_test_no_answer")];
  return [false, hubText(e.message)];
}

// ----- the group -----
// Only the mounted group follows station changes. Detached groups can be collected.
const voicePanels = new WeakMap(); // rows element -> its { switchStation, reuse }
document.addEventListener("sw:station-changed", () => {
  const body = document.querySelector("#set-voice .voice__rows");
  voicePanels.get(body)?.switchStation();
});

// The view read `G station/voice` needs no code; the controls stay enabled while
// Locked: a change or Test asks for the code in place (needCode), then applies.
export function voiceGroup({ g }) {
  if (!g.station_on) return setGroup("voice", { desc: SW.t("settings_voice_desc"), body: [offNote("settings_voice_off")] });
  // Quiet refresh leaves the current group mounted while General is read.
  // An explicit refresh has already replaced it with a loading indicator.
  const mounted = document.querySelector("#set-voice .voice__rows");
  const panel = voicePanels.get(mounted);
  if (panel?.reuse()) return mounted.closest("#set-voice");
  const body = h("div", { class: "voice__rows" });
  const el = setGroup("voice", { desc: SW.t("settings_voice_desc"), body: [body] });
  let active;                      // the loader of the read that may still paint
  let switchedAt;                  // the state revision whose station change started the last read
  const rendered = new WeakMap();  // control -> the value last read or saved
  const pending = new Set();       // saves without an answer yet
  // An edit may return to its baseline while its previous save is still in flight.
  const save = async (path, payload) => {
    const request = api(path, payload);
    pending.add(request);
    try { return await request; } finally { pending.delete(request); }
  };
  const edited = () => [...body.querySelectorAll("input, select")].some(input =>
    rendered.has(input) && input.value !== rendered.get(input));
  const load = async () => {
    pending.clear();
    if (stationAddress() === null) {
      active?.cancel();
      active = null;
      body.removeAttribute("aria-busy");
      body.replaceChildren();
      return;
    }
    const L = SW.loading(body, { thing: SW.t("settings_voice_desc"), items: 4, onTry: load, title: SW.t("settings_voice_desc") });
    active = L;
    let answer, failure;
    try {
      answer = await api("station/voice");
    } catch (e) {
      failure = e;
    }
    if (active !== L) return;
    active = null;
    if (!body.isConnected) return L.cancel();
    L.done();
    if (failure) {
      body.replaceChildren(SW.errorState({ title: SW.t("settings_voice_desc"), text: hubText(failure.message), level: 3, onTry: load }));
      return;
    }
    // General may have been read or saved again since this group was built.
    body.replaceChildren(...(answer.station === false ? [offNote("settings_voice_off")] : voiceRows((setSeen.g || g).values || {}, answer, rendered, save)));
  };
  voicePanels.set(body, {
    switchStation() {
      switchedAt = stateRevision;
      // The rows are about to go: their focus goes to the group heading, not to the page.
      if (body.contains(document.activeElement)) el.querySelector(".group__title").focus({ preventScroll: true });
      load();
    },
    reuse() {
      // A quick station read may already have finished when General rebuilds this group.
      const sameRefresh = switchedAt === stateRevision;
      switchedAt = undefined;
      return sameRefresh || active || pending.size || edited();
    },
  });
  later(load());
  return el;
}

// the rows, from the settings' Voice values (`v`) and the answer of `G station/voice`: speech, voice, speaker, speed, volume, remote;
// the Voice row shows the choice the settings values give, else the one the answer's voice name gives
function voiceRows(v, a, rendered, save) {
  const remote = !!a.remote, box = sbox();
  const owner = stationAddress(); // the station these rows belong to
  const current = () => box.isConnected && stationAddress() === owner;
  const saved = { choice: voiceChoiceOf({ "station.voice": a.voice, ...v }, a.voice, remote), speaker: voiceNumber(a, "speaker", 0), speed: voiceNumber(a, "speed", 100), volume: voiceNumber(a, "volume", 50) };
  // Whether the shared guard may lock and ask again for this refusal. The guard would reopen a prompt and retry, so a departed
  // save only locks the unlock it was sent with, and a newer unlock is left alone.
  const mayAsk = (error, generation) => {
    const sameGrant = generation === SW.lock.generation;
    // Trust loss is handled by the transport before this check.
    const trustGone = !!error.data?.trust_gone;
    if (!current()) {
      if (error.locked && sameGrant && !trustGone) SW.setLock("locked");
      return false;
    }
    return !!error.locked && (sameGrant || (trustGone && SW.lock.state === "locked"));
  };
  const refused = (error, generation, back) => {
    const ask = mayAsk(error, generation);
    if (!current()) return;
    back();
    if (ask) {
      SW.result(box, null);
      throw error;
    }
    say(box, hubText(error.message), false);
  };
  // one write of the Voice row through settings/general; `back` puts the control back when it was refused or the code was not given
  const put = (values, back, after) => needCode(async () => {
    if (!current()) return;
    working(box, SW.t("common_saving"));
    const generation = SW.lock.generation;
    let r;
    try { r = await save("settings/general", { values, code: theCode() }); } catch (e) {
      return refused(e, generation, back);
    }
    if (!current()) return;
    if (setSeen.g && setSeen.g.values) Object.assign(setSeen.g.values, values);
    say(box, SW.t("common_saved"), true);
    if (after) after(r);
    callPaintList();
  }, back);
  // one write of a value in voice.xml, only the changed one; the Hub refuses a value out of range and `back` puts the control back
  const putVoice = (values, back, after) => needCode(async () => {
    if (!current()) return;
    working(box, SW.t("common_saving"));
    const generation = SW.lock.generation;
    let answer;
    try { answer = await save("station/voice", { ...values, code: theCode() }); } catch (e) {
      return refused(e, generation, back);
    }
    if (!current()) return;
    say(box, SW.t("common_saved"), true);
    if (after) after(answer);
  }, back);

  // A redraw that takes a field out of the page makes the browser report its unfinished value as a change. The commit waits
  // until the redraw is over: a field that is gone then saves nothing and asks for nothing.
  const whenFinished = (control, commit) => control.addEventListener("change", () => queueMicrotask(() => { if (current()) commit(); }));

  const speak = SW.toggle({ label: SW.t("settings_voice_speak"), checked: a.speech !== false,
    apply: async (on) => {
      // An unlock prompt can outlive these rows: nothing is sent to another station.
      if (!current()) throw new Error("");
      const generation = SW.lock.generation;
      try { await save("station/voice", { speech: on, code: theCode() }); } catch (e) {
        throw Object.assign(e, { locked: mayAsk(e, generation), text: () => hubText(e.message) });
      }
      return SW.t("common_saved");
    } });

  // the Voice row: a select of three (a Weigh Station on another computer updates live, with no restart hint)
  const pick = SW.field({ row: true, type: "select", label: SW.t("settings_voice_label"), value: saved.choice, hint: remote ? undefined : SW.t("settings_voice_restarts"),
    options: VOICE_CHOICES.map(([value, key]) => ({ value, label: SW.t(key) })) });

  const speaker = SW.field({ row: true, type: "number", mono: true, label: SW.t("settings_voice_speaker"), hint: SW.t("voice_speaker_hint", { count: voiceSpeakerCount(a) }), value: String(saved.speaker) });
  speaker.classList.add("voice__speaker");
  // Keep region focus independent of number fields added or removed by other Settings groups.
  speaker.dataset.key = "voice-speaker";
  const slider = (key, min, max, step, value, unit) => {
    const f = SW.field({ row: true, type: "range", mono: true, label: SW.t(key), value: String(value), unit: unit || String(value), attrs: { min, max, step } });
    f.classList.add("voice__slider");
    const out = f.querySelector(".field__unit");
    f._control.addEventListener(SLIDING, () => { out.textContent = f._control.value + (unit ? " " + unit : ""); });
    f._show = (n) => { f._control.value = String(n); out.textContent = n + (unit ? " " + unit : ""); };
    f._show(value);
    return f;
  };
  const speed = slider("settings_voice_speed", 50, 200, 10, saved.speed, SW.t("settings_voice_speed_unit"));
  const volume = slider("settings_voice_volume", 0, 100, 1, saved.volume, "");

  const test = SW.btn(SW.t("settings_voice_test"), { action: "voice-test", run: () => press() });
  const rows = [speak, pick, speaker, speed, volume, h("div", { class: "voice__test" }, test, box)];

  const nowChoice = () => pick._control.value;
  const paint = () => { speaker.hidden = nowChoice() !== "many" || (remote && !a.speaker_range); };
  paint();
  if (a.voice_fallback) say(box, SW.t("settings_voice_piper") + " — " + SW.t("common_not_available"), "warn");
  else if (a.voice_unconfirmed) say(box, SW.t("settings_voice_label") + " — " + SW.t("common_unknown"), "warn");

  // each row applies when it changes; a refused one goes back to what was kept
  whenFinished(pick._control, () => {
    const value = pick._control.value, was = saved.choice;
    paint();
    const back = () => { pick._control.value = was; paint(); };
    if (remote) {
      putVoice(REMOTE_VOICE_PAYLOAD[value], back, (answer) => {
        // Rebuild the picker and speaker limits from the model the station actually loaded.
        pick.parentElement?.replaceChildren(...voiceRows(v, answer, rendered, save));
      });
    } else {
      put(VOICE_CHOICES.find((c) => c[0] === value)[2], back, (r) => { saved.choice = value; rendered.set(pick._control, value); followApply(true, r); });
    }
  });
  // Re-entering the submitted number is still a new edit, even when the text matches.
  let speakerEdit = 0;
  speaker._control.addEventListener(SLIDING, () => { speakerEdit++; });
  whenFinished(speaker._control, () => {
    const bad = voiceSpeaker(speaker._control.value, a);
    SW.fieldError(speaker, bad);
    if (bad) return;
    const attempted = speaker._control.value, n = Number(attempted), edit = speakerEdit;
    if (n === saved.speaker) return;
    putVoice({ speaker: n }, () => {
      if (speakerEdit !== edit || speaker._control.value !== attempted) return;
      speaker._control.value = String(saved.speaker);
      SW.fieldError(speaker, null);
    }, () => {
      saved.speaker = n;
      rendered.set(speaker._control, attempted);
    });
  });
  for (const [f, name] of [[speed, "speed"], [volume, "volume"]]) {
    let edits = 0;                  // moves since the rows were painted: a refusal leaves a newer one alone
    f._control.addEventListener(SLIDING, () => { edits++; });
    whenFinished(f._control, () => {                                // let go
      const n = Number(f._control.value), edit = edits;
      if (n === saved[name]) return;
      putVoice({ [name]: n }, () => {
        if (edits === edit && f._control.value === String(n)) f._show(saved[name]);
      }, () => {
        saved[name] = n;
        rendered.set(f._control, String(n));
      });
    });
  }

  // Test plays with the values on the page; right after a Voice change the Weigh Station restarts and does not answer until it is back
  let testing = false;
  async function press() {
    if (testing) return;
    const speakerBad = !speaker.hidden && voiceSpeaker(speaker._control.value, a);
    if (speakerBad) { SW.fieldError(speaker, speakerBad); speaker._control.focus(); return; }
    testing = true;
    try {
      const sent = { speed: Number(speed._control.value), volume: Number(volume._control.value) };
      if (!speaker.hidden) sent.speaker = Number(speaker._control.value);
      await needCode(async () => {
        if (!current()) return;
        working(box, SW.t("common_testing"));
        const generation = SW.lock.generation;
        try {
          await api("station/voice/test", { ...sent, code: theCode() });
          say(box, SW.t("settings_voice_test_ok"), true);
        } catch (e) {
          if (e.locked || !current()) return refused(e, generation, () => {});
          const [kind, text] = voiceTestText(e);
          say(box, text, kind);
        }
      });
    } finally { testing = false; }
  }
  for (const field of [pick, speaker, speed, volume]) rendered.set(field._control, field._control.value);
  return rows;
}
