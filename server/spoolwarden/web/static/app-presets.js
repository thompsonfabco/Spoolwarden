// Slicer presets tab: build status, uncovered filaments, line creation, and slicer updates.
import { SW, act, answer, api, disabled, fill, h, hubGroup, isHubGone, needsHub, note, put, clear, failed, resultLine } from "./app-core.js";
import { catalogGroup } from "./app-settings-groups.js";
import { whenText } from "./app-hub.js";

// The sync PC's failure (RTA-X0158): with the time the PC reported it; the Hub's own flag (at null) has no time.
function pcFailure(f) {
  if (!f || typeof f.text !== "string" || !f.text.trim()) return null;
  return note("bad", f.at ? SW.t("presets_pc_failure_at", { time: whenText(f.at), text: f.text }) : SW.t("presets_pc_failure", { text: f.text }));
}

function lineCard(f, load) {
  const addRes = resultLine(), newRes = resultLine(), lines = f.lines_for_vendor, material = f.material || "";
  const head = h("div", { class: "group__head" }, h("div", {}, h("h3", { class: "group__title", textContent: SW.t("presets_filament_name", { brand: f.vendor, name: f.name }) }),
    h("p", { class: "group__desc", textContent: SW.t(material ? "presets_card_sub" : "presets_card_sub_no_material", { material, id: f.id }) })));
  const body = h("div", { class: "group__body" });
  let add = null;
  if (lines.length) {
    const sel = SW.field({ type: "select", label: SW.t("presets_add_select"), options: lines.map((l) => ({ value: l, label: l })) });
    add = needsHub(SW.btn(SW.t("presets_add_button"), { cls: "btn--primary", action: "add-to-line", run: (e) =>
      act(addRes, SW.t("common_adding"), async () => {
        await api("line_add", { body: { line: sel._control.value, ids: [f.id] } });
        SW.toast(SW.t("presets_added", { line: sel._control.value })); load(true);
        return null;
      }, { button: e.currentTarget }) }));
    body.append(sel, h("div", {}, add), addRes);
  }
  const nm = SW.field({ label: SW.t("presets_line_name"), hint: SW.t("presets_line_name_help"), value: [f.vendor, f.name.split(" ").slice(0, -1).join(" ") || f.name].join(" ") });
  const orca = SW.field({ type: "select", label: SW.t("presets_col_orca_parent"), options: [] });
  const bs = SW.field({ type: "select", label: SW.t("presets_bs_template"), options: [] });
  const fillSel = (field, list, want) => field._control.replaceChildren(...list.map((n) => h("option", { value: n, textContent: n || SW.t("presets_orca_unset"), selected: n === want })));
  const create = needsHub(SW.btn(SW.t("presets_create"), { cls: add ? "" : "btn--primary", action: "create-line", run: (e) => {
    if (!nm._control.value.trim()) { SW.fieldError(nm, SW.t("presets_line_name_needed")); nm._control.focus(); return; }
    SW.fieldError(nm, null);
    return act(newRes, SW.t("presets_creating"), async () => {
      const name = nm._control.value.trim();
      await api("line_new", { body: { name, vendor: f.vendor, ids: [f.id], orca_parent: orca._control.value, bs_template: bs._control.value } });
      SW.toast(SW.t("presets_created", { name })); load(true); return null;
    }, { button: e.currentTarget });
  } }));
  async function parents(text) {
    try {
      const p = await api(`parents?q=${encodeURIComponent(text)}`), want = SW.t("presets_orca_default", { material });
      fillSel(orca, p.orca_parents.includes(want) ? p.orca_parents : ["", ...p.orca_parents], want); fillSel(bs, p.bs_templates, want);     // no parent matching the wanted one: the Hub chooses, not the first of the list
      const why = !p.bs_templates.length ? p.note || SW.t("presets_parent_no_match") : p.note && !p.orca_parents.length ? p.note : "";     // the Hub refuses a line with no Bambu Studio template
      if (why) { put(newRes, "warn", why); disabled(create, why, () => q._control); }
      else { clear(newRes); disabled(create, null); }
    } catch (e) { failed(newRes, e, () => parents(text)); }
  }
  const q = SW.field({ type: "search", label: SW.t("presets_parent"), hint: SW.t("presets_parent_help"), value: material, onSearch: parents });
  disabled(create, SW.t("presets_parent_loading"), () => q._control);     // until the template list is in, a Create would send none
  const details = h("details", { class: "disclosure" }, h("summary", {}, h("span", { textContent: SW.t(lines.length ? "presets_new_line_with_lines" : "presets_new_line_none") }),
    SW.icon("chevron", "icon--s disclosure__chevron")), h("div", { class: "disclosure__body" }, nm, q, orca, bs, h("div", {}, create), newRes));
  details.addEventListener("toggle", () => {
    if (add) add.classList.toggle("btn--primary", !details.open);
    create.classList.toggle("btn--primary", details.open || !add);
    if (details.open && !orca._control.options.length) parents(q._control.value);
  });
  body.append(details);
  return h("div", { class: "group" }, head, body);
}

