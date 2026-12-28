import { api, h, S, needCode, theCode, say, working, hubText } from "./setup_core.js";
import { later } from "./setup_regions.js";
import { renderCommandView, renderJobView, renderQueueView, renderReconciliationView } from "./setup_production_queue.js";
import { renderAssignmentView } from "./setup_production_assignment.js";
import { renderTasksView, renderWorkOrdersView, renderAutomationPanel } from "./setup_production_work_orders.js";
import { renderAnalyticsView, renderMaintenanceView } from "./setup_production_analytics.js";
import { filesVisible, renderPrintFiles } from "./setup_production_files.js";

const SW = globalThis.SW; // The Hub's active theme, language and accessible status components.
const STATUS_POLL_MS = 10000; // How often a mounted production page reads the drain status again.
const PAGE = 25; // Requests bound both the printer list and each printer's observed-run timeline.
let unread = false; // True while the newest status read failed
let parts = {}; // Which parts the last readable status offered; it says nothing about the drain
const STATES = ["online", "offline", "stale", "unsupported", "unknown"]; // Filter values accepted by the fleet API.

function hasProdPerm(action) {
  const enterprise = S?.enterprise, user = enterprise?.user;
  if (!S?.modules?.some(m => m.name === "print_management" && m.on === true) || !user?.id ||
      user.restrictions?.length || user.must_change_password || user.mfa_enroll_required) return false;
  return Number(enterprise.permissions?.[action]) >= 1;
}

export function fleetVisible() {
  return hasProdPerm("production.fleet.view");
}

export function jobsVisible() {
  return hasProdPerm("production.jobs.view");
}

export function productionVisible() {
  return fleetVisible() || jobsVisible() || hasProdPerm("production.analytics.view") || hasProdPerm("production.rules.view");
}

function link(args) {
  const query = new URLSearchParams();
  for (const [k, v] of Object.entries(args)) if (v) query.set(k, v);
  return "#production" + (query.size ? "?" + query : "");
}

function hasCap(st, name) {
  const caps = st?.capabilities;
  if (Array.isArray(caps)) return caps.includes(name);
  return Boolean(caps && caps[name] === true);
}

function subnav(active, st) {
  const tabs = [
    ["fleet", SW.t("prod_nav_fleet"), "#production"],
    ["queue", SW.t("prod_nav_queue"), link({ view: "queue" })],
    ["reconciliation", SW.t("prod_nav_reconciliation"), link({ view: "reconciliation" })],
  ];
  if ((st?.assignment_enabled === true || hasCap(st, "assignment")) &&
      (hasProdPerm("production.assignment.manage") || hasProdPerm("production.rules.view"))) {
    tabs.push(["assignment", SW.t("prod_nav_assignment"), link({ view: "assignment" })]);
  }
  if ((st?.work_orders_enabled === true || hasCap(st, "work_orders")) && hasProdPerm("production.jobs.view")) {
    tabs.push(["work_orders", SW.t("prod_nav_work_orders"), link({ view: "work_orders" })]);
  }
  if ((st?.work_orders_enabled === true || hasCap(st, "work_orders") || st?.tasks_enabled === true) &&
      (hasProdPerm("production.jobs.view") || hasProdPerm("production.fleet.ready"))) {
    tabs.push(["tasks", SW.t("prod_nav_tasks"), link({ view: "tasks" })]);
  }
  if ((st?.analytics_enabled === true || hasCap(st, "analytics")) && hasProdPerm("production.analytics.view")) {
    tabs.push(["analytics", SW.t("prod_nav_analytics"), link({ view: "analytics" })]);
  }
  if ((st?.maintenance_schedule_enabled === true || hasCap(st, "maintenance_schedule")) &&
      (hasProdPerm("production.fleet.view") || hasProdPerm("production.maintenance.manage"))) {
    tabs.push(["maintenance", SW.t("prod_nav_maintenance"), link({ view: "maintenance" })]);
  }
  if (filesVisible()) tabs.push(["files", SW.t("prod_nav_files"), link({ view: "files" })]);
  const current = active === "job" || active === "command" ? "queue" : active;
  return h("nav", { class: "subnav subnav--row", "aria-label": SW.t("prod_subnav") },
    tabs.map(([key, label, href]) => h("a", {
      class: "subnav__link subnav__tab",
      href,
      "aria-current": current === key ? "page" : null,
    }, label)));
}

// Which parts of print management a status offers, without its drain state.
function partsOf(st) {
  return Object.fromEntries(Object.entries(st || {}).filter(([key]) => key === "capabilities" || key.endsWith("_enabled")));
}

// After a failed read: the pages drawn next keep their tabs and say that the status is unknown, never an old drain state.
function keepOutage() {
  if (!S) return;
  const status = { ...parts, unreadable: true };
  S.production = { ...(S.production || {}), status };
  if (S.print_management) S.print_management = { ...S.print_management, status };
}

