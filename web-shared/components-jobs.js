// Spoolwarden shared components, the job addition (the design, components 8.4, 8.5; the design, Hub page 3.5 to 3.7):
// only by the Hub page (the web app starts no jobs). Exports create() and sets globalThis.SW_JOBS.
// Text from the Hub goes in as textContent, never as markup.
import {
  ANNOUNCE_DELAY_MS,
  JOB_BACK_HIDE_MS,
  JOB_DOWN_PROBE_MS,
  JOB_LATE_POLL_MS,
  JOB_POLL_MS,
  JOB_RESTART_LATE_MS,
  JOB_RESTART_POLL_MS,
  JOB_RESTART_SWITCH_MS,
  JOB_START_WAIT_MS,
  JOB_STATUS_WORD,
  JOB_UPDATED_TOAST_MS,
} from "./constants.js";
import {
  announce,
  banner,
  btn,
  busy,
  configure,
  disable,
  h,
  icon,
  iconBtn,
  idle,
  lock,
  phone,
  progress,
  result,
  setProgress,
  shape,
  spinner,
  status,
  t,
  toast,
} from "./components.js";

const doc = document, $ = (s, r = doc) => r.querySelector(s), E = (tag, cls, ...kids) => h(tag, { class: cls }, ...kids);
const NAMED = new Set(["backup", "restore", "apply", "update", "rollback", "check", "library_update", "library_rollback", "remote_issue",
  "station_pair", "reader_setup", "port_change"]);
const RESTARTS = new Set(["apply", "update", "rollback", "restore"]);    // jobs that restart the Hub (8.4, "Error")
const titleOf = (name) => t(NAMED.has(name) ? "job_title_" + name : "job_title_other");
const clock = (s) => (s < 60 ? t("job_time_seconds", { seconds: s }) : t("job_time_minutes", { minutes: Math.floor(s / 60), seconds: s % 60 }));
const newest = (text) => text.trimEnd().split("\n").pop().replace(/^==> /, "");
// a text with `code` parts (restart_timeout_line) as nodes
const parts = (s) => s.split("`").map((p, i) => (i % 2 ? E("code", "mono", p) : p));
// a log line that asks something of the owner (Klipper compatibility: moonraker_takeover.RESTART_NOTE, a line to set)
const ASKS = /restart Klipper \(`RESTART` in the console\)|^On .+, set: /m;
const UPDATED = "sw.updated";
const RESTORED = "sw.restore";      // the tab keeps the run of a restore it followed, so that a reload can show its result
const keep = (id) => { try { if (id) sessionStorage.setItem(RESTORED, id); else sessionStorage.removeItem(RESTORED); } catch (e) { /* not kept */ } };

