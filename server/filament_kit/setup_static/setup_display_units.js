/** Browser-local display preferences; mutation and reporting APIs always receive canonical quantities. */
const DISPLAY_UNITS_KEY = "spoolwarden.display-units.v1"; // Storage key shared by Hub views on this browser.
const choices = { mass: ["auto", "g", "kg", "oz", "lb"], temperature: ["C", "F"], currency: ["symbol", "code"] }; // Supported render modes.

export function displayPreferences(values) {
  if (!values) { try { values = JSON.parse(localStorage.getItem(DISPLAY_UNITS_KEY)) || {}; } catch { values = {}; } }
  return Object.fromEntries(Object.entries(choices).map(([k, valid]) => [k, valid.includes(values[k]) ? values[k] : valid[0]]));
}

export function displayMass(g, fallback, pref = displayPreferences()) {
  if (!Number.isFinite(g)) return null;
  if (pref.mass === "auto") return fallback(g);
  const unit = { g: ["gram", 1], kg: ["kilogram", 1000], oz: ["ounce", 28.349523125], lb: ["pound", 453.59237] }[pref.mass];
  return new Intl.NumberFormat(document.documentElement.lang || undefined, { style: "unit", unit: unit[0],
    maximumFractionDigits: pref.mass === "g" ? 1 : 3 }).format(g / unit[1]);
}

export function displayTemperature(c, pref = displayPreferences()) {
  if (!Number.isFinite(c)) return null;
  return new Intl.NumberFormat(document.documentElement.lang || undefined, { style: "unit",
    unit: pref.temperature === "F" ? "fahrenheit" : "celsius", maximumFractionDigits: 2 }).format(pref.temperature === "F" ? c * 9 / 5 + 32 : c);
}

export function displayMoney(amount, currency, pref = displayPreferences()) {
  if (!Number.isFinite(amount) || !/^[A-Z]{3}$/.test(currency || "")) return null;
  return new Intl.NumberFormat(document.documentElement.lang || undefined, { style: "currency", currency, currencyDisplay: pref.currency }).format(amount);
}

export function unitControls() {
  const { h, t, field } = globalThis.SW;
  const saved = displayPreferences(), status = h("p", { role: "status" });
  return h("fieldset", {}, h("legend", {}, t("units_title")), ...Object.entries(choices).map(([k, valid]) => {
    const f = field({ type: "select", label: t("units_" + k), value: saved[k],
      options: valid.map(v => ({ value: v, label: t("units_choice_" + v.toLowerCase()) })) });
    f._control.addEventListener("change", () => {
      try { localStorage.setItem(DISPLAY_UNITS_KEY, JSON.stringify(displayPreferences({ ...displayPreferences(), [k]: f._control.value }))); status.textContent = t("units_saved"); }
      catch { f._control.value = displayPreferences()[k]; status.textContent = t("units_unavailable"); }
    });
    return f;
  }), status);
}