// The Hub's refusal of ending a drain, by its code.
const END_DRAIN_REFUSALS = { print_end_drain_pending: "prod_drain_end_refused", print_end_drain_unknown: "prod_drain_end_unknown" };

// An observing profile runs no jobs, so it has no intake to open.
function takesJobs(st) {
  return Boolean(st.capabilities?.includes("manual_execution"));
}

// The button that ends a drain, for those who may switch features; `ended` reads the status again.
function endDrainControl(st, ended) {
  if (!st.draining || st.recovery_hold || !(Number(S?.enterprise?.permissions?.["system.features"]) >= 2)) return [];
  const result = h("div", { class: "result result--block", role: "status" });
  const button = h("button", { type: "button", class: "btn", "data-end-drain": "" }, SW.t("prod_drain_end"));
  button.addEventListener("click", () => needCode(async () => {
    working(result, SW.t("prod_drain_end_running"));
    try {
      await api("print-management/end-drain", { code: theCode() });
    } catch (e) {
      if (e.locked) throw e;
      const key = END_DRAIN_REFUSALS[e.data?.code];
      say(result, SW.unconfirmedText(e) || (key ? SW.t(key) : hubText(e.data?.error || e.message)), false);
      return;
    }
    SW.toast(SW.t(takesJobs(st) ? "prod_drain_ended" : "prod_drain_ended_observe"), "ok");
    ended();
  }));
  return [button, result];
}

function renderDrainBanner(st, ended) {
  if (st?.unreadable) return renderStatusUnavailable();
  if (!st) return null;
  if (!st.draining && !st.recovery_hold) return st.admission_open === false && takesJobs(st) ? renderIntakeClosed() : null;
  const counts = SW.t("prod_drain_counts", {
    pending: st.pending_commands ?? st.pending_count ?? 0,
    admitted: st.admitted_commands ?? st.admitted_count ?? 0,
    uncertain: st.uncertain_commands ?? st.uncertain_count ?? 0,
  });
  // the runs that keep a drain open and are in none of the three counts, such as an assigned plate
  const runs = SW.t("prod_drain_runs", { runs: (st.active_attempts || 0) + (st.uncertain_attempts || 0) });
  // A hold outranks closure, and closure is claimed only when the status says admission is closed.
  const key = st.recovery_hold ? "prod_drain_hold" : st.admission_open === false ? "prod_drain_closed" : "prod_drain_open";
  return h("div", { class: "banner banner--warn", role: "status" },
    SW.icon("warning", "icon--s"),
    h("p", { class: "banner__text" }, SW.t(key), " ", counts, " ", runs, st.draining ? " " + SW.t("prod_drain_end_how") : ""),
    ...endDrainControl(st, ended));
}

// Ending a drain opens no intake: the page keeps saying so until it is opened.
function renderIntakeClosed() {
  return h("div", { class: "banner banner--warn", role: "status" },
    SW.icon("warning", "icon--s"),
    h("p", { class: "banner__text" }, SW.t("prod_intake_closed")));
}

function renderStatusUnavailable() {
  return h("div", { class: "banner banner--warn", role: "status" },
    SW.icon("warning", "icon--s"),
    h("p", { class: "banner__text" }, SW.t("prod_status_unavailable")));
}

function stamp(value) {
  return value ? h("time", { dateTime: value }, new Date(value).toLocaleString(document.documentElement.lang))
    : SW.t("common_unknown");
}

function statusBadge(value) {
  return SW.status(value === "online" ? "connected" : value === "offline" ? "offline" : "note",
    { text: SW.t("prod_" + value) });
}

function pager(args, offset, more) {
  return h("nav", { "aria-label": SW.t("prod_pages") },
    offset > 0 && h("a", { class: "btn", href: link({ ...args, offset: Math.max(0, offset - PAGE) }) }, SW.t("common_previous")),
    more && h("a", { class: "btn", href: link({ ...args, offset: offset + PAGE }) }, SW.t("common_next")));
}