// create({job(from), state(), version(), knownRun(), banners(), logUnit(name), logPlace(name), wholeLog(box, run, current), onEnd(reply, title), onBack()}) -> {strip, chip, follow,
// recall, restart, down, up}. job and state are the page's own requests (they throw an error with `unreachable` or `status`); version() is the
// version the page was loaded with; knownRun() the run of the newest job log the page has heard of (null: none); banners() the
// element the not-answering banner goes at the top of; logUnit(name) the unit under which Service logs list that job's log, and logPlace(name)
// the address that opens it there; wholeLog(box, run, current)
// passes the lock and resolves with the whole log's text of that run (null when cancelled; current() is false once the strip shows another run); onEnd runs once when a job has ended; onBack
// when the Hub answers again after a restart or after not answering.
export function create(o) {
  const say = h("span", { class: "sr", role: "status" });                // the only live part: the start and the end, never a step
  const badge = E("span", "job__badge"), title = E("span", "job__title"), line = E("span", "job__step mono");
  const toggle = h("button", { class: "btn btn--ghost btn--icon job__toggle", type: "button", "aria-expanded": "false", "aria-controls": "job-log",
    "aria-label": t("job_log_show"), on: { click: () => (collapsed() ? open(true) : logShown(log.hidden)) } }, icon("chevron"));
  const hide = iconBtn("close", t("job_hide"), { run: () => (phone() ? strip.setAttribute("data-collapsed", "") : (strip.hidden = true, chip.setAttribute("aria-expanded", "false"))) });
  const close = iconBtn("close", t("job_close"), { run: () => { keep(null); if (reading) reading.open = false; strip.hidden = chip.hidden = true; const t1 = $("main h1"); if (t1) t1.focus({ preventScroll: true }); } });
  const lost = h("p", { class: "job__lost", hidden: true }, shape("s-triangle"), t("job_lost_touch"));
  const log = h("pre", { class: "job__log", id: "job-log", tabindex: "0", "aria-label": t("job_log_label"), hidden: true });
  const whole = btn(t("job_show_whole_log"), { run: () => wholeLog() }), box = h("div", { class: "result result--block", role: "status" });
  const foot = E("div", "job__foot", whole, E("p", "job__note muted", t("job_hidden_note")), box);
  const lateFoot = h("div", { class: "job__foot", hidden: true }, btn(t("restart_reload"), { run: () => location.reload() }));
  const place = h("a", { class: "btn btn--ghost", text: t("job_open_log") }), placeFoot = h("div", { class: "job__foot", hidden: true }, place);
  const strip = h("section", { class: "job", id: "job", "aria-label": t("job_label"), hidden: true }, E("div", "job__head", E("div", "job__text", say, badge, " ", title, line), toggle, hide, close),
    lost, log, foot, placeFoot, lateFoot);
  let bar = null, barKey = "";
  const chip = h("button", { class: "chip chip--job", type: "button", "aria-controls": "job", "aria-expanded": "false", hidden: true, on: { click: () => open(true) } });
  const collapsed = () => strip.hasAttribute("data-collapsed");
  const logShown = (on) => { if (!on && reading) reading.open = false; log.hidden = !on; toggle.setAttribute("aria-expanded", String(on)); toggle.setAttribute("aria-label", t("job_log_show")); };
  // the chip, the collapsed bar or a hidden strip opens the strip with the log expanded, focus on the log toggle (2.2)
  function open(focus) {
    strip.hidden = false; strip.removeAttribute("data-collapsed"); chip.setAttribute("aria-expanded", "true"); logShown(true);
    if (focus) toggle.focus();
  }
  const announceLive = (text) => { say.textContent = ""; setTimeout(() => { say.textContent = text; }, ANNOUNCE_DELAY_MS); };

  // what the strip shows: {st, word, title, line, value, text, lost, ended}; value null is the indeterminate bar
  function paint(v) {
    strip.dataset.state = v.st;
    badge.replaceChildren(status(v.word));
    title.textContent = v.title;
    line.replaceChildren(...(Array.isArray(v.line) ? v.line : [v.line]));
    line.title = line.textContent;
    const key = `${v.value == null}|${v.failed}`;
    if (key !== barKey) {
      const el = progress({ name: t("job_progress_label", { title: v.title }), value: v.value || 0, indeterminate: v.value == null, failed: v.failed, valuetext: v.text });
      bar ? bar.replaceWith(el) : strip.querySelector(".job__head").after(el);
      bar = el; barKey = key;
    } else if (v.value != null) setProgress(bar, v.value, v.text);
    lost.hidden = !v.lost;
    const job = !!v.job;
    hide.hidden = v.st !== "running"; close.hidden = !(job && v.ended);
    toggle.hidden = !job;
    if (!job) logShown(false);
    foot.hidden = !(job && (v.ended || !log.hidden)) || v.st === "unknown";
    lateFoot.hidden = v.st !== "late";
    placeFoot.hidden = !v.place;
    if (v.place) place.href = v.place;
    disable(whole, v.ended ? null : t("job_log_disabled"));
    // the top-bar indicator mirrors it (only a job's own states, 2.2)
    chip.hidden = !job;
    if (job) {
      chip.dataset.state = v.st;
      chip.setAttribute("aria-label", t("topbar_job_name", { title: v.title, state: t(JOB_STATUS_WORD[v.st] || "status_running").toLocaleLowerCase() }));
      chip.replaceChildren(v.st === "running" ? spinner() : shape(v.st === "failed" ? "s-octagon" : v.st === "unknown" ? "s-triangle" : "s-filled"), E("span", "chip__word", v.title));
    }
  }

  // ----- following a job (8.4 "Behaviour") -----
  // run is the Hub's id of the run on screen (null: none known). turn counts the logs the strip has started over: an answer asked for in an earlier one is dropped
  let from = 0, name = null, run = null, turn = 0, live = false, text = "", stepKey = "", stepAt = 0, ended = false;
  let pendingName = null;       // a job known from the action or running state, before its first job answer
  // the run a press on this page started, until its end is told (until seen, the log on the Hub is an earlier job's): {name,
  // id: the Hub's id of it (null: it gave none), before: the run known at the press, until: how long its log may take to appear,
  // seen: its log is on screen, end: the answer that had its end, done: is told the end once}
  let want = null;
  let missed = null, lateTimer = 0;       // the run that the page has said has no result, as `want` (done: is told its end if it comes), and the next slow question for it
  const isWanted = (r) => (want.id ? r.run === want.id : !!r.name && (!want.name || r.name === want.name) && !(r.run && r.run === want.before));
  const told = (end) => { const f = want && want.done; want = null; if (f) f(end); };
  const endOf = (r) => ({ state: !r.lost && r.exit === 0 ? "done" : "failed" });
  // a start whose reply named no run is not known well enough to name its unit
  const noResult = (w) => (w.id && w.name ? t("job_no_result", { title: titleOf(w.name), unit: o.logUnit ? o.logUnit(w.name) : "" }) : t("job_no_result_unnamed"));
  const waiting = () => paint(last = { st: "running", word: "running", title: titleOf(want.name), line: t("job_waiting"), job: true, ended: false, failed: false, lost: false, value: null, text: null });
  function view(r) {
    const ttl = titleOf(r.name), failed = !r.running && (r.lost || r.exit !== 0), st = r.running ? "running" : failed ? "failed" : "done";
    const s = r.step, key = s ? "s" + s.index : "n", counted = !!s;
    if (key !== stepKey) { stepKey = key; stepAt = Date.now(); }
    let l = counted ? t("job_step", { step: s.index, total: s.count, text: s.text }) : newest(text);
    const secs = Math.floor((Date.now() - stepAt) / 1000);
    if (r.running && secs >= 10) l = t("job_step_elapsed", { line: l, time: clock(secs) });
    if (!r.running) l = r.lost ? t("job_failed_stopped", { title: ttl }) : failed ? t("job_failed", { title: ttl }) : t("job_done", { title: ttl });
    return { st, word: st, title: ttl, line: l, job: true, ended: !r.running, failed, lost: false,
      value: r.running ? (r.progress == null ? null : r.progress) : (failed ? (r.progress == null ? 1 : r.progress) : 1),
      text: counted ? t("progress_step", { step: s.index, total: s.count }) : null };
  }
  let reading = null;           // the whole-log read in progress: {open: show the log when it arrives}
  function startOver() {
    turn++; from = 0; run = null; text = ""; log.textContent = ""; stepKey = "";
    if (reading) { reading = null; idle(whole); }
    result(box, null);
  }
  // whether `r` is about another log than the one on screen. A port change has no id until its second line is written.
  const otherLog = (r) => r.next < from || !!(name && r.name) && (r.name !== name || ((r.run || null) !== run && !(run === null && r.name === "port_change")));
  let last = null, restartTimer = 0, bannerEl = null, timer = 0;
  async function tick() {
    const mine = turn;
    let r;
    try { r = await o.job(from); }
    catch (e) {
      if (mine !== turn) return tick();
      // a release without this route answers 404: reload
      if (e.status === 404) { location.reload(); return; }
      if (e.unreachable && RESTARTS.has(name || pendingName)) { restart(null, true); return; }
      // signed out (a restore brought back the accounts): the job's answer is refused, the state still says how the run ended
      if ((e.status === 401 || e.status === 403) && name) {
        let a = null;
        try { a = (await o.state()).apply; } catch (x) { /* asked again */ }
        if (mine !== turn) return tick();
        if (a && a.name === name && (a.run || null) === run) {
          if (a.running) { if (last) paint(last); setTimeout(tick, JOB_POLL_MS); return; }   // still this job: its box, not "The Hub is back"
          last = view(a); paint(last); live = false; finish(a);
          return;
        }
      }
      if (last) paint({ ...last, lost: true });
      setTimeout(tick, JOB_POLL_MS);
      return;
    }
    if (mine !== turn) return tick();       // the strip follows a newer job now: ask for that one
    if (o.version() && r.version !== o.version()) { remember(r.version); location.reload(); return; }   // the new release's own page
    if (want && !want.seen && !isWanted(r)) {
      if (Date.now() < want.until) { waiting(); setTimeout(tick, JOB_POLL_MS); } else neverSeen(r);
      return;
    }
    if (want && !otherLog(r)) { want.seen = true; if (!r.running) want.end = r; }
    if (r.name || !r.running) pendingName = null;
    if (otherLog(r)) {    // another job started over
      if (want && want.end) finish(want.end);
      else if (want) { const end = noResult(want); toast(end, "warn"); told({ state: "unknown", text: end }); }      // its end was never read
      startOver(); name = r.name; run = r.run || null;
      begin(r);
      setTimeout(tick, JOB_RESTART_SWITCH_MS);
      return;
    }
    if (!r.name && !r.running) { live = false; return; }       // no job has run yet
    if (!name) begin(r);
    name = r.name; run = r.run || run;
    if (name === "restore" && run) keep(run);
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
    if (r.text) { text += r.text; log.textContent += r.text; }
    from = r.next;
    if (atEnd) log.scrollTop = log.scrollHeight;
    last = view(r);
    paint(last);
    if (r.running || r.text) { setTimeout(tick, JOB_POLL_MS); return; }
    live = false;
    finish(r);
  }
  function begin(r) {
    announceLive(t("job_started", { title: titleOf(r.name) }));
    ended = false;
  }
  // No log of the started run came: it never ran, it starts late, or a newer job's log took its place between two polls. r is the log that is there.
  // Whoever waits is told so, with a promise of the real end (`later`), which is kept only if that comes. Without the run's id nobody can
  // tell its log from another job's later on, so then the page does not ask again and leads to no log.
  function neverSeen(r) {
    const end = noResult(want), w = want;
    let found;
    const later = w.id ? new Promise((res) => { found = res; }) : null;
    live = false; ended = true; pendingName = null; last = null;
    paint({ st: "unknown", word: "needs_look", title: titleOf(want.name), line: end, job: true, ended: true, failed: false, lost: false, value: 0, text: null, place: w.id && w.name && o.logPlace ? o.logPlace(w.name) : null });
    announceLive(end);
    toast(end, "warn").setAttribute("aria-hidden", "true");
    if (o.onEnd) o.onEnd(null, titleOf(want.name));
    told({ state: "unknown", text: end, later });
    missed = w.id ? { ...w, done: found } : null;
    if (missed && !r.running && !(w.before && r.run && r.run !== w.before)) askLate(logKey(r));
  }
  const logKey = (r) => [r.name, r.run, r.running].join(" ");
  // Asks slowly for the missed run, until its log is there, another job has started (the log is not `stood` any more) or the strip follows something else.
  function askLate(stood) {
    const mine = turn;
    lateTimer = setTimeout(async () => {
      let r = null;
      try { r = await o.job(Number.MAX_SAFE_INTEGER); } catch (e) { /* the Hub is away: asked again */ }      // which log it is, without its text
      if (mine !== turn || live) return;
      want = missed;
      const came = r && isWanted(r);
      if (!came) want = null;
      if (came) {
        startOver(); name = null; ended = false; live = true;
        tick();
      } else if (!r || logKey(r) === stood) askLate(stood);
    }, JOB_LATE_POLL_MS);
  }
  function finish(r) {
    if (ended) return;
    ended = true;
    const ttl = titleOf(r.name), ok = !r.lost && r.exit === 0, end = ok ? t("job_done", { title: ttl }) : r.lost ? t("job_failed_stopped", { title: ttl }) : t("job_failed", { title: ttl });
    announceLive(end);
    // the toast repeats the end line for the eye; the strip's status area is what is announced
    const tt = toast(ok ? end : t("job_failed_toast", { title: ttl }), ok ? "ok" : "bad");
    tt.setAttribute("aria-hidden", "true");
    if (ASKS.test(text)) { open(false); log.scrollTop = log.scrollHeight; }   // not left in a closed log
    if (o.onEnd) o.onEnd(r, ttl);
    if (missed && missed.id && missed.id === r.run) missed.done(endOf(r));       // a refresh of the page may have found it before the slow question did
    told(endOf(r));
  }
  // A fresh follow is a press that started a job: only that run's log is shown, from its top. expected is the job name when the caller knows it,
  // started the Hub's {name, run} for it, done is told its end once: {state: done, failed or unknown, text: what to say when unknown}.
  function follow(fresh, expected, started, done) {
    expected = expected || (started && started.name);
    const idle = !live && !restartTimer;
    if (fresh) {
      missed = null;
      if (want) told(want.end ? endOf(want.end) : { state: "unknown", text: noResult(want) });       // a newer press takes the strip
      want = { name: expected, id: (started && started.run) || null, before: run || (o.knownRun && o.knownRun()) || null, until: Date.now() + JOB_START_WAIT_MS, seen: false, done };
    }
    const newJob = fresh || (idle && expected && (ended || (name && expected !== name)));
    if (newJob) {
      startOver(); name = null; ended = false; last = null; putBack = null;
      lost.hidden = true;
    }
    if (fresh) { strip.hidden = false; strip.removeAttribute("data-collapsed"); if (!restartTimer) waiting(); }
    if (fresh || idle) pendingName = expected || null;
    if (!idle) return;
    clearTimeout(lateTimer);
    live = true;
    tick();
  }

  // After a reload: the result of the restore this tab followed, from the state's `apply`, under the top-bar indicator
  function recall(a) {
    let kept = null;
    try { kept = sessionStorage.getItem(RESTORED); } catch (e) { /* nothing kept */ }
    if (name || pendingName || !a || a.running || !a.run || a.run !== kept) return;
    name = a.name; run = a.run; ended = true; last = view(a); paint(last);
  }

  // ----- the Hub is restarting (8.5) -----
  const shellEl = () => $(".shell");
  let held = [];
  const reason = h("span", { class: "sr", id: "restart-reason", text: t("common_wait_hub_back") });
  function writes(off) {
    for (const b of held) { b.removeAttribute("aria-disabled"); b.removeAttribute("aria-describedby"); b._refused = null; }
    held = [];
    if (!off) { reason.remove(); return; }
    strip.append(reason);
    for (const b of doc.querySelectorAll("main button:not([aria-disabled])")) {
      b.setAttribute("aria-disabled", "true"); b.setAttribute("aria-describedby", reason.id); b._refused = () => announce(t("common_wait_hub_back"));
      held.push(b);
    }
  }
  let backs = [];
  let putBack = null;          // the box of a restore's result, to be put back after a restart: {hidden}
  // restart(done, fromJob): the Hub restarts (a save replied `restarts`, or the job poll failed during a job that restarts it).
  // done runs when it answers again.
  function restart(done, fromJob) {
    if (done) backs.push(done);
    if (restartTimer) return;
    if (bannerEl) { bannerEl.remove(); bannerEl = null; clearInterval(timer); }       // the failed request that led here said "cannot reach" first
    if (fromJob) live = false;
    if (ended && name === "restore" && !chip.hidden && chip.dataset.state !== "restarting") putBack = { hidden: strip.hidden };
    const since = Date.now(), shown = strip.dataset.state === "running";
    const sh = shellEl();
    if (sh) sh.dataset.state = "restarting";
    doc.dispatchEvent(new CustomEvent("sw:restart", { detail: false }));      // the top bar says the same; true: too long
    writes(true);
    paint({ st: "restarting", word: "running", title: t("restart_title"), line: t("restart_line"), value: null, job: false });
    strip.hidden = false; chip.hidden = false;
    chip.dataset.state = "restarting";
    chip.setAttribute("aria-label", t("topbar_job_name", { title: t("restart_title"), state: t("status_running").toLocaleLowerCase() }));
    chip.replaceChildren(spinner(), E("span", "chip__word", t("restart_title")));
    announceLive(t("restart_title") + ". " + t("restart_line"));
    let lateShown = false;
    const ask = async () => {
      let r = null;
      try { r = await o.state(); } catch (e) { /* no answer yet */ }
      if (!r) {
        if (!lateShown && Date.now() - since > JOB_RESTART_LATE_MS) {
          lateShown = true;
          doc.dispatchEvent(new CustomEvent("sw:restart", { detail: true }));
          paint({ st: "late", word: "needs_look", title: t("restart_timeout_title"), line: parts(t("restart_timeout_line")), value: null, job: false });
        }
        restartTimer = setTimeout(ask, JOB_RESTART_POLL_MS);
        return;
      }
      restartTimer = 0;
      if (r.version !== o.version()) { remember(r.version); location.reload(); return; }   // the new files, then the toast
      back(shown || fromJob);
    };
    restartTimer = setTimeout(ask, JOB_RESTART_POLL_MS);
  }
  function back(wasJob) {
    const sh = shellEl();
    if (sh) sh.removeAttribute("data-state");
    writes(false);
    paint({ st: "done", word: "done", title: t("restart_back"), line: "", value: 1, job: false, ended: true });
    chip.hidden = true;
    announceLive(t("restart_back"));
    for (const f of backs.splice(0)) f();
    if (o.onBack) o.onBack();
    // the strip hides after 5 s unless a job is shown again
    if (wasJob && (name || pendingName) && !ended) { if (!live) { live = true; tick(); } }    // the box of a followed job stays until its end
    else setTimeout(() => {
      if (strip.dataset.state !== "done" || title.textContent !== t("restart_back")) return;
      if (putBack) paint(last);             // the restore's result stays to be opened
      strip.hidden = putBack ? putBack.hidden : true;
      putBack = null;
    }, JOB_BACK_HIDE_MS);
  }
  // after a reload for a new version: "Spoolwarden is now 0.6.0." (and that the code is asked again)
  function remember(version) {
    try { sessionStorage.setItem(UPDATED, JSON.stringify({ version, locked: lock.state === "unlocked" && !lock.off })); } catch (e) { /* no storage: no toast */ }
  }
  try {
    const kept = JSON.parse(sessionStorage.getItem(UPDATED) || "null");
    sessionStorage.removeItem(UPDATED);
    if (kept) setTimeout(() => toast(t(kept.locked ? "restart_updated_locked" : "restart_updated", { version: kept.version })), JOB_UPDATED_TOAST_MS);
  } catch (e) { /* nothing kept */ }

  // ----- the whole log (8.4 "Behaviour" 5) -----
  async function wholeLog() {
    if (whole.getAttribute("aria-disabled") === "true") return;
    const mine = reading = { open: true }, current = () => reading === mine;
    result(box, null);
    busy(whole, t("common_working"));
    try {
      const all = await o.wholeLog(box, run, current);
      if (all == null || !current()) return;
      log.textContent = all; text = all;
      if (mine.open) logShown(true);
      log.scrollTop = log.scrollHeight;
    } finally { if (current()) { reading = null; idle(whole); } }
  }

  // ----- the Hub is not answering -----
  const probe = async () => { try { await o.state(); } catch (e) { /* still down */ } };
  function down() {
    const host = o.banners && o.banners();
    if (bannerEl || restartTimer || !host) return;
    const try1 = btn(t("common_try_now"), { run: async (e) => { const b = e.currentTarget; busy(b, t("common_trying")); await probe(); idle(b); } });
    bannerEl = banner({ kind: "bad", text: t("common_banner_unreachable"), actions: [try1], late: true });
    host.prepend(bannerEl);
    timer = setInterval(probe, JOB_DOWN_PROBE_MS);
  }
  function up() {
    if (!bannerEl) return;
    bannerEl.remove(); bannerEl = null; clearInterval(timer);
    if (o.onBack) o.onBack();
  }

  configure({
    waitJob: (started) => new Promise((res) => follow(true, null, started, res)),
    waitHub: () => new Promise((res) => restart(res)), down, up,
  });
  return { strip, chip, follow, recall, restart, down, up };
}

// the job strip's entry point; also a global for scripts that do not import it
export const SW_JOBS = Object.freeze({ create, START_WAIT_MS: JOB_START_WAIT_MS });
globalThis.SW_JOBS = SW_JOBS;
export default SW_JOBS;
