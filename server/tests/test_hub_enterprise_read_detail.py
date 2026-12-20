"""Mounted Enterprise read errors with simulated overview responses and explicit retries."""
import json
from pathlib import Path

import pytest

from test_hub_page_audit import _serve, hub_app  # noqa: F401
from test_hub_presets_ui import AsHttps, T
from test_mr_at_x0059_x0154_enterprise_error import ENTERPRISE_ON
from w2c01_lib import drive

STRINGS = Path(__file__).resolve().parents[2] / "strings"  # the catalogues of every language


@pytest.fixture
def localized_hub(hub_app, lang, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SPOOLWARDEN_STRINGS_DIR", str(STRINGS))
    app = AsHttps(hub_app[0])

    async def initial(scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/setup":
            headers = [(k, v) for k, v in scope["headers"] if k != b"accept-language"]
            scope = dict(scope, headers=headers + [(b"accept-language", lang.encode())])
        await app(scope, receive, send)

    running = _serve(initial, hub_app[1])
    try:
        yield running.url + "/setup"
    finally:
        running.stop()


# page prelude: the selected language, the overview replies in order and the other requests the page makes
ARM = """
localStorage.setItem("spoolwarden.language", window.lang);
document.cookie = "spoolwarden_lang=" + window.lang + "; path=/";
const state = "GET /setup/api/state", patch = window.__patch[state];
let snapshot;
window.__patch[state] = j => (snapshot = patch(j));
window.__fake["POST /setup/api/state"] = () => ({ status: 200, json: snapshot });
window.__fake["GET /setup/api/auth/factors"] = () => ({ status: 200, json: { factors: [], credentials: [] } });
window.reads = 0;
window.__fake["GET /setup/api/enterprise/overview"] = () =>
  window.replies[window.reads++] || { status: 200, json: { counts_locked: true } };
"""

# page script: open Enterprise, read each refusal, press retry and read the recovered overview
DRIVE = """
await pageUp();
await until(() => document.documentElement.lang === window.lang && SW.t("common_try_again") === window.retry,
            "selected catalogue");
const errors = [], original = window.hubError;
window.hubError = (...args) => {
  const e = original(...args);
  errors.push(e);
  return e;
};
location.hash = "#enterprise";
const panel = () => document.querySelector('[data-section="enterprise"] .ent__panel');
const rows = [];
for (const reply of window.replies) {
  const button = await until(() => {
    const b = panel()?.querySelector(".error-state button");
    return b && !b.disabled && b.getClientRects().length && b;
  }, "visible retry");
  const text = panel().querySelector(".error-state__text");
  rows.push({ heading: panel().querySelector(".error-state__title").innerText,
              reason: text.innerText, markup: !!text.childElementCount, all: panel().textContent,
              label: button.getAttribute("aria-label") || button.innerText.trim() });
  button.click();
  await until(() => !button.isConnected, "previous error removed");
}
await until(() => panel()?.querySelector(".ent__toggles"), "recovered overview");
return { rows, reads: window.reads, errors: errors.map(e => ({ status: e.status, json: e.data })),
         recovered: panel().innerText.includes(SW.t("ent_overview_title")) && !panel().querySelector(".error-state"),
         writes: window.__calls.filter(c => c.key.startsWith("POST /setup/api/enterprise/")).length };
"""


@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_enterprise_read_detail(localized_hub, tmp_path, lang):
    catalog = json.loads((STRINGS / f"{lang}.json").read_text(encoding="utf-8"))
    detail = {"en": "review EN-73", "de": "Prüfvermerk DE-73", "ru": "Запись проверки RU-73"}[lang]
    replies, expected = [], []
    for status, body, key in (
        (401, {"error": "login_required", "login_required": True}, "ent_signin_title"),
        (403, {"error": "insufficient permission"}, "ent_perm_na_title"),
        (503, {"error": "ent_db_unavailable", "code": "ent_db_unavailable",
               "message": T("ent_db_unavailable_banner")}, "ent_db_unavailable_banner"),
    ):
        reason = catalog[key]
        for extra in (None, reason, detail + " <b>OK</b>!"):
            replies.append({"status": status, "json": body if extra is None else dict(body, message=extra)})
            expected.append((reason, extra if extra != reason else None))
    init = (f"window.lang={json.dumps(lang)}; window.retry={json.dumps(catalog['common_try_again'])};"
            f"window.replies={json.dumps(replies)};")
    result = drive(localized_hub, tmp_path, "enterprise_detail", DRIVE, init + ENTERPRISE_ON + ARM)
    assert result["reads"] == len(replies) + 1 and result["recovered"] and not result["writes"]
    assert result["errors"] == replies
    for row, (reason, extra) in zip(result["rows"], expected, strict=True):
        assert row["heading"] == catalog["enterprise_error"].replace("{reason}", "").strip()
        assert row["label"] == catalog["common_try_again"] and not row["markup"]
        assert row["reason"] == (f"{reason} {extra}" if extra else reason)
        if extra:
            assert row["all"].count(extra) == 1
