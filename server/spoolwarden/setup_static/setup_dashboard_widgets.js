import { api, needCode, theCode, hubText } from "./setup_core.js";

// Adjust only available slots. An absent module retains its position between them.
export function moveWidget(rows, id, delta, available) {
  const positions = rows.flatMap((r, i) => available.has(r.id) ? [i] : []);
  const pos = positions.findIndex(i => rows[i].id === id);
  if (pos < 0 || pos + delta < 0 || pos + delta >= positions.length) return;
  const from = positions[pos], to = positions[pos + delta];
  [rows[from], rows[to]] = [rows[to], rows[from]];
}

export function dashboardWidgets(cards) {
  const { h, t } = globalThis.SW;
  const labels = {
    start: "hub_group_getting_started", low: "running_low_title", summary: "overview_tiles_label",
    usage: "layout_usage", checks: "overview_checks_title", environment: "layout_environment",
  };
  const available = new Map(Object.entries(cards).filter(([, el]) => el));
  const contents = h("div", { class: "overview__widgets" }, [...available.values()]);
  const editor = h("div");
  const feedback = h("p", { role: "status" });
  const details = h("details", { class: "overview__layout" }, h("summary", {}, t("layout_customize")), editor, feedback);
  let data, draft, saving = false;

  function apply() {
    const rendered = [];
    for (const row of data.widgets) {
      const card = available.get(row.id);
      if (card && row.visible) rendered.push(card);
    }
    contents.replaceChildren(...rendered);
  }

  function controls(focus) {
    if (!data.editable) { details.hidden = true; return; }
    const list = h("ol");
    const shown = draft.filter(row => available.has(row.id));
    const focusTargets = new Map();
    shown.forEach((row, index) => {
      const name = t(labels[row.id]);
      const check = globalThis.SW.check({ label: name, checked: row.visible });
      check.addEventListener("change", () => { row.visible = check._control.checked; });
      const li = h("li", {}, check);
      for (const [delta, key] of [[-1, "layout_up"], [1, "layout_down"]]) {
        const action = row.id + delta;
        const button = h("button", { type: "button", class: "btn", "data-move": action,
          disabled: index + delta < 0 || index + delta >= shown.length }, t(key, { name }));
        button.addEventListener("click", () => {
          moveWidget(draft, row.id, delta, available);
          controls(action);
        });
        button.addEventListener("keydown", event => {
          if (!event.altKey || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
          event.preventDefault();
          moveWidget(draft, row.id, event.key === "ArrowUp" ? -1 : 1, available);
          controls(action);
        });
        focusTargets.set(action, button.disabled ? check._control : button);
        li.append(" ", button);
      }
      list.append(li);
    });
    const save = h("button", { type: "button", class: "btn" }, t("layout_save"));
    save.addEventListener("click", () => store(draft));
    const reset = h("button", { type: "button", class: "btn" }, t("layout_reset"));
    reset.addEventListener("click", () => store([]));
    editor.replaceChildren(list, save, " ", reset);
    if (focus) focusTargets.get(focus)?.focus();
  }

  function install(result) {
    data = result;
    draft = data.widgets.map(row => ({ ...row }));
    apply();
    controls();
  }

  async function load() {
    try { install(await api("overview/layout")); }
    catch (e) { feedback.textContent = hubText(e.message); }
  }

  function store(widgets) {
    if (saving) return;
    needCode(async () => {
      saving = true;
      editor.inert = true;
      try {
        const result = await api("overview/layout", { widgets, revision: data.revision, code: theCode() });
        install(result);
        feedback.textContent = t("layout_saved");
      } catch (e) {
        if (e.locked) throw e;
        feedback.textContent = hubText(e.message);
        if (e.status === 409 || e.status === 403 || e.status === 401) {
          details.open = false;
          editor.replaceChildren();
          contents.replaceChildren(...available.values());
          await load();
        }
      } finally { saving = false; editor.inert = false; }
    });
  }
  load();
  return [contents, details];
}
