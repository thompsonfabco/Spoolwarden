// How long print files are kept (Print Management's clean-up of old files), and what the last run removed.
import { api, h, hubText, S } from "./setup_core.js";
import { later } from "./setup_regions.js";

const SW = globalThis.SW; // The Hub's active theme, language and accessible status components.

export function filesVisible() {
  const enterprise = S?.enterprise, user = enterprise?.user;
  if (!S?.modules?.some(m => m.name === "print_management" && m.on === true) || !user?.id ||
      user.restrictions?.length || user.must_change_password || user.mfa_enroll_required) return false;
  return Number(enterprise.permissions?.["production.settings.manage"] || 0) >= 2;
}

// Bytes in units of 1000, as the Hub's status line counts them.
function sizeText(bytes) {
  let value = Number(bytes) || 0;
  const units = ["B", "kB", "MB", "GB", "TB"];
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) { value /= 1000; unit++; }
  return value.toLocaleString(document.documentElement.lang, { maximumFractionDigits: unit > 2 ? 1 : 0 }) + " " + units[unit];
}

function when(value) {
  return h("time", { dateTime: value }, new Date(value).toLocaleString(document.documentElement.lang));
}

export function renderPrintFiles(root) {
  const box = h("div", { class: "card stack", "data-print-files": "", "aria-live": "polite", "aria-busy": "true" });
  root.append(h("h2", {}, SW.t("prod_files_title")), box);
  if (!filesVisible()) {
    box.removeAttribute("aria-busy");
    box.append(h("p", { role: "status" }, SW.t("prod_denied")));
    return;
  }

  function paint(data, saved) {
    const facts = [h("dt", {}, SW.t("prod_files_last")), h("dd", { "data-files-last": "" }, data.last_run
      ? [when(data.last_run), " · ", SW.t("prod_files_amount", { files: data.last_files, size: sizeText(data.last_bytes) })]
      : SW.t("prod_files_never"))];
    if (data.next_run) facts.push(h("dt", {}, SW.t("prod_files_next")), h("dd", {}, when(data.next_run)));
    const limits = { min: data.min_days, max: data.max_days };
    const field = SW.field({
      type: "number",
      name: "keep_days",
      label: SW.t("prod_files_field"),
      value: String(data.keep_days),
      hint: SW.t("prod_files_hint", limits),
      check: v => {
        const days = /^\d{1,5}$/.test(v.trim()) ? Number(v) : -1;
        return days === 0 || (days >= data.min_days && days <= data.max_days) ? null : SW.t("prod_files_bad", limits);
      },
    });
    const refused = h("p", { class: "result", role: "status" }); // why the Hub did not take the number
    const save = async days => {
      await api("production/file-retention", { keep_days: days });
      await load(true);
    };
    const press = async e => {
      const wrong = field._check();
      SW.fieldError(field, wrong);
      if (wrong) return;
      const days = Number(field._control.value), opener = e.currentTarget;
      const show = err => { SW.result(refused, "bad", hubText(err.message)); }; // answers nothing: a refused preview has no reply
      SW.result(refused, null);
      if (!days || (data.keep_days && days >= data.keep_days)) { await save(days).catch(show); return; }
      const reply = await api("production/file-retention?keep_days=" + days).catch(show);
      if (!reply) return;
      const { preview } = reply;
      await SW.ask({
        kind: "destructive",
        title: SW.t("prod_files_confirm_title", { days }),
        text: SW.t("prod_files_confirm_text", { files: preview.files, size: sizeText(preview.bytes) }),
        confirm: SW.t("prod_files_confirm"),
        opener,
        run: () => save(days),
      });
    };
    box.replaceChildren(
      h("p", {}, SW.t("prod_files_what")),
      data.in_database ? h("p", { class: "muted" }, SW.t("prod_files_disk")) : "",
      h("p", { "data-files-now": "" }, data.keep_days
        ? SW.t("prod_files_now_days", { days: data.keep_days }) : SW.t("prod_files_now_forever")),
      h("dl", {}, facts),
      field,
      h("div", { class: "actions" }, SW.btn(SW.t("prod_files_save"), {
        cls: "btn--primary", action: "print-files-save", run: press })),
      refused,
      saved ? h("p", { role: "status" }, SW.t("prod_files_saved")) : "");
  }

  async function load(saved) {
    try {
      const data = await api("production/file-retention");
      if (box.isConnected) paint(data, saved);
    } catch (e) {
      if (box.isConnected) box.replaceChildren(h("p", { role: "status" },
        e.status === 401 || e.status === 403 ? SW.t("prod_denied") : hubText(e.message)));
    } finally {
      box.removeAttribute("aria-busy");
    }
  }
  later(load());
}
