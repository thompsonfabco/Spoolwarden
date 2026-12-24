// The state of the Hub's database, for the setup page's Overview and the phone web app's "Hub at a glance"
// (docs/architecture/datastore-mode.md, "Status for the interfaces"). It reads when it is made, on Try again, when the
// page is shown again and when the caller says so: never on a timer. The 15 s timer only rewrites ages already on screen.
// An answer it does not understand is never told as healthy.
import { announce, btn, h, icon, status, t, uid } from "./components.js";

const FORMAT = 1;                              // the only answer format this page reads
const OLD_S = 300;                             // from this age on every answer says how old it is
const EXPECTED_S = 3600;                       // a running move explains a silent Hub for this long, no longer
const TICK_MS = 15000;                         // how often the ages on screen are rewritten
const WAIT_MS = 30000;                         // a read that takes longer counts as not reached
const MODES = ["HOME", "LEGACY_SPLIT", "MIGRATING", "ENTERPRISE_PG", "RECOVERY_REQUIRED"];    // every mode there is
const HEALTHY = ["HOME", "LEGACY_SPLIT", "ENTERPRISE_PG"];    // the modes that are well without a reason
const PARTS = ["inventory", "listener", "schema", "privileges"];    // what the answer's components name
const STATES = { ok: "status_ok", failed: "datastore_web_failed", unchecked: "datastore_unchecked" };    // part states
const ENDED = ["finished", "abandoned"];       // phases after which nothing moves any more
const UNANSWERED = "hub_unanswered";           // the web unit answered, the Hub behind it did not
const STOPPED = "conversion_stopped";          // a move that ended early: nobody is told to wait for it

const age = (s) => (s < 60 ? t("common_age_seconds", { count: s }) : s < 3600 ? t("common_age_minutes", { count: Math.floor(s / 60) })
  : s < 172800 ? t("common_age_hours", { count: Math.floor(s / 3600) }) : t("datastore_web_days", { count: Math.floor(s / 86400) }));
// the catalogue's text of a key, or `other` when this page has none
const known = (key, vars, other) => { const v = t(key, vars); return v === key ? other : v; };
const number = (v) => typeof v === "number" && v >= 0;

function understood(a) {
  if (!a || typeof a !== "object" || a.format !== FORMAT || typeof a.available !== "boolean" || !MODES.includes(a.mode)) return false;
  if (typeof a.reason !== "string" || typeof a.action !== "string" || typeof a.action_id !== "string") return false;
  if (!a.reason && !HEALTHY.includes(a.mode)) return false;
  if (!a.available) return true;
  const parts = a.components;
  if (!parts || PARTS.some((p) => !Object.hasOwn(STATES, parts[p]))) return false;
  if (a.progress === "available") return known("datastore_status_phase_" + a.phase, {}, "") !== "" && number(a.observed_age_s);
  return a.progress === "none" || a.progress === "unavailable";
}
// the server tells a move that runs as "migrating", or with no reason at all; a move that has stopped has another reason
const running = (a) => a.reason === "migrating" || (!a.reason && a.progress === "available" && !ENDED.includes(a.phase));
// a sentence of the catalogue begins in lower case (the command line writes it after "fix:"); a page starts it large
const capital = (s) => (s.startsWith("`") ? s : s.slice(0, 1).toLocaleUpperCase() + s.slice(1));
// the Hub answered that its database is busy: a reason of its own (a stopped move, a restore) is told instead
const busy = (a) => a.busy === true && (!a.reason || a.reason === UNANSWERED);
const quiet = (a) => !busy(a) && !a.reason && !running(a) && (!a.available || (a.progress !== "unavailable" && !PARTS.some((p) => a.components[p] === "failed")));

