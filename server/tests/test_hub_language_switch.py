"""Choosing a language in Setup: the page never loads itself again. The choice is stored and a lasting message under the picker says the
new language appears when the page is loaded again and what is not saved is lost then; Reload now (by keyboard too) loads the same
section in the new language. The message stays through every refresh and redraw and goes when the old language is chosen again; the
language the page already has shows no message; nothing waits for a language file."""
import json
import threading
from pathlib import Path

import pytest

import w2c01_lib as driver
from test_hub_page_audit import _serve, hub_app
from test_hub_presets_ui import AsHttps, hub

pytestmark = pytest.mark.browser_audit  # every test here drives the page in a browser
ROOT = Path(__file__).resolve().parents[2]  # the repository root, where strings/ holds the catalogues

@pytest.fixture(autouse=True)
def strings(monkeypatch):
    """The Hub serves the real language catalogues."""
    monkeypatch.setenv("SPOOLWARDEN_STRINGS_DIR", str(ROOT / "strings"))


# page prelude: a signing key answer for the webhook form and one custom field per entity (Inventory has fields to type in)
ARM = """
window.__fake["GET /setup/api/webhooks"] = () => ({ json: { rules: [], kinds: ["backup.finished"], deliveries: [] } });
window.__fake["POST /setup/api/webhooks"] = () => ({ json: { signing_key: "key-once-77" } });
"""

# page script: choose the language; the page must stay as it is and show the lasting message (this runs before the Reload now press)
CHANGE_PAGE = """
await pageUp();
if (SW.lock.state !== "unlocked") await unlockWithCode();
window.alive = true;
location.hash = "#settings/appearance";
const pick = await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="ru"]') && p; }, "installed locales");
pick.value = "TARGET_LANG";
pick.dispatchEvent(new Event("change", { bubbles: true }));
await sleep(1500);
const box = () => $('[name="appearance.language"]').closest(".settings__choice");
return { alive: window.alive === true, lang: document.documentElement.lang, text: box().textContent, later: T("settings_language_later"),
  reload: !!btnIn(box(), T("settings_language_reload")) };
"""
# page script: put the keyboard focus on Reload now and press Enter (the page is loaded again by that press)
PRESS = """
const button = btnIn($('[name="appearance.language"]').closest(".settings__choice"), T("settings_language_reload"));
button.focus();
const focused = document.activeElement === button;
setTimeout(() => __drive(JSON.stringify({ keys: ["Enter"] })), 50);
return { focused };
"""
# page script: what the reloaded page shows
AFTER_PAGE = """
await pageUp();
await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="ru"]'); }, "installed locales");
const label = (href) => $('a.nav__item[href="' + href + '"] .nav__label').textContent.trim();
return { hash: location.hash, lang: document.documentElement.lang, picker: $('[name="appearance.language"]')?.value ?? null,
  note: $('[name="appearance.language"]').closest(".settings__choice").querySelector(".result").textContent,
  settings: T("nav_settings"), overview: label("#overview"), spools: label("#spools"), title: $("h1").textContent.trim() };
"""
# driver step: for German and Russian: choose, check the page stays, press Reload now, wait for the new document, read it
LOOP = r"""
    const r={result:{value:[]}};
    const run=async(body)=>{
      const reply=await send("Runtime.evaluate",{expression:"(async()=>{\n"+script+"\n"+body+"\n})()",awaitPromise:true,returnByValue:true},120000);
      if(reply.exceptionDetails)throw Error(JSON.stringify(reply.exceptionDetails.exception?.description));
      return reply.result.value;
    };
    for(const code of ["de","ru"]){
      const before=await run(CHANGE.replaceAll("TARGET_LANG",code));
      const prior=(await send("Page.getFrameTree")).frameTree.frame.loaderId;
      before.press=await run(PRESS);
      const deadline=performance.now()+30000;
      for(;;){
        if(performance.now()>deadline)throw Error("no reload after Reload now for "+code+JSON.stringify(before));
        await sleep(50);
        let id;
        try{id=(await send("Page.getFrameTree")).frameTree.frame.loaderId;}catch{continue;}
        if(id!==prior&&(await send("Runtime.evaluate",{expression:"document.readyState",returnByValue:true})).result.value==="complete")break;
      }
      r.result.value.push({code,before,after:await run(AFTER)});
    }
"""


