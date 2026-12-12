// What the console's own sections share: background job strip, dates, links and starting a job.
import { h, api, S, coded, theCode } from "./setup_core.js";
import { fill } from "./setup_regions.js";
import { change, asking } from "./setup_form_kit.js";

const SW_JOBS = globalThis.SW_JOBS; // the shared job strip component
let refreshHook = async () => {};

export function registerTabsHooks({ refresh }) {
  if (refresh) refreshHook = refresh;
}

export const fmtDate = (t) => (t ? new Date(t * 1000).toLocaleString() : null);
export const link = (tab, text) => h("a", { href: "#" + tab, textContent: text });

let hubJobsMade = null; // the one job strip, made on first use
export const hubJobs = () => hubJobsMade || (hubJobsMade = SW_JOBS.create({
  // a Hub that answers 502/503/504 to the poll (its proxy or database is not up yet after a restart) is not answering: the strip treats it as it does a refused connection
  job: (from) => api(`job?from=${from}`).catch((e) => { throw [502, 503, 504].includes(e.status) ? Object.assign(e, { unreachable: true }) : e; }),
  state: () => api("state"),
  version: () => (S ? S.version : null),
  banners: () => document.querySelector("main"),
  onEnd: () => refreshHook(),
  onBack: () => refreshHook(),
  wholeLog: async (box) => {
    let text = null;
    await coded(box, async () => {
      let at = 0, all = "";
      for (;;) {
        const r = await api("job/log", { from: at, code: theCode() });
        all += r.text;
        if (r.next === at) break;
        at = r.next;
      }
      text = all;
    });
    return text;
  },
}));

export function followApply(fresh, expected) {
  const active = !fresh && S?.apply?.running ? S.apply.name : null;
  hubJobs().follow(fresh, expected || active);
}

export function startJob(box, name, question) {
  const started = () => { fill(box); followApply(true); };
  if (question) asking(box, "job", question, () => ({ name }), started); else change(box, "job", { name }, started);
}
