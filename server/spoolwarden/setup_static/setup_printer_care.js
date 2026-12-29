import { api, h, hubText, needCode, theCode } from "./setup_core.js";
import { freshPrinterPath } from "./setup_printers_actions.js";

export function careItem(printer) {
  const { t, field, btn, ask } = globalThis.SW;
  const path = () => freshPrinterPath(printer, "care");   // asked after the code: a locked row has a stand-in serial
  const label = key => t("care_" + key);
  const option = key => ({ value: key, label: label(key) });
  return { action: "printer-care", label: label("title"), run: () => needCode(async () => {
    const content = h("div", {}), result = h("p", { role: "status" });
    let data, days = "30";
    const read = async () => {
      const r = await fetch("/setup/api/" + await path() + "?days=" + days, { headers: { "X-Setup-Code": theCode() }, credentials: "same-origin" });
      if (!r.ok) { const d = await r.json(); throw new Error(globalThis.SW.unconfirmedText(d) || d.error); }
      return r.json();
    };
    const form = (action, defs) => {
      const controls = defs.map(([key, values, optional]) => [key, field({
        label: label(key), optional: !!optional, type: Array.isArray(values) ? "select" : values || "text",
        ...(Array.isArray(values) ? { options: values.map(v => typeof v === "string" ? option(v) : v) } : {})
      }), values]);
      let pending, last;
      const submit = btn(label(action), { run: async () => {
        try {
          const values = { action };
          for (const [key, f, fieldType] of controls) {
            const input = f._control, v = input.value;
            if (key === "serviced_at" && !v) continue;
            values[key] = fieldType === "number" ? (v === "" ? null : Number(v)) : input.type === "datetime-local" ? Date.parse(v) / 1000 : v;
            if (["hardened", "flexible", "abrasive"].includes(key)) values[key] = v === "yes" ? true : v === "no" ? false : null;
            if (key === "event") values[key] = Number(v);
          }
          const key = JSON.stringify(values);
          if (last !== key) { pending = crypto.randomUUID(); last = key; }
          const out = await api(await path() + "?days=" + days, { ...values, id: pending, code: theCode() });
          if (action === "compatibility") {
            result.textContent = [label(out.result), ...Object.entries(out.rules).map(([k, v]) => label(k) + " — " + label(v)), out.source].filter(Boolean).join(". ");
            return;
          }
          data = out; render(); result.textContent = label("saved");
        } catch (e) { result.textContent = hubText(e.message); }
      } });
      return h("details", {}, h("summary", { textContent: label(action) }), ...controls.map(pair => pair[1]), submit);
    };
    const p = text => h("p", { textContent: text });
    const date = stamp => new Date(stamp * 1000).toLocaleString();
    const list = rows => h("ul", {}, ...rows.map(text => h("li", { textContent: text })));
    function catalog() {
      const table = h("table", {}, h("caption", { textContent: label("matrix_source") }),
        h("thead", {}, h("tr", {}, ...["material","temperature","hardened","flexible","compatibility"].map(key =>
          h("th", { scope: "col", textContent: label(key) })))));
      const body = h("tbody", {}); table.append(body);
      let offset = 0, fetching = false;
      const more = btn(t("spools_show_more"), { run: async () => {
        if (fetching || offset == null) return;
        fetching = true;
        try {
          const r = await fetch("/setup/api/" + await path() + "?matrix=1&offset=" + offset,
            { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
          if (!r.ok) { const d = await r.json(); throw new Error(globalThis.SW.unconfirmedText(d) || d.error); }
          const page = await r.json();
          for (const f of page.rows) {
            body.append(h("tr", {}, h("th", { scope: "row", textContent: "#" + f.id + " " + f.name }),
              ...[f.requirements.temperature ?? label("unknown"), label(f.rules.hardened), label(f.rules.flexible),
                label(f.result)].map(text => h("td", { textContent: String(text) }))));
          }
          offset = page.next; more.hidden = offset == null;
        } catch (err) { result.textContent = hubText(err.message); }
        finally { fetching = false; }
      } });
      const pane = h("details", {}, h("summary", { textContent: label("matrix") }), h("div", { class: "an__hours" }, table), more);
      pane.addEventListener("toggle", () => { if (pane.open && offset === 0) more.click(); });
      return pane;
    }
    const render = () => {
      const c = data.connection;
      const options = data.schedules.map(s => ({ value: s.id, label: s.task }));
      const events = data.events.map(e => ({ value: String(e.id), label: e.at + " — " + e.observed }));
      const window = field({ label: label("window"), type: "select", value: days, options: ["7", "30", "90"].map(v => ({ value: v, label: v })) });
      window._control.addEventListener("change", async () => { days = window._control.value; try { data = await read(); render(); } catch (e) { result.textContent = hubText(e.message); } });
      const coverage = [label("online") + " " + Math.round(c.online / 60), label("offline") + " " + Math.round(c.offline / 60),
        label("unknown") + " " + Math.round(c.unknown / 60), label("uptime") + " " + (c.uptime == null ? label("unknown") : Math.round(c.uptime * 100) + "%")];
      const tri = ["unknown", "yes", "no"], binary = ["no", "yes"];
      content.replaceChildren(...[window, p(coverage.join(" · ")),
        list(data.schedules.map(s => s.task + " — " + (s.due ? label("due") : s.remaining == null ? label("unknown") : s.remaining.toLocaleString() + " " + label(s.unit)) + " · " + s.guidance)),
        form("schedule", [["task"], ["unit", ["days", "hours", "grams"]], ["every", "number"], ["guidance"]]),
        form("meter", [["unit", ["hours", "grams"]], ["reading", "number"], ["source"]]),
        options.length ? form("complete", [["schedule", options], ["serviced_at", "datetime-local", true], ["parts", "text", true], ["minutes", "number"], ["notes", "text", true]]) : null,
        list(data.completions.map(e => date(e.serviced_at) + " · " + e.task + " · " + e.actor + " · " + e.parts + " · " + e.minutes + " min · " + (e.baseline ?? label("unknown")) + " " + label(e.unit) + " · " + (e.meter_source || label("manual")) + " · " + e.notes)),
        form("downtime", [["start", "datetime-local"], ["end", "datetime-local"], ["reason", ["service", "mechanical", "material", "operator", "network", "unknown"]]]),
        list(data.downtime.map(e => date(e.start) + " – " + date(e.end) + " · " + label(e.reason))),
        h("details", {}, h("summary", { textContent: label("observed") }), list(data.observed_downtime.map(([a,b,state]) => date(a) + " – " + date(b) + " · " + label(state)))),
        events.length ? form("failure", [["event", events], ["reason", ["adhesion","feed","mechanical","material","thermal","operator","cancelled","unknown"]], ["notes", "text", true]]) : null,
        list(Object.values(data.failures).map(e => "#" + e.event + " · " + label(e.reason) + " · " + e.notes)),
        catalog(), h("details", {}, h("summary", { textContent: label("capability_history") }),
          list([data.capability, ...data.capability_history].filter(f => f.id).map(f => date(f.at) + " · " + f.source + " · " + f.actor + " · " + (f.temperature ?? label("unknown")) + " °C"))),
        form("capability", [["hardened", tri],["flexible", tri],["temperature", "number", true],["source"]]),
        form("compatibility", [["abrasive", binary],["flexible", binary],["temperature", "number"]])].filter(Boolean));
    };
    try { data = await read(); render(); } catch (e) { result.textContent = hubText(e.message); }
    await ask({ title: printer.name + " · " + label("title"), body: h("div", {}, content, result), confirm: t("common_close"), kind: "confirm" });
  }) };
}