def test_the_page_stays_until_reload_now_is_pressed_and_then_has_the_new_language(hub, tmp_path, monkeypatch):
    original = driver.DRIVER.read_text(encoding="utf8")
    start = original.index('    const r = await send("Runtime.evaluate", { expression: `(async')
    end = original.index('    if (args.shot', start)
    loop = LOOP.replace("CHANGE", json.dumps(CHANGE_PAGE)).replace("AFTER", json.dumps(AFTER_PAGE)).replace("PRESS", json.dumps(PRESS))
    local = driver.DRIVER.with_name("language_switch_driver.mjs")  # the driver with the language loop, removed after the run
    local.write_text(original[:start] + loop + original[end:], encoding="utf8")
    monkeypatch.setattr(driver, "DRIVER", local)
    try:
        pages = driver.drive(hub, tmp_path, "switch", "", ARM)
    finally:
        local.unlink(missing_ok=True)
    assert [p["code"] for p in pages] == ["de", "ru"]
    for page, old in zip(pages, ["en", "de"]):  # the second page starts in the language the first one was loaded in
        code, before, after = page["code"], page["before"], page["after"]
        assert before["alive"] and before["lang"] == old and before["reload"] and before["later"] in before["text"], before
        assert before["press"]["focused"], before
        assert before["later"] not in after["note"] and after["note"].strip() == "", after
        cat = json.loads((ROOT / "strings" / (code + ".json")).read_text(encoding="utf8"))
        assert after["hash"] == "#settings/appearance" and after["lang"] == code and after["picker"] == code
        assert after["settings"] == cat["nav_settings"] and after["overview"] == cat["nav_overview"] and after["spools"] == cat["nav_spools"], after


# page script: type into each field of every Settings group in turn, change the language, and read what the page did
EVERY_FIELD = """
await pageUp();
await unlockWithCode();
window.alive = true;
location.hash = "#settings";
await until(() => $$(".settings__group").length >= 10 && !$('main [aria-busy="true"]:not(button)'), "the groups");
await sleep(1500);
const pick = () => $('[name="appearance.language"]');
await until(() => pick() && pick().querySelector('option[value="de"]'), "installed locales");
const fields = $$(".settings__group input, .settings__group textarea, .settings__group select").filter((c) =>
  !["hidden", "checkbox", "radio", "submit", "button", "file"].includes(c.type) && !/language$/.test(c.name) && c.getClientRects().length && !c.disabled);
const rows = [];
let flip = false;
for (const field of fields) {
  const group = field.closest(".settings__group")?.dataset.id;
  if (field.tagName === "SELECT") { const other = [...field.options].find((o) => o.value !== field.value); if (!other) continue; field.value = other.value; field.dispatchEvent(new Event("change", { bubbles: true })); }
  else typeInto(field, field.type === "number" ? "7" : "typed 7");
  const typed = field.value;
  flip = !flip;
  pick().value = flip ? "de" : "ru";
  pick().dispatchEvent(new Event("change", { bubbles: true }));
  const note = pick().closest(".settings__choice");
  await until(() => btnIn(note, "Reload now"), "the message");
  rows.push({ group, name: field.name || field.id, kept: field.isConnected && field.value === typed, alive: window.alive === true,
    reload: !!btnIn(pick().closest(".settings__choice"), "Reload now"), lang: document.documentElement.lang, text: note.textContent });
  field.remove();
}
return { rows, groups: $$(".settings__group").length };
"""


def test_a_typed_field_anywhere_in_settings_keeps_the_page_as_it_is(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "every_field", EVERY_FIELD, ARM)
    rows = out["rows"]
    assert len(rows) >= 25, rows
    bad = [r for r in rows if not (r["kept"] and r["alive"] and r["reload"] and r["lang"] == "en" and "loaded again" in r["text"] and "not saved" in r["text"])]
    assert not bad, bad


