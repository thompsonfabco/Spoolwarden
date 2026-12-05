import { api, h, hubText, S } from "./setup_core.js";

export function enterpriseOperations() {
  if (!S?.enterprise_user) return null;
  const { t, field, btn } = globalThis.SW;
  const label = key => t("ent_shop_" + key);
  const content = h("div", {}), status = h("p", { role: "status" });
  const section = h("details", {}, h("summary", { textContent: label("title") }), content, status);
  const list = values => h("ul", {}, ...values.map(text => h("li", { textContent: text })));
  const unknown = () => t("common_unknown");
  const render = data => {
    const choices = data.centers.map(x => ({ value: x.id, label: x.department + " / " + x.project }));
    const groups = data.groups.map(x => ({ value: x.id, label: x.label }));
    const edits = (action, specs) => {
      const inputs = specs.map(([key, opts]) => [key, field({ label: label(key), type: opts ? "select" : "text", ...(opts ? { options: opts } : {}) })]);
      let previous, id;
      return h("details", {}, h("summary", { textContent: label(action) }), ...inputs.map(pair => pair[1]),
        btn(label(action), { run: async () => {
          try {
            const body = { action };
            for (const [key, f] of inputs) {
              const raw = f._control.value;
              if (key === "center" || key === "group" || key === "handoff") body.id = raw;
              else if (key === "members" || key === "printers") body[key] = raw.split(",").map(s => s.trim()).filter(Boolean);
              else body[key] = raw;
            }
            const signature = JSON.stringify(body);
            if (signature !== previous) { id = crypto.randomUUID(); previous = signature; }
            body.id ||= id;
            render(await api("analytics/operations", body)); status.textContent = label("saved");
          } catch (err) { status.textContent = hubText(err.message); }
        } }));
    };
    const groupNames = data.groups.map(g => g.label + " — " + g.printers.map(p => data.printers[p]).join(", "));
    const usage = data.usage.map(r => [r.person || label("unattributed"), label(r.provenance), r.department, r.project,
      (r.grams ?? unknown()) + " g", r.known_grams + "/" + r.entries, ...Object.entries(r.costs).map(([cur, amount]) => cur + " " + amount),
      t("report_unpriced") + " " + r.unpriced].filter(Boolean).join(" · "));
    const history = data.checkouts.map(e => [e.at, e.kind, "#" + e.spool, e.person || label("unattributed")].join(" · "));
    const handoffs = data.handoffs.map(v => [v.created, v.author, v.recipient, v.note, v.acknowledged,
      ...v.snapshot.map(x => x.at + " · " + x.kind + " · " + x.subject_name),
      ...v.maintenance.map(x => x.printer + " · " + x.label + " · " + (x.remaining ?? unknown()) + " " + t("care_" + x.unit))].filter(Boolean).join(" · "));
    const mine = data.handoffs.filter(x => x.recipient === data.self && !x.acknowledged).map(x => ({ value: x.id, label: x.created + " · " + x.author }));
    const title = key => h("h3", { textContent: label(key) });
    const newCenter = [{ value: "", label: label("new") }, ...choices];
    const newGroup = [{ value: "", label: label("new") }, ...groups];
    content.replaceChildren(...[
      title("usage"), list(usage), title("checkouts"), list(history), title("groups"), list(groupNames),
      data.admin ? edits("center", [["center", newCenter], ["department"], ["project"], ["members"]]) : null,
      choices.length ? edits("choose", [["center", choices]]) : null,
      data.selected ? edits("clear_choice", []) : null,
      data.admin ? edits("group", [["group", newGroup], ["label"], ["printers"]]) : null,
      data.admin && groups.length ? edits("remove_group", [["group", groups]]) : null,
      title("handoffs"), list(handoffs), edits("handoff", [["recipient"], ["note"]]), mine.length ? edits("ack", [["handoff", mine]]) : null
    ].filter(Boolean));
  };
  section.addEventListener("toggle", async () => {
    if (!section.open) return;
    try { render(await api("analytics/operations")); } catch (err) { status.textContent = hubText(err.message); }
  });
  return section;
}