function detail(data, offset, filter) {
  const facts = [[SW.t("prod_owner"), data.owner_id], [SW.t("prod_family"), data.family],
    [SW.t("prod_state"), statusBadge(data.connectivity)], [SW.t("prod_execution"), SW.t("prod_" + data.execution)],
    [SW.t("prod_readiness"), SW.t("prod_unconfirmed")], [SW.t("prod_reported"), stamp(data.reported_at)],
    [SW.t("prod_sampled"), stamp(data.sampled_at)]];
  if (data.pool_id) facts.push([SW.t("prod_pool"), data.pool_id]);
  if (data.project_id) facts.push([SW.t("prod_project"), data.project_id]);
  const body = h("div", {}, h("a", { href: link({ status: filter }) }, SW.t("common_back")),
    h("h2", {}, data.id), h("dl", {}, facts.flatMap(([label, val]) => [
      h("dt", {}, label), h("dd", {}, val ?? SW.t("common_unknown"))])));
  if (data.runs) {
    const items = data.runs.map(run => h("li", {}, SW.t("prod_" + run.state), " · ", stamp(run.started_at),
      run.ended_at && h("span", {}, " – ", stamp(run.ended_at))));
    body.append(h("h3", {}, SW.t("prod_runs")), items.length ? h("ul", {}, items) : h("p", {}, SW.t("prod_no_runs")),
      pager({ id: data.id, status: filter }, offset, data.more));
  }
  return body;
}