# page script: the message and its state through the choices, a state refresh and a redraw of the group
NOTE_LIFE = """
await pageUp();
await unlockWithCode();
window.alive = true;
location.hash = "#settings/appearance";
await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="de"]') && p; }, "installed locales");
const pick = () => $('[name="appearance.language"]');
const note = () => pick().closest(".settings__choice").textContent;
const choose = async (code) => { pick().value = code; pick().dispatchEvent(new Event("change", { bubbles: true })); await sleep(700); };
const out = {};
await choose("en");
out.same = { text: note(), stored: localStorage.getItem("spoolwarden.language") };
await choose("de");
out.chosen = { text: note(), reload: !!btnIn(pick().closest(".settings__choice"), "Reload now") };
document.dispatchEvent(new Event("sw:state-ready"));
await sleep(700);
out.refreshed = note();
location.hash = "#settings/general";
await until(() => $('[name="general.language"]'), "General");
location.hash = "#settings/appearance";
await until(() => pick(), "Appearance again");
await sleep(1500);
out.redrawn = { text: note(), picker: pick().value, reload: !!btnIn(pick().closest(".settings__choice"), "Reload now") };
await choose("en");
out.back = { text: note(), stored: localStorage.getItem("spoolwarden.language") };
out.alive = window.alive === true;
out.lang = document.documentElement.lang;
return out;
"""


def test_the_message_stays_through_refresh_and_redraw_and_goes_with_the_old_language(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "note_life", NOTE_LIFE, ARM)
    assert "loaded again" not in out["same"]["text"] and "Reload now" not in out["same"]["text"], out
    assert "loaded again" in out["chosen"]["text"] and out["chosen"]["reload"], out
    assert "not saved" in out["chosen"]["text"] and "stay" not in out["chosen"]["text"] and "unlocked" not in out["chosen"]["text"], out
    assert "loaded again" in out["refreshed"], out
    assert "loaded again" in out["redrawn"]["text"] and out["redrawn"]["picker"] == "de" and out["redrawn"]["reload"], out
    assert "loaded again" not in out["back"]["text"], out
    assert out["alive"] and out["lang"] == "en", out


# page script: show a webhook signing key, change the language, read the form
WEBHOOK_KEY = """
await pageUp();
await unlockWithCode();
window.alive = true;
location.hash = "#settings/general";
const panel = await until(() => $$("summary").find((s) => s.textContent.includes(T("hook_title")))?.parentElement, "the webhook panel");
panel.open = true;
const save = await until(() => btnIn(panel, T("hook_save")), "the form");
typeInto($("input", panel), "https://hooks.example.test/a");
save.click();
await until(() => panel.textContent.includes("key-once-77"), "the key");
const pick = $('[name="appearance.language"]');
pick.value = "de";
pick.dispatchEvent(new Event("change", { bubbles: true }));
await sleep(500);
await until(() => btnIn(pick.closest(".settings__choice"), "Reload now"), "Reload now, after the language file");
return { alive: window.alive === true, open: panel.isConnected && panel.open, key: panel.textContent.includes("key-once-77"),
  lang: document.documentElement.lang, reload: !!btnIn(pick.closest(".settings__choice"), "Reload now") };
"""


def test_the_webhook_form_and_its_one_time_key_stay_through_a_language_change(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "webhook_key", WEBHOOK_KEY, ARM)
    assert out == {"alive": True, "open": True, "key": True, "lang": "en", "reload": True}


# page script: type into a field, change the language and time the change; the language file is slow or missing
SLOW_FILE = """
await pageUp();
await unlockWithCode();
location.hash = "#settings/appearance";
const pick = await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="de"]') && p; }, "installed locales");
location.hash = "#settings/general";
const name = await until(() => $('[name="general.server_name"], [name="server_name"]'), "a General field");
typeInto(name, "Typed name");
location.hash = "#settings/appearance";
await sleep(300);
const t0 = performance.now();
pick.value = "de";
pick.dispatchEvent(new Event("change", { bubbles: true }));
const took = performance.now() - t0;
await until(() => btnIn(pick.closest(".settings__choice"), "Reload now"), "Reload now, with no language file answered");
return { took, kept: name.value === "Typed name", reload: !!btnIn(pick.closest(".settings__choice"), "Reload now"), lang: document.documentElement.lang };
"""


