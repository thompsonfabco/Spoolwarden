// Spoolwarden shared UI constants: timeouts, polling intervals, profiles, status words, and theme metadata.

export const ANNOUNCE_DELAY_MS = 30;
export const TOOLTIP_SHOW_DELAY_MS = 500;
export const TOOLTIP_HIDE_DELAY_MS = 100;
export const TOAST_DURATION_MS = 5000;
export const TOAST_LONG_DURATION_MS = 10000;
export const TOAST_MIN_REMAINING_MS = 1000;
export const MENU_TYPEAHEAD_MS = 600;
export const SEARCH_DEBOUNCE_MS = 300;
export const COPY_RESET_MS = 3000;
export const LOADING_SLOW_MS = 10000;
export const LOADING_TIMEOUT_MS = 30000;
export const API_TIMEOUT_MS = 30000;

export const DAY_MS = 86400000;
export const WEEK_MS = 7 * DAY_MS;
export const ALERTS_SKEW_MS = 10 * 60000;
export const ALERTS_POLL_INTERVAL_MS = 10000;
export const ALERTS_PAINT_INTERVAL_MS = 30000;
export const ALERTS_ROLE_CLEAR_MS = 4000;
export const ALERTS_DEFAULT_LIMIT = 200;

export const JOB_POLL_MS = 1000;
export const JOB_START_WAIT_MS = 60000; // how long a started job may take to open its log before the page says there is no result
export const JOB_LATE_POLL_MS = 10000; // how often the page still asks for that job after it has said so
export const JOB_RESTART_SWITCH_MS = 200;
export const JOB_RESTART_POLL_MS = 2000;
export const JOB_RESTART_LATE_MS = 120000;
export const JOB_DOWN_PROBE_MS = 10000;
export const JOB_BACK_HIDE_MS = 5000;
export const JOB_UPDATED_TOAST_MS = 300;

export const PROFILES = {
  console: { nav: "rail", collection: "table", detail: "inline" },
  workbench: { nav: "sidebar", collection: "cards", detail: "card" },
  palette: { nav: "pills", collection: "tiles", detail: "sheet" },
  panes: { nav: "list", collection: "rows", detail: "pane" },
};

export const WORDS = {
  connected: ["s-filled", "ok", "status_connected"],
  offline: ["s-hollow", "bad", "status_offline"],
  not_configured: ["s-hollow", "muted", "status_not_configured"],
  on: ["s-filled", "ok", "status_on"],
  off: ["s-hollow", "muted", "status_off"],
  set: ["s-filled", "ok", "status_set"],
  not_set: ["s-hollow", "muted", "status_not_set"],
  ok: ["s-filled", "ok", "status_ok"],
  needs_look: ["s-triangle", "warn", "status_needs_look"],
  note: ["s-diamond", "info", "status_note"],
  as_detected: ["s-hollow", "muted", "status_as_detected"],
  revised_ai: ["i-info", "info", "status_revised_ai"],
  edited: ["i-pencil", "info", "status_edited"],
  running: ["s-half", "run", "status_running"],
  done: ["s-filled", "ok", "status_done"],
  failed: ["s-octagon", "bad", "status_failed"],
  high: ["s-filled", "ok", "confidence_high"],
  medium: ["s-triangle", "warn", "confidence_medium"],
  low: ["s-octagon", "bad", "confidence_low"],
  not_on_label: ["s-hollow", "muted", "confidence_not_on_label"],
};

export const KIND_SHAPE = { ok: "s-filled", bad: "s-octagon", warn: "s-triangle", info: "s-diamond", neutral: "s-hollow" };
export const BANNER_ICON = { info: "info", warn: "warning", bad: "error", ok: "check" };
export const APPEAR = { light: ["sun", "appearance_light"], dark: ["moon", "appearance_dark"], system: ["half-circle", "appearance_system"] };
export const THEMES = ["console", "workbench", "palette", "panes"];

export const LOCK_STATES = {
  locked: ["lock", "lock_locked", "lock_hint_locked", "lock_name_locked"],
  unlocked: ["lock-open", "lock_unlocked", "lock_hint_unlocked", "lock_name_unlocked"],
  trusted: ["shield", "lock_trusted", "lock_hint_trusted", "lock_name_trusted"],
};

export const JOB_STATUS_WORD = { running: "status_running", done: "status_done", failed: "status_failed", unknown: "status_needs_look" }; // the word of each job state, for the top bar