export function productionTab() {
  const root = h("section", { class: "card", "data-production": "" });
  if (!productionVisible()) {
    const on = !!S?.modules?.some(m => m.name === "print_management" && m.on === true);     // a Hub without the module has no fleet to be denied
    root.append(h("p", { role: "status" }, SW.t(on ? "prod_denied" : "prod_not_on")));
    return root;
  }
  const query = new URLSearchParams(location.hash.split("?")[1] || "");
  const view = query.get("view") || "fleet";
  const navSlot = h("div");
  const drainSlot = h("div", { class: "stack" });
  const autoSlot = h("div", { class: "stack" });
  function paintSubnav(st) {
    const at = navSlot.contains(document.activeElement) ? document.activeElement.closest("a")?.getAttribute("href") : null;
    navSlot.replaceChildren(subnav(view, st));
    if (at) [...navSlot.querySelectorAll("a")].find(a => a.getAttribute("href") === at)?.focus({ preventScroll: true }); // a redraw keeps focus
  }
  function paintDrain(st) {
    const banner = renderDrainBanner(st, () => readStatus());
    if (banner) drainSlot.replaceChildren(banner);
    else drainSlot.replaceChildren();
  }
  if (unread) keepOutage(); // a new state of the Hub page has dropped it
  const cachedStatus = S?.print_management?.status || S?.production?.status;
  paintSubnav(cachedStatus);
  if (cachedStatus) paintDrain(cachedStatus);
  let lastStatus = null; // JSON of the last status read, so an unchanged poll repaints nothing
  let pollTimer = null; // The one pending timer for the next status read
  let reading = false; // True while a status read is in flight, so reads never overlap
  const waits = () => document.hidden; // No reading while the tab is hidden; the status read needs the sign-in, not the unlock
  const schedule = () => { clearTimeout(pollTimer); pollTimer = setTimeout(tick, STATUS_POLL_MS); };
  function tick() {
    if (!drainSlot.isConnected) return;
    if (waits()) schedule();
    else readStatus();
  }
  // One reading as soon as the tab is visible again; the listener ends with the page.
  function onVisible() {
    if (!drainSlot.isConnected) { leave(); return; }
    if (!waits()) { clearTimeout(pollTimer); readStatus(); }
  }
  const taken = new MutationObserver(() => { if (!root.isConnected) leave(); }); // Sees the shell take this page out
  function leave() {
    taken.disconnect();
    clearTimeout(pollTimer);
    document.removeEventListener("visibilitychange", onVisible);
  }
  // Reads the status again while this panel is mounted; a failed read says so instead of dropping the guidance.
  function readStatus() {
    if (reading) return;
    reading = true;
    later(api("production/status").then(st => {
      if (!drainSlot.isConnected) return;
      unread = false;
      parts = partsOf(st);
      const seen = JSON.stringify(st);
      if (seen !== lastStatus) {
        lastStatus = seen;
        if (st && S) S.production = { ...(S.production || {}), status: st };
        paintSubnav(st);
        paintDrain(st);
        if (autoSlot.isConnected) renderAutomationPanel(autoSlot);
        root.dispatchEvent(new CustomEvent("prod-status-updated", { detail: st }));
      }
    }).catch(() => {
      unread = true;
      keepOutage();
      if (!drainSlot.isConnected) return;
      lastStatus = null;
      drainSlot.replaceChildren(renderStatusUnavailable());
    }).finally(() => {
      reading = false;
      if (drainSlot.isConnected) schedule();
    }));
  }
  if (productionVisible()) {
    document.addEventListener("visibilitychange", onVisible);
    // The shell puts the page in right after this call and replaces it on navigation and refresh.
    queueMicrotask(() => {
      if (root.isConnected) taken.observe(root.parentNode, { childList: true });
      else leave();
    });
    readStatus();
  }
  if (view === "fleet" && !fleetVisible()) {
    root.append(navSlot, drainSlot, h("p", { role: "status" }, SW.t("prod_denied")));
    return root;
  }
  root.append(navSlot, drainSlot);
  if (view === "queue") { renderQueueView(root, query); return root; }
  if (view === "job") { renderJobView(root, query); return root; }
  if (view === "command") { renderCommandView(root, query); return root; }
  if (view === "reconciliation") { renderReconciliationView(root, query); return root; }
  if (view === "assignment") { renderAssignmentView(root, query); return root; }
  if (view === "work_orders") { renderWorkOrdersView(root, query); return root; }
  if (view === "tasks") { renderTasksView(root, query); return root; }
  if (view === "analytics") { renderAnalyticsView(root, query); return root; }
  if (view === "maintenance") { renderMaintenanceView(root, query); return root; }
  if (view === "files") { renderPrintFiles(root); return root; }
  root.append(autoSlot);
  if (cachedStatus) renderAutomationPanel(autoSlot);
  const id = query.get("id"), filter = query.get("status");
  const offset = Math.min(1000000, Math.max(0, Number.parseInt(query.get("offset"), 10) || 0));
  const params = new URLSearchParams({ offset: String(offset), limit: String(PAGE) });
  if (!id && STATES.includes(filter)) params.set("status", filter);
  const list = h("div", { "aria-live": "polite", "aria-busy": "true" });
  if (!id) {
    const select = SW.field({
      type: "select",
      name: "fleet_status",
      label: SW.t("prod_state"),
      value: filter || "",
      options: ["", ...STATES].map(key => ({ value: key, label: SW.t("prod_" + (key || "all")) })),
    });
    select._control.addEventListener("change", () => {
      location.hash = link({ status: select._control.value });
    });
    root.append(h("h2", {}, SW.t("prod_fleet")), select);
  }
  root.append(list);
  const path = "production/fleet" + (id ? "/" + encodeURIComponent(id) : "") + "?" + params;
  let refreshTimer, expiryTimer, stopped = false;

  function replace(...nodes) {
    const focused = list.contains(document.activeElement) ? document.activeElement.closest("a")?.href : null;
    list.replaceChildren(...nodes);
    if (focused) [...list.querySelectorAll("a")].find(a => a.href === focused)?.focus({ preventScroll: true });
  }

  function paint(data, began) {
    clearTimeout(expiryTimer);
    const elapsed = Math.max(performance.now() - began.monotonic, Date.now() - began.wall);
    let remaining = Infinity;
    function age(printer) {
      if (printer.connectivity !== "online") return printer;
      const valid = Number.isFinite(printer.fresh_for_ms) ? Math.min(printer.fresh_for_ms, 15000) - elapsed : 0;
      if (valid <= 0) return { ...printer, connectivity: "stale", execution: "unknown" };
      remaining = Math.min(remaining, valid);
      return printer;
    }
    if (id) replace(detail(age(data), offset, filter));
    else {
      const rows = data.printers.map(age).filter(p => !filter || p.connectivity === filter)
        .map(p => h("li", {}, h("a", { href: link({ id: p.id, status: filter }) }, p.id), " ",
          statusBadge(p.connectivity), " · ", stamp(p.reported_at)));
      replace(rows.length ? h("ul", {}, rows) : h("p", {}, SW.t("prod_empty")), pager({ status: filter }, offset, data.more));
    }
    if (Number.isFinite(remaining)) expiryTimer = setTimeout(() => {
      if (!stopped && root.isConnected) paint(data, began);
    }, Math.ceil(remaining));
  }

  function stop() {
    stopped = true;
    clearTimeout(refreshTimer);
    clearTimeout(expiryTimer);
    observer.disconnect();
    window.removeEventListener("pagehide", stop);
  }
  const observer = new MutationObserver(() => { if (!root.isConnected) stop(); });
  queueMicrotask(() => {
    if (!root.isConnected) { stop(); return; }
    // The shell replaces the immediate region on navigation and refresh.
    observer.observe(root.parentNode, { childList: true });
    window.addEventListener("pagehide", stop);
  });

  async function refresh() {
    const began = { monotonic: performance.now(), wall: Date.now() };
    try {
      const data = await api(path);
      if (!stopped && root.isConnected) paint(data, began);
    } catch (e) {
      if (stopped || !root.isConnected) return;
      clearTimeout(expiryTimer);
      replace(h("p", { role: "status" }, SW.t(e.status === 403 || e.status === 401 ? "prod_denied" :
        e.status === 404 ? "prod_not_found" : "prod_unavailable")));
      if ([401, 403, 404].includes(e.status)) stop();
    } finally {
      list.setAttribute("aria-busy", "false");
      if (!stopped && root.isConnected) refreshTimer = setTimeout(refresh, 10000);
    }
  }
  later(refresh());
  return root;
}