export function presetsTab() {
  const box = h("div"), gen = answer(), upBox = h("div"), upLine = resultLine();
  const buildBtn = needsHub(SW.btn(SW.t("presets_build"), { cls: "btn--primary", action: "build", run: (e) => build(e.currentTarget) }));
  upBox.className = "presets__updates";
  const refreshPresets = SW.iconBtn("refresh", SW.t("common_refresh"), { action: "refresh-presets", run: () => { load(); updates(); } });
  const el = h("section", { class: "hidden" }, h("div", { class: "row spaced" }, h("p", { class: "muted", textContent: SW.t("presets_intro") }), refreshPresets), box, upBox);
  const kvRow = (key, ...value) => h("div", { class: "kv__row" }, h("dt", { class: "kv__key", textContent: key }), h("dd", { class: "kv__value" }, ...value));
  const when = (stamp) => (stamp ? h("span", { class: "mono", textContent: stamp }) : h("span", { class: "muted", textContent: SW.t("common_never") }));
  let loadedAt = 0;
  const group = (title, ...body) => hubGroup(h("div", { class: "group" }, h("div", { class: "group__head" }, h("h2", { class: "group__title", textContent: title })),
    h("div", { class: "group__body" }, ...body)), () => loadedAt);

  async function load(quiet) {
    await fill(box, SW.t("nav_slicer_presets"), async () => {
      const st = await api(["pre", "sets"].join(""));
      loadedAt = Date.now();
      const status = group(SW.t("presets_build_title"),
        h("dl", { class: "kv" }, kvRow(SW.t("presets_field_last_build"), when(st.last_build)), kvRow(SW.t("updates_installed"), when(st.installed_build)),
          kvRow(SW.t("presets_lines_label"), SW.t("presets_built_lines", { count: st.lines }))),
        st.waiting_for_desktop ? note("warn", SW.t("presets_waiting")) : null, st.build_wait ? note("warn", SW.t(st.build_wait, { pc: st.build_wait_pc, date: st.build_wait_since ? new Date(st.build_wait_since).toLocaleDateString() : "" })) : null, pcFailure(st.pc_failure), ...(st.problems || []).map((p) => note("bad", String(p))),
        st.note ? h("p", { class: "muted", textContent: st.note }) : null, buildBtn, gen.el);
      const own = catalogGroup();
      if (!st.uncovered_filaments.length) return [status, note("ok", SW.t("presets_all_done")), own];
      return [status, h("h2", {}, SW.t("presets_without_line"), " ", h("span", { class: "muted mono", textContent: String(st.uncovered_filaments.length) })),
        h("div", { class: "cards" }, ...st.uncovered_filaments.map((f) => hubGroup(lineCard(f, load), () => loadedAt))), own];
    }, { quiet });
  }
  async function build(button) {
    await act(gen, SW.t("presets_building"), async () => {
      const r = await api("generate", { body: {} }); load(true);
      return r.exit_code ? { kind: "bad", text: SW.t("add_summary_error_change"), code: r.output } : { text: SW.t("presets_result_build_requested"), code: r.output };
    }, { button });
  }
  async function updates(quiet) {
    await fill(upBox, SW.t("presets_updates_title"), async () => {
      const u = await api("updates"); loadedAt = Date.now();
      const waiting = (u.updates || []).filter((x) => !x.accepted);
      const summary = u.count ? SW.t("presets_updates_summary", { count: u.count, lines: u.lines,
        accepted: u.accepted ? SW.t("presets_updates_accepted", { count: u.accepted }) : "" }) : SW.t("presets_updates_none");
      const restore = needsHub(SW.btn(SW.t("presets_restore_deleted"), { cls: "btn--ghost", action: "restore", run: (e) =>
        act(upLine, SW.t("common_working"), async () => { await api("restore_deleted", { body: {} }); setTimeout(() => updates(true), 3000); return SW.t("presets_restore_asked"); }, { button: e.currentTarget }) }));
      const shown = h("div"), shownLine = resultLine();
      const accept = needsHub(SW.btn(SW.t("presets_updates_accept"), { cls: "btn--primary", action: "accept-updates", run: (e) =>
        act(upLine, SW.t("common_working"), async () => {
          try { const r = await api("updates_accept", { body: { stamp: u.stamp, names: waiting.map((x) => x.name) } }); setTimeout(() => updates(true), 3000); return SW.t("presets_updates_accepted_result", { count: r.accepted.length }); }
          catch (err) { if (!(err instanceof SW.HubError) || err.status !== 409) { setTimeout(() => updates(true), 4000); throw err; } updates(true); return { kind: "warn", text: SW.t("presets_updates_stale") }; }
        }, { button: e.currentTarget }) }));
      const keys = (x) => x.keys.slice(0, 6).join(", ") + (x.keys.length > 6 ? ", …" : "");
      const show = SW.btn(SW.t("presets_updates_show"), { action: "show-updates", run: () => {
        shown.replaceChildren(...(waiting.length ? [h("ul", {}, ...waiting.map((x) => h("li", { textContent: SW.t("presets_updates_line",
          { target: x.target, name: x.name, file: x.file || `${x.name}.json`, keys: keys(x) }) }))), h("div", {}, accept)] : []));
        SW.result(shownLine, "ok", SW.t(waiting.length ? "presets_updates_would" : "presets_updates_nothing", { count: waiting.length }));
      } });
      return group(SW.t("presets_updates_title"), h("p", { class: "muted", textContent: summary }),
        (u.yours || []).length ? h("p", { class: "muted", textContent: SW.t("presets_updates_yours", { count: u.yours.length }) }) : null,
        h("div", {}, show), shownLine, shown, h("div", {}, restore), upLine);
    }, { quiet });
  }
  return { el, enter: () => { if (!(isHubGone() && box.querySelector(".group") && upBox.querySelector(".group"))) { load(); updates(); } } };
}