// a command with Copy, as the pages show every command
function command(text) {
  const cap = uid("cap");
  return h("figure", { class: "code" },
    h("pre", { class: "code__text", tabindex: "0", "aria-labelledby": cap }, h("code", { text })),
    h("figcaption", { class: "code__bar" }, h("span", { class: "code__caption mono", id: cap, text: t("overview_command") }),
      h("span", { class: "result", role: "status" }),
      h("button", { class: "btn btn--ghost", type: "button", "data-action": "copy", "aria-label": t("common_copy_named", { name: t("overview_command_name"), value: text }) },
        icon("copy", "icon--s"), t("common_copy"))));
}
// a sentence whose `quoted` parts are code, and under it each whole command of `source` with Copy
function advice(sentence, source) {
  const parts = capital(sentence).split("`").map((piece, i) => (i % 2 ? h("code", { text: piece }) : piece));
  const quoted = source.split("`").filter((_, i) => i % 2).filter((c) => /^(sudo|systemctl) /.test(c));
  const commands = quoted.length ? quoted : (source.match(/sudo [^();,`]+/g) || []).map((c) => c.trim());
  return [h("p", { class: "datastore__advice" }, parts), ...commands.map(command)];
}

// whole seconds since `at`
const elapsed = (at) => Math.max(0, Math.floor((Date.now() - at) / 1000));
// a node whose text is written again as time passes; `write` gives "" to hide it
function aged(ages, tag, cls, write) {
  const el = h(tag, { class: cls });
  const paint = () => { const v = write(); if (el.textContent !== v) el.textContent = v; el.hidden = !v; };
  ages.push(paint);
  paint();
  return el;
}
const modeName = (a) => t("datastore_mode_" + a.mode.toLowerCase());
const readLine = (ages, at) => aged(ages, "p", "muted datastore__age", () => (elapsed(at) < OLD_S ? "" : t("datastore_web_read", { age: age(elapsed(at)) })));
const line = (text, cls = "") => h("p", { class: cls, text });

function details(ages, a, at) {
  const out = [line(t("datastore_mode_label") + ": " + modeName(a), "datastore__mode")];
  if (a.reason) {
    out.unshift(line(known("datastore_status_reason_" + a.reason, {}, typeof a.message === "string" && a.message ? a.message : t("datastore_web_unknown")), "datastore__reason"));
  }
  if (running(a) && a.reason !== "migrating") out.push(line(t("datastore_web_wait"), "datastore__wait"));
  if (a.reason || a.action) {
    const id = a.action_id.replace(/\./g, "_");
    const text = known("datastore_status_action_" + id, { unit: a.unit }, a.action);
    if (text) out.push(h("h3", { text: t("datastore_web_todo") }), ...advice(text, a.action));
  } else if (a.mode === "LEGACY_SPLIT") {
    const text = t("datastore_status_action_legacy_split");
    out.push(...advice(text, text));
  }
  if (a.progress === "unavailable") out.push(line(t("datastore_status_unavailable"), "datastore__progress"));
  if (a.progress === "available" && !(ENDED.includes(a.phase) && !a.reason)) {
    out.push(h("h3", { text: t("datastore_move") }), line(t("datastore_status_phase_" + a.phase), "datastore__progress"));
    if (number(a.done) && number(a.total) && a.total) {
      const count = t("datastore_count", { done: a.done, total: a.total });
      out.push(h("p", {}, h("progress", { max: a.total, value: a.done, "aria-label": t("datastore_status_phase_" + a.phase) }), " ", count));
    }
    out.push(aged(ages, "p", "muted", () => t("datastore_web_read", { age: age(a.observed_age_s + elapsed(at)) })));
  }
  const parts = a.components;
  if (parts && PARTS.some((p) => parts[p] !== "unchecked")) {
    const state = (p) => (p === "listener" && a.reason === "listener_pending" ? "datastore_web_waiting" : STATES[parts[p]]);
    out.push(h("h3", { text: t("datastore_web_parts") }),
      h("ul", { class: "datastore__parts" }, PARTS.map((p) => h("li", { "data-part": p, text: t("datastore_part_" + p) + ": " + t(state(p)) }))));
  }
  if (number(a.backup_age_s)) out.push(aged(ages, "p", "muted", () => t("datastore_web_backup", { age: age(a.backup_age_s + elapsed(at)) })));
  return out;
}

// the body of an answer: one quiet line when all is well
function body(ages, a, at) {
  if (!understood(a)) return [line(t("datastore_web_unknown"), "datastore__reason")];
  if (busy(a)) return [line(t("ent_db_busy"), "datastore__reason"), line(t("datastore_mode_label") + ": " + modeName(a), "datastore__mode"),
    h("h3", { text: t("datastore_web_todo") }), ...advice(t("datastore_app_action_busy"), "")];
  if (!quiet(a)) return details(ages, a, at);
  const out = [line(t("datastore_ok", { mode: modeName(a) }), "muted datastore__ok")];
  if (a.mode === "LEGACY_SPLIT") {
    const text = t("datastore_status_action_legacy_split");
    out.push(...advice(text, text));
  }
  return out;
}

export function databaseStatus({ load, box = "card", heading = "" }) {
  const root = h("section", { class: "datastore", "aria-label": t("datastore_title"), "data-state": "loading" });
  let last = null, trouble = "", answer = null, readNo = 0, ages = [], said = "", timer = 0;

  function paint() {
    ages = [];
    const nodes = [];
    let state = "ok", moving = false;    // moving: a move runs, or ran when the Hub fell silent a short while ago
    if (trouble) {
      state = trouble;
      nodes.push(line(t(trouble === "unreached" ? (last ? "datastore_unreached_now" : "datastore_unreached") : "datastore_no_word"), "datastore__reason"));
      if (last) {
        const { a, at } = last;
        nodes.push(aged(ages, "p", "muted", () => t("datastore_said", { age: age(elapsed(at)) })));
        moving = trouble === "unreached" && running(a) && elapsed(at) < EXPECTED_S;
        if (trouble === "unreached" && running(a)) nodes.push(aged(ages, "p", "", () => (elapsed(at) < EXPECTED_S ? t("datastore_expected") : "")));
        nodes.push(...body(ages, a, at));
      }
    } else {
      const { a, at } = answer;
      moving = understood(a) && running(a);
      state = !understood(a) ? "unknown" : quiet(a) ? "ok" : moving ? "moving" : "look";
      nodes.push(...body(ages, a, at), readLine(ages, at));
      if (understood(a) && a.reason === UNANSWERED && last && running(last.a)) {
        nodes.push(aged(ages, "p", "", () => (elapsed(last.at) < EXPECTED_S ? t("datastore_expected") : "")));
      }
    }
    if (state !== "ok") {
      nodes.unshift(h("h2", { class: heading, text: t("datastore_title") }), status(moving ? "running" : "needs_look", { small: true }));
      nodes.push(h("div", { class: "actions" }, btn(t("common_try_again"), { action: "datastore-again", run: read })));
    }
    root.className = "datastore" + (state === "ok" ? "" : " " + box);
    root.dataset.state = state;
    root.replaceChildren(...nodes);
    const head = root.querySelector(".datastore__reason, .datastore__ok");
    const now = head ? head.textContent : "";
    if (said && now && now !== said) announce(now);
    said = now;
  }

  async function read() {
    const mine = ++readNo;
    let timeout = 0;
    try {
      const a = await Promise.race([load(), new Promise((_, no) => { timeout = setTimeout(() => no(Object.assign(new Error(), { timeout: true })), WAIT_MS); })]);
      if (mine !== readNo) return;
      answer = { a, at: Date.now() };
      trouble = "";
      if (understood(a) && a.reason !== UNANSWERED) last = answer;
    } catch (e) {
      if (mine !== readNo) return;
      // "not reached" only without an answer of the Hub: a refusal is an answer
      const gateway = [502, 503, 504].includes(e && e.status) && !(e.data && (e.data.error || e.data.message));
      trouble = (e && (e.unreachable || e.timeout)) || gateway ? "unreached" : "silent";
    } finally {
      clearTimeout(timeout);
    }
    paint();
  }

  const stop = () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", shown);
    window.removeEventListener("pageshow", again);
  };
  // a page that slept reads again, and says at once how old what it still shows is
  const again = () => (root.isConnected ? (ages.forEach((f) => f()), read()) : stop());
  const shown = () => { if (!document.hidden) again(); };
  document.addEventListener("visibilitychange", shown);
  window.addEventListener("pageshow", again);
  timer = setInterval(() => (root.isConnected ? ages.forEach((f) => f()) : stop()), TICK_MS);
  root.refresh = read;
  read();
  return root;
}
