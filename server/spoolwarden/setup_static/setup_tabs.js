// What the console's own sections share: background job strip, dates, links and starting a job.
import { h, api, S, coded, theCode } from "./setup_core.js";
import { fill } from "./setup_regions.js";
import { change, asking } from "./setup_form_kit.js";

const SW = globalThis.SW;           // the shared components
const SW_JOBS = globalThis.SW_JOBS; // the shared job strip component
let refreshHook = async () => {};

export function registerTabsHooks({ refresh }) {
  if (refresh) refreshHook = refresh;
}

export const fmtDate = (t) => (t ? new Date(t * 1000).toLocaleString() : null);
export const link = (tab, text) => h("a", { href: "#" + tab, textContent: text });

// The whole log of one run, in pieces; null once the strip shows another run. The Hub refuses a piece of any other log,
// a log without a run (null, an older release's job runner) included.
async function readLog(run, current) {
  let at = 0, all = "";
  for (;;) {
    const r = await api("job/log", { from: at, run: run || null, code: theCode() });
    if (!current()) return null;
    all += r.text;
    if (r.next === at) return all;
    at = r.next;
  }
}

// the unit of a job, under which Service logs list its log, and the address that opens it there
export const jobUnit = (name) => (S?.job_unit || "*").replace("*", name);
const jobLogPlace = (name) => "#logs/" + encodeURIComponent(jobUnit(name));

let hubJobsMade = null; // the one job strip, made on first use
export const hubJobs = () => hubJobsMade || (hubJobsMade = SW_JOBS.create({
  // a Hub that answers 502/503/504 to the poll (its proxy or database is not up yet after a restart) is not answering: the strip treats it as it does a refused connection
  job: (from) => api(`job?from=${from}`).catch((e) => { throw [502, 503, 504].includes(e.status) ? Object.assign(e, { unreachable: true }) : e; }),
  state: () => api("state"),
  version: () => (S ? S.version : null),
  knownRun: () => S?.apply?.run,
  banners: () => document.querySelector("main"),
  logUnit: jobUnit,
  logPlace: jobLogPlace,
  onEnd: () => refreshHook(),
  onBack: () => refreshHook(),
  wholeLog: async (box, run, current) => {
    let text = null;
    await coded(box, async () => {
      if (!current()) return;       // the code was typed after another job had taken the strip
      const sent = SW.lock.generation;
      try { text = await readLog(run, current); } catch (e) {
        if (e.status === 401 && e.data?.login_required) {       // before the sign-in: say that, not the code of the answer
          if (current()) SW.result(box, "bad", SW.t("ent_signin_session_expired"));
          return;
        }
        if (current()) throw e;
        // a late refusal says nothing beside the newer job and asks for nothing; a refused code still locks
        if (e.locked && SW.lock.generation === sent) SW.setLock("locked");
      }
    });
    return text;
  },
}));

// `reply` is the answer to the request that started the job: its `job_run` names the run the strip waits for
export function followApply(fresh, reply, expected) {
  const active = !fresh && S?.apply?.running ? S.apply.name : null;
  hubJobs().follow(fresh, expected || active, reply && reply.job_run);
}

export function startJob(box, name, question) {
  const started = (r) => { fill(box); followApply(true, r); };
  if (question) asking(box, "job", question, () => ({ name }), started); else change(box, "job", { name }, started);
}