@pytest.fixture(params=["slow", "missing"])
def slow_hub(hub_app, request):
    """The Hub with the language files not answered before the test is over, or not found."""
    import anyio
    app = AsHttps(hub_app[0])
    over = threading.Event()      # set at the end of the test: a held language file is answered then

    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/setup/api/strings/"):
            if request.param == "slow":
                while not over.is_set():
                    await anyio.sleep(0.05)
            else:
                await send({"type": "http.response.start", "status": 404, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    running = _serve(wrapped, hub_app[1])
    try:
        yield running.url + "/setup"
    finally:
        over.set()
        running.stop()


def test_a_language_change_does_not_wait_for_a_slow_or_missing_language_file(slow_hub, tmp_path):
    out = driver.drive(slow_hub, tmp_path, "slow_file", SLOW_FILE, ARM)
    assert out["took"] < 500 and out["kept"] and out["reload"] and out["lang"] == "en", out


@pytest.fixture
def polish_hub(hub_app, monkeypatch):
    """A Hub whose language is German, asked by a browser that wants Polish, then English: the page is made in English."""
    from spoolwarden import languages
    languages.set_hub_language("de")
    app = AsHttps(hub_app[0])

    async def asked(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, headers=[(k, v) for k, v in scope["headers"] if k != b"accept-language"] + [(b"accept-language", b"pl,en;q=0.8")])
        await app(scope, receive, send)

    running = _serve(asked, hub_app[1])
    try:
        yield running.url + "/setup"
    finally:
        running.stop()


# page script: nobody chose a language, then each choice in turn; a stored choice whose cookie is gone is written again
NOBODY_CHOSE = """
Object.defineProperty(navigator, "language", { get: () => "pl", configurable: true });      // what the browser reports: Polish, then English
Object.defineProperty(navigator, "languages", { get: () => ["pl", "en"], configurable: true });
await pageUp();
await unlockWithCode();
location.hash = "#settings/appearance";
await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="de"]') && p; }, "installed locales");
await sleep(1000);
const pick = () => $('[name="appearance.language"]');
const note = () => $(".result", pick().closest(".settings__choice"))?.textContent || "";
const choose = async (code) => { pick().value = code; pick().dispatchEvent(new Event("change", { bubbles: true })); await sleep(900); };
const out = { lang: document.documentElement.lang, start: note() };
await choose("de");
out.german = note();
await choose("");
out.browser = note();
await choose("en");
out.english = note();
await choose("de");
document.cookie = "spoolwarden_lang=; path=/; max-age=0";
await setLangApply();
await sleep(300);
out.cookie = document.cookie.includes("spoolwarden_lang=de");
out.again = note();
return out;
"""


def test_a_message_appears_only_when_the_hubs_rule_gives_another_language(polish_hub, tmp_path):
    out = driver.drive(polish_hub, tmp_path, "nobody_chose", NOBODY_CHOSE, ARM)
    assert out["lang"] == "en" and out["start"] == "", out
    assert "loaded again" in out["german"], out
    assert out["browser"] == "" and out["english"] == "", out
    assert out["cookie"] and "loaded again" in out["again"], out


# page script parts of the tests below: the Appearance picker, its message, and a choice made in another tab (same storage and cookie)
PICKER = """
await pageUp();
await unlockWithCode();
location.hash = "#settings/appearance";
await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="de"]') && p; }, "installed locales");
await sleep(1000);
const pick = () => $('[name="appearance.language"]');
const note = () => $(".result", pick().closest(".settings__choice"))?.textContent || "";
const choose = (code) => { pick().value = code; pick().dispatchEvent(new Event("change", { bubbles: true })); };
const otherTab = (code) => {
  if (code) localStorage.setItem("spoolwarden.language", code); else localStorage.removeItem("spoolwarden.language");
  document.cookie = code ? "spoolwarden_lang=" + code + "; path=/" : "spoolwarden_lang=; path=/; max-age=0";
};
"""

# page script: another tab chooses German, then takes the choice back; one refresh of this page after each
OTHER_TAB = PICKER + """
const out = { start: note() };
otherTab("de");
await refresh();
await sleep(1000);
out.chosen = { picker: pick().value, note: note() };
otherTab("");
await refresh();
await sleep(1000);
out.back = { picker: pick().value, note: note() };
return out;
"""


def test_a_choice_in_another_tab_shows_its_message_with_the_first_refresh(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "other_tab", OTHER_TAB, ARM)
    assert out["start"] == "", out
    assert out["chosen"]["picker"] == "de" and "loaded again" in out["chosen"]["note"], out
    assert out["back"] == {"picker": "", "note": ""}, out


# page script before the page's own scripts: this browser keeps no cookie that a script writes
NO_COOKIES = """
Object.defineProperty(document, "cookie", { get: () => "", set: () => {}, configurable: true });
"""
# page script: choose German in a browser that refuses cookies, refresh, then choose the browser's language again
REFUSED = PICKER + """
const out = { start: note() };
choose("de");
await sleep(900);
out.chosen = { note: note(), want: T("settings_language_no_cookie"), reload: !!btnIn(pick().closest(".settings__choice"), T("settings_language_reload")) };
await refresh();
await sleep(1000);
out.refreshed = note();
choose("");
await sleep(900);
out.back = note();
return out;
"""


def test_a_browser_that_keeps_no_cookies_is_told_that_the_choice_has_no_effect(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "refused", REFUSED, ARM + NO_COOKIES)
    assert out["start"] == "" and "cookies" in out["chosen"]["want"], out
    assert all(text.startswith(out["chosen"]["want"]) for text in (out["chosen"]["note"], out["refreshed"])) and not out["chosen"]["reload"], out      # Reload now would change nothing
    assert out["back"] == "", out


# page script: two quick choices whose answers arrive in the wrong order, in both directions
WRONG_ORDER = PICKER + """
const held = () => window.__hold["GET /setup/api/languages"];
const twice = async (first, second) => {
  window.__hold["GET /setup/api/languages"] = [];
  choose(first); await until(() => held().length === 1, "the first question");
  await sleep(400);      // the first question is on its way with the first choice, before the second choice follows
  choose(second); await until(() => held().length === 2, "the second question");
  const [one, two] = held();
  two(); await sleep(500);
  one(); await sleep(700);
  delete window.__hold["GET /setup/api/languages"];
  return note();
};
return { english: await twice("de", "en"), german: await twice("", "de"), picker: pick().value };
"""


def test_an_older_answer_that_arrives_last_does_not_change_the_message(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "wrong_order", WRONG_ORDER, ARM)
    assert out["english"] == "" and "loaded again" in out["german"] and out["picker"] == "de", out


# page script: nobody chose a language here; the Hub's own language changes to German, and back
HUB_CHANGES = PICKER + """
await until(() => $('[name="general.language"]')?.querySelector('option[value="de"]'), "the Hub's languages");
const hubTo = async (code, shown) => {
  const p = $('[name="general.language"]');
  p.value = code; p.dispatchEvent(new Event("change", { bubbles: true }));
  await until(() => calls("settings/language").some((c) => c.body.includes('"' + code + '"')), "the change");
  await maybe(() => shown(note()));      // no refresh and no redraw
  await new Promise((done) => setTimeout(done, 600));      // a second look: the answer has to stay
  return note();
};
return { start: note(), german: await hubTo("de", (n) => n.includes("loaded again")), english: await hubTo("en", (n) => n === "") };
"""


@pytest.fixture
def unknown_hub(hub_app):
    """A Hub asked by a browser that wants only a language the Hub does not have: the Hub's own language decides."""
    app = AsHttps(hub_app[0])

    async def asked(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, headers=[(k, v) for k, v in scope["headers"] if k != b"accept-language"] + [(b"accept-language", b"pl")])
        await app(scope, receive, send)

    running = _serve(asked, hub_app[1])
    try:
        yield running.url + "/setup"
    finally:
        running.stop()


def test_the_message_follows_the_hubs_own_language_at_once(unknown_hub, tmp_path):
    out = driver.drive(unknown_hub, tmp_path, "hub_changes", HUB_CHANGES, ARM)
    assert out["start"] == "" and "loaded again" in out["german"] and out["english"] == "", out


# page script: the Hub's language is changed to German, and before the Hub answers this browser's language is set to English
CHOICE_MEANWHILE = PICKER + """
await until(() => $('[name="general.language"]')?.querySelector('option[value="de"]'), "the Hub's languages");
const route = "POST /setup/api/settings/language";
const held = window.__hold[route] = [];
const hubPick = $('[name="general.language"]');
hubPick.value = "de"; hubPick.dispatchEvent(new Event("change", { bubbles: true }));
await until(() => held.length === 1, "the held change");
choose("en");
await sleep(900);
delete window.__hold[route];
held[0]();
await sleep(1200);
return { picker: pick().value, note: note() };
"""


def test_the_answer_to_a_hub_change_does_not_override_a_choice_made_meanwhile(unknown_hub, tmp_path):
    out = driver.drive(unknown_hub, tmp_path, "choice_meanwhile", CHOICE_MEANWHILE, ARM)
    assert out["picker"] == "en" and out["note"] == "", out      # English stays English: no message about German


# page script before the page's own scripts: cookies are refused until the test allows them
COOKIES_LATER = """
const jar = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
window.__cookiesAllowed = false;
Object.defineProperty(document, "cookie", { get: () => (window.__cookiesAllowed ? jar.get.call(document) : ""),
  set: (value) => { if (window.__cookiesAllowed) jar.set.call(document, value); }, configurable: true });
"""
# page script: choose German while cookies are refused, then allow them and refresh the page once
ALLOWED_LATER = PICKER + """
const out = {};
choose("de");
await sleep(900);
out.refused = note();
window.__cookiesAllowed = true;
await refresh();
await sleep(1500);
out.allowed = note();
out.want = [T("settings_language_no_cookie"), T("settings_language_later")];
return out;
"""


def test_the_cookie_message_goes_with_the_first_refresh_after_cookies_are_allowed(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "allowed_later", ALLOWED_LATER, ARM + COOKIES_LATER)
    refused, later = out["want"]
    assert out["refused"].startswith(refused), out
    assert later in out["allowed"] and refused not in out["allowed"], out      # the choice now reaches the Hub: the message is the one about the next load


# page script: German is chosen while cookies are refused, another tab then goes back to the browser's language, and this page is refreshed
BACK_IN_OTHER_TAB = PICKER + """
const out = {};
choose("de");
await sleep(900);
out.refused = note();
otherTab("");
await refresh();
await sleep(1200);
out.after = { picker: pick().value, note: note() };
return out;
"""


def test_the_cookie_message_goes_when_another_tab_takes_the_choice_back(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "back_in_other_tab", BACK_IN_OTHER_TAB, ARM + COOKIES_LATER)
    assert "cookies" in out["refused"] and out["after"] == {"picker": "", "note": ""}, out


# page script before the page's own scripts: this browser refuses storage as well
NO_STORAGE = """
Object.defineProperty(window, "localStorage", { get() { throw new DOMException("denied", "SecurityError"); }, configurable: true });
"""
# page script: choose German while cookies and storage are refused, then allow cookies and refresh the page once
NO_STORAGE_ALLOWED = """
await pageUp();
await unlockWithCode();
location.hash = "#settings/appearance";
await until(() => { const p = $('[name="appearance.language"]'); return p && p.querySelector('option[value="de"]') && p; }, "installed locales");
await sleep(1000);
const pick = () => $('[name="appearance.language"]');
const note = () => $(".result", pick().closest(".settings__choice"))?.textContent || "";
const out = {};
pick().value = "de"; pick().dispatchEvent(new Event("change", { bubbles: true }));
await sleep(900);
out.refused = note();
window.__cookiesAllowed = true;
await refresh();
await sleep(1500);
out.allowed = note();
out.want = [T("settings_language_no_cookie"), T("settings_language_later")];
return out;
"""


def test_the_cookie_message_goes_after_cookies_are_allowed_when_storage_is_refused_too(hub, tmp_path):
    out = driver.drive(hub, tmp_path, "no_storage_allowed", NO_STORAGE_ALLOWED, ARM + COOKIES_LATER + NO_STORAGE)
    refused, later = out["want"]
    assert out["refused"].startswith(refused), out
    assert later in out["allowed"] and refused not in out["allowed"], out
