"""Read-only dark-mode Gateway Device Status HTML renderer and formatting helpers."""
from __future__ import annotations

import html
import json
import math
import re
import urllib.parse

_DEVICE_UI_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>__PAGE_TITLE__</title>
  <style>
    :root {
      --bg: #11161c; --panel: #19212a; --border: #2a3644; --text: #e6edf3;
      --muted: #8b949e; --ok: #2ea043; --warn: #d29922; --bad: #f85149; --accent: #2f81f7;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 20px; }
    .wrap { max-width: 920px; margin: 0 auto; display: grid; gap: 16px; }
    .hdr { display: flex; justify-content: space-between; align-items: center; gap: 12px; background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 18px; }
    .hdr-main { min-width: 0; flex: 1 1 auto; }
    .title { font-size: 18px; font-weight: 600; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .sub { font-size: 12px; color: var(--muted); margin-top: 2px; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .badge { flex: 0 0 auto; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #1f2a36; border: 1px solid var(--border); }
    .badge.ok { color: #7ee787; border-color: var(--ok); }
    .badge.bad { color: #ffa198; border-color: var(--bad); }
    .banner { padding: 10px 14px; border-radius: 8px; border: 1px solid var(--warn); background: rgba(210,153,34,0.12); color: #f0c674; font-size: 13px; }
    .banner.err { border-color: var(--bad); background: rgba(248,81,73,0.14); color: #ffa198; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; }
    .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px; min-width: 0; overflow: hidden; }
    .lbl { font-size: 11px; text-transform: uppercase; letter-spacing: .05em; color: var(--muted); }
    .val { font-size: 22px; font-weight: 600; margin-top: 6px; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .small { font-size: 12px; color: var(--muted); margin-top: 4px; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; table-layout: fixed; }
    th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .col-name { max-width: 340px; }
    th { color: var(--muted); font-weight: 500; font-size: 12px; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="hdr">
      <div class="hdr-main">
        <div class="title" id="pname" title="__HEADER_TITLE__">__HEADER_TITLE__</div>
        <div class="sub" id="updated">Connecting to gateway...</div>
      </div>
      <div class="badge" id="connBadge">POLLING</div>
    </div>

    <div class="banner" id="noticeBanner">
      Mediated read-only gateway: uploads are held in Spoolwarden pending manual approval; raw printer controls are disabled.
    </div>

    <div class="grid">
      <div class="card">
        <div class="lbl">Printer State</div>
        <div class="val" id="pstate">—</div>
        <div class="small" id="kstate">Klipper: —</div>
      </div>
      <div class="card">
        <div class="lbl">Heated Bed</div>
        <div class="val" id="bed">— °C</div>
        <div class="small" id="bedTgt">Target: — °C</div>
      </div>
      <div class="card">
        <div class="lbl">Extruder</div>
        <div class="val" id="ext">— °C</div>
        <div class="small" id="extTgt">Target: — °C</div>
      </div>
      <div class="card">
        <div class="lbl">Active Job</div>
        <div class="val" id="prog">—</div>
        <div class="small" id="fname">No active job</div>
      </div>
    </div>

    <div class="card">
      <div class="lbl" style="margin-bottom:8px;">Held Spoolwarden Uploads (No Auto-Start)</div>
      <table>
        <thead><tr><th>Filename</th><th>Size</th><th>SHA-256</th><th>Status</th></tr></thead>
        <tbody id="heldBody"><tr><td colspan="4" class="small">No held uploads yet.</td></tr></tbody>
      </table>
    </div>
  </div>
  <script>
    const STATUS_URL = __STATUS_URL_JSON__;
    function clampText(str, maxLen = 42) {
      const s = String(str ?? "");
      if (maxLen <= 0) return "";
      if (s.length <= maxLen) return s;
      return maxLen === 1 ? "…" : s.slice(0, maxLen - 1) + "…";
    }
    function formatSize(bytes) {
      const raw = Number(bytes);
      const n = Number.isFinite(raw) ? Math.max(0, raw) : 0;
      if (n < 1024) return Math.trunc(n) + " B";
      if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
      if (n < 1073741824) return (n / 1048576).toFixed(2) + " MB";
      return (n / 1073741824).toFixed(2) + " GB";
    }
    function escapeHtml(text) {
      return String(text ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }
    function setText(id, fullText, maxLen = 42) {
      const el = document.getElementById(id);
      if (!el) return;
      const s = String(fullText ?? "");
      el.textContent = clampText(s, maxLen);
      el.title = s;
    }
    function formatTemp(val, digits) {
      if (val === null || val === undefined || (typeof val === "string" && val.trim() === "")) return "— °C";
      const n = Number(val);
      if (!Number.isFinite(n)) return "— °C";
      return n.toFixed(digits) + " °C";
    }
    async function refresh() {
      const badge = document.getElementById("connBadge");
      const banner = document.getElementById("noticeBanner");
      try {
        const res = await fetch(STATUS_URL, { cache: "no-store" });
        if (!res.ok) throw new Error("HTTP " + res.status);
        const d = await res.json();
        const updatedAt = d.updated_utc || d.observed_at_utc || d.received_at_utc || "";
        document.getElementById("updated").textContent = updatedAt ? ("Updated: " + updatedAt) : "Connected";
        const isConnected = d.connected === true || d.connection_state === "connected";
        if (!isConnected) {
          badge.textContent = "UNAVAILABLE";
          badge.className = "badge bad";
          banner.className = "banner err";
          banner.textContent = "Upstream printer unavailable or stale; no fabricated status shown.";
          setText("pstate", d.connection_state || "unavailable", 28);
          setText("kstate", "Klipper: —", 36);
          setText("bed", "— °C", 20);
          setText("bedTgt", "Target: — °C", 28);
          setText("ext", "— °C", 20);
          setText("extTgt", "Target: — °C", 28);
          setText("prog", "—", 20);
          setText("fname", "No active job", 36);
          const body = document.getElementById("heldBody");
          if (body) {
            body.innerHTML = '<tr><td colspan="4" class="small">No held uploads yet.</td></tr>';
          }
          return;
        }
        badge.textContent = "ONLINE";
        badge.className = "badge ok";
        banner.className = "banner";
        banner.textContent = "Mediated read-only gateway: uploads are held in Spoolwarden pending manual approval; raw printer controls are disabled.";
        const temps = d.temperatures_c || {};
        const pstate = d.state || d.printer_state || "unknown";
        const klippy = d.klippy_state || d.connection_state || "ready";
        const bedActual = d.bed_actual !== undefined ? d.bed_actual : temps.bed;
        const extActual = d.extruder_actual !== undefined ? d.extruder_actual : temps.nozzle;
        const pct = d.progress_pct !== undefined ? d.progress_pct : d.progress_percent;
        const jobName = d.filename || d.job_reference || "No active file";
        setText("pstate", pstate, 28);
        setText("kstate", "Klipper: " + klippy, 36);
        setText("bed", formatTemp(bedActual, 2), 20);
        setText("bedTgt", "Target: " + formatTemp(d.bed_target, 1), 28);
        setText("ext", formatTemp(extActual, 2), 20);
        setText("extTgt", "Target: " + formatTemp(d.extruder_target, 1), 28);
        setText("prog", pstate === "printing" && pct !== null && pct !== undefined ? (Number(pct).toFixed(1) + "%") : "Idle", 20);
        setText("fname", jobName, 36);
        const body = document.getElementById("heldBody");
        if (!d.held_uploads || d.held_uploads.length === 0) {
          body.innerHTML = '<tr><td colspan="4" class="small">No held uploads yet.</td></tr>';
        } else {
          body.innerHTML = d.held_uploads.map(u => {
            const fullPath = String(u.path || "");
            const shortPath = escapeHtml(clampText(fullPath, 44));
            const titlePath = escapeHtml(fullPath);
            const sha = escapeHtml(String(u.sha256 || "").slice(0, 12));
            return `<tr><td class="col-name" title="${titlePath}">${shortPath}</td><td>${formatSize(u.size)}</td><td class="mono">${sha}…</td><td>HELD (manual approval)</td></tr>`;
          }).join("");
        }
      } catch (err) {
        badge.textContent = "DISCONNECTED";
        badge.className = "badge bad";
        banner.className = "banner err";
        banner.textContent = "Gateway unreachable (" + err.message + "); status stale.";
      }
    }
    refresh();
    setInterval(refresh, 2000);
  </script>
</body>
</html>
"""  # Read-only dark-mode Device Status HTML shell with CSS overflow protection and polling.


def clamp_text(value: object, max_len: int = 42) -> str:
    """Clamp arbitrary text to max_len characters with an ellipsis when truncated."""
    text = "" if value is None else str(value)
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return "…"
    return text[: max_len - 1] + "…"


def format_size(num_bytes: int | float | None) -> str:
    """Format byte counts into B, KB, MB, or GB using 1024-byte binary units."""
    raw = float(num_bytes or 0)
    n = max(0.0, raw) if math.isfinite(raw) else 0.0
    if n < 1024:
        return f"{int(n)} B"
    if n < 1048576:
        return f"{n / 1024:.1f} KB"
    if n < 1073741824:
        return f"{n / 1048576:.2f} MB"
    return f"{n / 1073741824:.2f} GB"


def _safe_json_for_script(val: object) -> str:
    """Serialize a value to JSON escaped for safe embedding inside an HTML <script> block."""
    return (
        json.dumps(val)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_device_status_html(
    endpoint_id: str,
    *,
    status_url: str | None = None,
    title: str = "Spoolwarden Gateway",
) -> str:
    """Render the read-only dark-mode Device Status HTML for an authenticated gateway endpoint."""
    safe_endpoint = html.escape(str(endpoint_id), quote=True)
    safe_title = html.escape(str(title), quote=True)
    page_title = f"{safe_title} — Device Status"
    header_title = f"{safe_title} — {safe_endpoint}"
    encoded_endpoint = urllib.parse.quote(str(endpoint_id), safe="")
    resolved_url = status_url or f"/api/production/v1/gateway/endpoints/{encoded_endpoint}/status"
    replacements = {
        "__PAGE_TITLE__": page_title,
        "__HEADER_TITLE__": header_title,
        "__STATUS_URL_JSON__": _safe_json_for_script(resolved_url),
    }
    return re.sub(
        r"__PAGE_TITLE__|__HEADER_TITLE__|__STATUS_URL_JSON__",
        lambda match: replacements[match.group(0)],
        _DEVICE_UI_TEMPLATE,
    )
